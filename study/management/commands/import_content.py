"""Import the bundled answer bank into the database.

Idempotent and non-destructive: content is upserted by immutable keys, learner
cards keep their spaced-repetition state, and removed source items are archived
instead of cascading into private progress or review history.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Max, Min, OuterRef, Q, Subquery
from django.urls import reverse
from django.utils import timezone

from study.catalogue import loader as content
from study.catalogue.retirement import active_phrases, written_response_ids
from study.expression.ee.prompts import display_writing_prompt
from study.expression.eo.tache_2.dialogues import load_tache_two_dialogues
from study.accounts.services import (
    acquire_study_data_lock,
    provision_user_study_data,
    users_with_study_state,
)
from study.models import (
    Annotation,
    AnnotationKind,
    Argument,
    Card,
    CardState,
    CardType,
    ContentImportState,
    ComprehensionChoice,
    ComprehensionMode,
    ComprehensionQuestion,
    ComprehensionTest,
    ExamPart,
    Family,
    Phrase,
    PhraseCategory,
    PhraseTier,
    PersonalResponse,
    PersonalWritingResponse,
    Prompt,
    Response,
    ReviewLog,
    ReviewSession,
    Settings,
    Task,
    Theme,
    ThemeVocabularyProgress,
    WritingSujet,
    WritingSujetAdoptedActivity,
    WritingSujetCompletion,
    WrittenResponseCompletion,
    WrittenSubjectReset,
)

PHRASE_ID_MERGES = {
    "N83": "I15",
    "W25": "ED15",
}
IMPORT_BATCH_SIZE = 500


def _apply_values(instance, values):
    changed = False
    for attribute, value in values.items():
        if getattr(instance, attribute) == value:
            continue
        setattr(instance, attribute, value)
        changed = True
    return changed


class Command(BaseCommand):
    help = "Import themes, families, responses, prompts and phrases."

    def add_arguments(self, parser):
        parser.add_argument(
            "--if-changed",
            action="store_true",
            help="Skip the import when this bundled content is already loaded.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        self.stdout.write("Waiting for the database content-import lock...")
        self.stdout.flush()
        self._acquire_import_lock()
        fingerprint = self._source_fingerprint()
        if (
            options["if_changed"]
            and ContentImportState.objects.filter(
                pk="bundled",
                fingerprint=fingerprint,
            ).exists()
        ):
            self.stdout.write("Bundled content unchanged; import skipped.")
            return

        self.stdout.write("Bundled content changed; parsing source files...")
        self.stdout.flush()
        subject_months = content.load_tache_two_subject_months()
        load_tache_two_dialogues(months=subject_months)
        ee_tache_three_months = content.load_ee_tache_three_months()
        themes = [
            *content.load_themes(),
            *content.tache_two_themes(subject_months),
            *content.ee_writing_themes(1),
            *content.ee_tache_three_themes(ee_tache_three_months),
        ]
        sections = content.load_sections()
        ee_tache_one_categories = content.load_ee_writing_categories(1)
        ee_tache_two_categories = content.load_ee_writing_categories(2)
        question_banks = content.load_question_banks()
        family_map, families = content.parse_families()
        families = [
            *families,
            *content.tache_two_families(subject_months),
            *content.ee_tache_three_families(ee_tache_three_months),
        ]
        standard_responses = content.parse_responses()
        from study.expression.eo.tache_3.responses import load_archive_defaults, load_tache_three_models
        from study.expression.eo.tache_3.prompt_notes import load_tache_three_prompt_notes

        load_tache_three_models(responses=standard_responses)
        load_archive_defaults(standard_responses)
        load_tache_three_prompt_notes(responses=standard_responses)
        tache_two_responses = content.parse_tache_two_responses(
            subject_months
        )
        ee_tache_three_responses = content.parse_ee_tache_three_responses(
            ee_tache_three_months
        )
        responses = [
            *standard_responses,
            *tache_two_responses,
            *ee_tache_three_responses,
        ]
        phrases = content.parse_phrases(standard_responses)
        subject_vocabulary = content.parse_subject_vocabulary(
            standard_responses
        )
        tache_two_vocabulary = (
            content.parse_tache_two_subject_vocabulary(
                tache_two_responses
            )
        )
        comprehension_tests = content.load_comprehension_tests()
        comprehension_vocabulary = content.parse_comprehension_vocabulary(
            comprehension_tests
        )
        all_phrases = [
            *phrases,
            *subject_vocabulary,
            *tache_two_vocabulary,
            *(item.phrase for item in comprehension_vocabulary),
        ]
        phrase_id_locations = {}
        collisions = set()
        for phrase in all_phrases:
            key = phrase.phrase_id.casefold()
            if key in phrase_id_locations:
                collisions.add(phrase.phrase_id)
                collisions.add(phrase_id_locations[key])
            else:
                phrase_id_locations[key] = phrase.phrase_id
        if collisions:
            raise CommandError(
                "Duplicate phrase IDs across imported vocabularies: "
                + ", ".join(sorted(collisions))
            )
        phrases = all_phrases

        self.stdout.write("Synchronizing shared content rows...")
        self.stdout.flush()
        task_by_slug = self._import_sections(sections)
        self._import_writing_sujets(ee_tache_one_categories, task_by_slug)
        self._import_writing_sujets(
            ee_tache_two_categories,
            task_by_slug,
            task_key="ee/tache-2",
        )
        theme_by_name = self._import_themes(themes, task_by_slug)
        family_by_name = self._import_families(families)
        response_by_key = self._import_responses(
            responses, theme_by_name, family_by_name
        )
        prompt_index = self._import_prompts(
            responses, response_by_key, theme_by_name, family_by_name
        )
        self._reconcile_personal_responses(response_by_key)
        self._reconcile_response_annotations(response_by_key)
        retained = self._import_phrases(phrases, prompt_index, theme_by_name)
        self._import_comprehension_tests(comprehension_tests)
        self._link_comprehension_vocabulary(comprehension_vocabulary, retained=retained)
        # Publish the new revision before provisioning so existing learners do
        # not short-circuit against the revision they already own. The whole
        # command is atomic, so a failed deck sync rolls this marker back too.
        ContentImportState.objects.update_or_create(
            pk="bundled",
            defaults={"fingerprint": fingerprint},
        )
        users = list(users_with_study_state())
        self.stdout.write(
            f"Synchronizing {len(users)} learner deck"
            f"{'' if len(users) == 1 else 's'}..."
        )
        self.stdout.flush()
        if users:
            for user in users:
                provision_user_study_data(user, force=True)
        else:
            self._sync_cards(response_by_key)
            Settings.load()
        self._reconcile_response_cards(response_by_key)
        self._reconcile_written_response_completions(response_by_key)
        self._reconcile_oral_review_sessions()
        self._reconcile_phrase_cards()
        self._reconcile_local_phrase_directions()

        self.stdout.write(
            self.style.SUCCESS(
                "Imported {t} themes, {f} families, {r} responses, "
                "{p} prompts, {qm} Tâche 2 {memory_label} with {qb} questions, "
                "{ph} phrases, "
                "{ct} comprehension tests, "
                "{cq} comprehension questions, {c} cards.".format(
                    t=Theme.objects.filter(is_active=True).count(),
                    f=Family.objects.filter(is_active=True).count(),
                    r=Response.objects.filter(is_active=True).count(),
                    p=Prompt.objects.filter(is_active=True).count(),
                    qm=len(question_banks),
                    memory_label=(
                        "memory"
                        if len(question_banks) == 1
                        else "memories"
                    ),
                    qb=sum(bank.question_count for bank in question_banks),
                    ph=Phrase.objects.filter(is_active=True).count(),
                    ct=ComprehensionTest.objects.filter(is_active=True).count(),
                    cq=ComprehensionQuestion.objects.filter(is_active=True).count(),
                    c=Card.objects.count(),
                )
            )
        )

    @staticmethod
    def _acquire_import_lock():
        acquire_study_data_lock()

    @staticmethod
    def _source_fingerprint():
        command_path = Path(__file__).resolve()
        parser_path = Path(content.__file__).resolve()
        files = [
            ("management/commands/import_content.py", command_path),
            ("catalogue/loader.py", parser_path),
        ]
        study_dir = content.CONTENT_DIR.parent
        files.extend(
            (name, study_dir / name)
            for name in (
                "accounts/services.py", "models.py", "expression/eo/history.py",
                "expression/ee/responses.py",
                "expression/eo/tache_2/dialogues.py",
                "expression/eo/tache_3/responses.py",
                "expression/eo/tache_3/prompt_notes.py",
            )
        )
        files.extend(
            (
                f"migrations/{path.name}",
                path,
            )
            for path in (study_dir / "migrations").glob("*.py")
        )
        files.extend(
            (
                f"content/{path.relative_to(content.CONTENT_DIR).as_posix()}",
                path,
            )
            for path in content.CONTENT_DIR.rglob("*")
            if path.is_file()
            # These sources are loaded directly at runtime, not stored by this importer.
            and not path.is_relative_to(content.CONTENT_DIR / "learning")
            and not path.is_relative_to(
                content.QUESTION_BANK_DIR / "dialogues"
            )
            and not path.is_relative_to(
                content.QUESTION_BANK_DIR / "dialogue_history"
            )
            and path not in {
                content.TACHE_TWO_SUBJECT_HINTS_PATH,
                content.EE_TACHE_ONE_SUBJECT_HINTS_PATH,
                content.QUESTION_BANK_DIR / "EDITORIAL_PLAYBOOK.md",
            }
            and not (
                path.is_relative_to(content.EO_TACHE_THREE_THEMES_DIR)
                and path.name == "hints.json"
            )
        )
        digest = hashlib.sha256()
        for label, path in sorted(files):
            digest.update(label.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()

    def _import_sections(self, sections):
        seen_parts = set()
        seen_tasks = set()
        task_by_slug = {}
        for part in sections:
            part_obj, _ = ExamPart.objects.update_or_create(
                slug=part.slug,
                defaults={
                    "name": part.name,
                    "short_name": part.short_name,
                    "icon": part.icon,
                    "color": part.color,
                    "order": part.order,
                    "available": part.available,
                    "is_active": True,
                },
            )
            seen_parts.add(part_obj.pk)
            for task in part.tasks:
                task_obj, _ = Task.objects.update_or_create(
                    part=part_obj,
                    slug=task.slug,
                    defaults={
                        "name": task.name,
                        "subtitle": task.subtitle,
                        "icon": task.icon,
                        "color": task.color,
                        "order": task.order,
                        "available": task.available,
                        "is_active": True,
                    },
                )
                task_by_slug[f"{part.slug}/{task.slug}"] = task_obj
                task_by_slug.setdefault(task.slug, task_obj)
                seen_tasks.add(task_obj.pk)
        Task.objects.exclude(pk__in=seen_tasks).update(is_active=False)
        ExamPart.objects.exclude(pk__in=seen_parts).update(is_active=False)
        return task_by_slug

    @transaction.atomic
    def _import_writing_sujets(
        self,
        categories,
        task_by_slug,
        *,
        task_key="ee/tache-1",
    ):
        """Upsert one EE writing corpus without touching learner-owned versions."""
        part_slug, task_slug = task_key.split("/", 1)
        task = task_by_slug.get(task_key)
        if task is None:
            WritingSujet.objects.filter(
                task__part__slug=part_slug,
                task__slug=task_slug,
            ).update(is_active=False)
            return
        incoming_slugs = {
            sujet.slug
            for category in categories
            for sujet in category.sujets
        }
        existing = list(
            WritingSujet.objects.filter(task=task).order_by("pk")
        )
        previous_model_versions = {
            sujet.pk: sujet.model_versions for sujet in existing
        }
        existing_by_slug = {sujet.slug: sujet for sujet in existing}
        legacy_by_prompt = defaultdict(list)
        for sujet in existing:
            if sujet.slug not in incoming_slugs:
                legacy_by_prompt[
                    content._ee_subject_signature_text(sujet.prompt)
                ].append(sujet)

        seen = set()
        claimed_legacy = set()
        imported_sujets = {}
        order = 0
        for category in categories:
            for sujet in category.sujets:
                order += 1
                values = {
                    "category": category.slug,
                    "category_label": category.label,
                    "order": order,
                    "prompt": display_writing_prompt(sujet.prompt),
                    "versions": [
                        (
                            {
                                "body": version.body,
                                "origin": version.origin,
                            }
                            if sujet.source_key
                            else {"body": version.body}
                        )
                        for version in sujet.versions
                    ],
                    "is_active": True,
                }
                obj = existing_by_slug.get(sujet.slug)
                if obj is None:
                    signature = content._ee_subject_signature_text(
                        sujet.prompt
                    )
                    obj = next(
                        (
                            candidate
                            for candidate in legacy_by_prompt.get(signature, ())
                            if candidate.pk not in claimed_legacy
                        ),
                        None,
                    )
                    if obj is not None:
                        claimed_legacy.add(obj.pk)
                        obj.slug = sujet.slug
                if obj is None:
                    obj = WritingSujet(
                        task=task,
                        slug=sujet.slug,
                        **values,
                    )
                else:
                    for field, value in values.items():
                        setattr(obj, field, value)
                obj.save()
                seen.add(obj.pk)
                imported_sujets[obj.slug] = obj
        WritingSujet.objects.filter(task=task).exclude(pk__in=seen).update(
            is_active=False
        )
        model_targets = {}
        override_model_targets = {}
        if task_key == "ee/tache-2":
            from study.expression.ee.responses import model_update_targets

            model_targets = model_update_targets(
                imported_sujets, content.load_ee_tache_two_response_key_updates()
            )
        elif task_key == "ee/tache-1":
            from study.expression.ee.responses import model_version_keys

            # EE1 intentionally keeps one current repository default. Carry a
            # learner's edit or deletion of the former primary model onto its
            # replacement, while removed alternatives remain archived.
            for sujet in imported_sujets.values():
                previous = previous_model_versions.get(sujet.pk, ())
                current = sujet.model_versions
                if not previous or len(current) != 1:
                    continue
                previous_key = model_version_keys(previous)[0]
                current_key = model_version_keys(current)[0]
                if previous_key != current_key:
                    override_model_targets[(sujet.pk, previous_key)] = (
                        sujet,
                        current_key,
                        1,
                    )
        conflicts = self._reconcile_writing_sujet_state(
            task,
            {
                sujet.slug: (sujet.canonical_slug or sujet.slug)
                for category in categories
                for sujet in category.sujets
            },
            previous_model_versions,
            model_targets,
            override_model_targets,
        )
        if conflicts:
            self.stdout.write(self.style.WARNING(
                f"Retained {conflicts} prior private responses without replacing current canonical content."
            ))

    @staticmethod
    def _reconcile_writing_sujet_state(
        task,
        canonical_slug_by_slug,
        previous_model_versions,
        model_targets=None,
        override_model_targets=None,
    ):
        """Move private writing work from equivalent aliases to the canonical sujet."""
        sujets = {
            sujet.slug: sujet
            for sujet in WritingSujet.objects.filter(
                task=task,
                slug__in=canonical_slug_by_slug,
            )
        }
        model_key_moves = []
        archived_model_keys = []
        from study.expression.ee.responses import model_version_keys, remap_model_overrides

        model_targets = model_targets or {}
        override_targets = dict(model_targets)
        override_targets.update(override_model_targets or {})
        for source_slug, canonical_slug in canonical_slug_by_slug.items():
            source = sujets.get(source_slug)
            canonical = sujets.get(canonical_slug)
            if source is None or canonical is None:
                continue
            canonical_version_keys = model_version_keys(canonical.model_versions)
            canonical_numbers_by_key = {
                key: number for number, key in enumerate(canonical_version_keys, 1)
            }
            previous = previous_model_versions.get(source.pk, ())
            previous_keys = model_version_keys(previous)
            reserved_numbers = {
                canonical_numbers_by_key[key]
                for key in previous_keys if key in canonical_numbers_by_key
            }
            available_numbers_by_body = defaultdict(list)
            for number, version in enumerate(canonical.model_versions, 1):
                if number not in reserved_numbers:
                    available_numbers_by_body[version["body"]].append(number)
            for number, (version, version_key) in enumerate(
                zip(previous, previous_keys), 1
            ):
                target_number = canonical_numbers_by_key.get(version_key)
                if target_number is None:
                    candidates = available_numbers_by_body[version["body"]]
                    target_number = candidates.pop(0) if candidates else None
                destination = canonical
                target_path = None
                if target_number is None:
                    target = model_targets.get((source.pk, version_key))
                    if target is None:
                        if source.pk == canonical.pk or number <= len(source.model_versions):
                            archived_model_keys.append((
                                f"writing-sujet:{source.pk}:model-{number}",
                                f"writing-sujet:{source.pk}:archived-model-{version_key}",
                            ))
                        continue
                    destination, _, target_number = target
                else:
                    # Adding origin metadata or sharing an unchanged alias model
                    # must not strand the private edit under its former digest.
                    override_targets.setdefault(
                        (source.pk, version_key),
                        (
                            canonical,
                            canonical_version_keys[target_number - 1],
                            target_number,
                        ),
                    )
                if destination.pk != source.pk:
                    target_path = reverse(
                        "study:writing_sujet_detail",
                        args=[task.part.slug, task.slug, destination.pk],
                    )
                source_key = f"writing-sujet:{source.pk}:model-{number}"
                target_key = f"writing-sujet:{destination.pk}:model-{target_number}"
                if source_key != target_key:
                    model_key_moves.append(
                        (
                            source_key,
                            f"writing-import:{task.pk}:{source.pk}:model-{number}",
                            target_key,
                            target_path,
                        )
                    )
        conflicts = remap_model_overrides(override_targets)
        # A removed model's ordinal can be reused by a different model. Retain
        # its marks under its stable digest instead of merging unrelated quotes.
        for source_key, archived_key in archived_model_keys:
            Command._move_annotation_source_key(source_key, archived_key)
        # Stage all version moves before resolving their final keys: ordering
        # author versions first can otherwise overwrite another version's marks.
        for source_key, temporary_key, _, _ in model_key_moves:
            Command._move_annotation_source_key(source_key, temporary_key)
        for _, temporary_key, target_key, target_path in model_key_moves:
            Command._move_annotation_source_key(
                temporary_key, target_key, target_path=target_path
            )

        adopted_targets = {}
        for alias_slug, canonical_slug in canonical_slug_by_slug.items():
            if alias_slug == canonical_slug:
                continue
            alias = sujets.get(alias_slug)
            canonical = sujets.get(canonical_slug)
            if alias is None or canonical is None:
                continue
            for personal in PersonalWritingResponse.objects.filter(
                sujet=alias
            ).order_by("pk"):
                target = PersonalWritingResponse.objects.filter(
                    user_id=personal.user_id,
                    sujet=canonical,
                ).first()
                if target is None:
                    PersonalWritingResponse.objects.filter(
                        pk=personal.pk
                    ).update(sujet=canonical)
                    Command._move_annotation_source_key(
                        f"writing-sujet:{alias.pk}:personal",
                        f"writing-sujet:{canonical.pk}:personal",
                        user_id=personal.user_id,
                    )
                    continue
                # Both drafts are learner-owned; a shared canonical destination
                # is not permission to discard either version or its highlights.
                conflicts += 1
            for completion in WritingSujetCompletion.objects.filter(
                sujet=alias
            ).order_by("pk"):
                target = WritingSujetCompletion.objects.filter(
                    user_id=completion.user_id,
                    sujet=canonical,
                ).first()
                if target is None:
                    WritingSujetCompletion.objects.filter(
                        pk=completion.pk
                    ).update(sujet=canonical)
                    continue
                if completion.completed_at < target.completed_at:
                    WritingSujetCompletion.objects.filter(pk=target.pk).update(
                        completed_at=completion.completed_at
                    )
                completion.delete()
            adopted_targets[alias.pk] = canonical.pk
            Command._move_annotation_source_prefix(
                f"writing-sujet:{alias.pk}:",
                f"writing-sujet:{canonical.pk}:",
                exclude_prefixes=(
                    f"writing-sujet:{alias.pk}:model-",
                    f"writing-sujet:{alias.pk}:archived-model-",
                    f"writing-sujet:{alias.pk}:personal",
                ),
            )
        if adopted_targets:
            resets = WrittenSubjectReset.objects.filter(
                user_id=OuterRef("user_id"), sujet_id=OuterRef("sujet_id"),
            ).values("reset_at")
            activities = WritingSujetAdoptedActivity.objects.filter(
                sujet_id__in=adopted_targets,
            ).annotate(source_reset_at=Subquery(resets))
            moved = []
            for activity in activities:
                # Apply the source cutoff without hiding unrelated destination activity.
                cutoff = activity.source_reset_at
                if cutoff is not None:
                    if activity.latest_at <= cutoff:
                        continue
                    if activity.started_at <= cutoff:
                        activity.started_at = activity.latest_at
                activity.sujet_id = adopted_targets[activity.sujet_id]
                moved.append(activity)
            WritingSujetAdoptedActivity.objects.bulk_update(
                moved, ["sujet", "started_at"], batch_size=IMPORT_BATCH_SIZE,
            )
        return conflicts

    def _import_themes(self, themes, task_by_slug):
        seen = set()
        mapping = {}
        for theme in themes:
            obj, _ = Theme.objects.update_or_create(
                slug=theme.slug,
                defaults={
                    "name": theme.name,
                    "display_name": theme.display,
                    "order": theme.order,
                    "color": theme.color,
                    "icon": theme.icon,
                    "task": task_by_slug.get(theme.task),
                    "is_active": True,
                },
            )
            mapping[theme.name] = obj
            seen.add(obj.pk)
        Theme.objects.exclude(pk__in=seen).update(is_active=False)
        return mapping

    def _import_families(self, families):
        seen = set()
        mapping = {}
        for name, order in families:
            obj, _ = Family.objects.update_or_create(
                content_key=content.family_content_key(order),
                defaults={
                    "name": name,
                    "slug": content._slugify(name),
                    "order": order,
                    "is_active": True,
                },
            )
            mapping[name] = obj
            seen.add(obj.pk)
        Family.objects.exclude(pk__in=seen).update(is_active=False)
        return mapping

    def _import_comprehension_tests(self, tests):
        # Release oral numbers before inserting a different edition. Never
        # repoint an attempt, completion or study marker to a replacement.
        retired = ComprehensionTest.objects.filter(mode=ComprehensionMode.ORALE).exclude(
            slug__in=[test.slug for test in tests if test.mode == ComprehensionMode.ORALE]
        )
        retired.filter(
            slug__startswith="oral-test-",
            attempts__isnull=True,
            explicit_completions__isnull=True,
        ).exclude(questions__study_markers__isnull=False).delete()
        retired.update(is_active=False, is_published=False)
        ComprehensionChoice.objects.filter(question__test__in=retired).update(is_active=False)
        ComprehensionQuestion.objects.filter(test__in=retired).update(is_active=False)

        test_fields = [
            "mode",
            "number",
            "title",
            "description",
            "expected_question_count",
            "order",
            "is_published",
            "is_active",
        ]
        existing_tests = ComprehensionTest.objects.in_bulk(
            [test_data.slug for test_data in tests],
            field_name="slug",
        )
        tests_by_slug = {}
        new_tests = []
        changed_tests = []
        for test_data in tests:
            values = {
                "mode": test_data.mode,
                "number": test_data.number,
                "title": test_data.title,
                "description": test_data.description,
                "expected_question_count": test_data.expected_question_count,
                "order": test_data.order,
                "is_published": test_data.is_published,
                "is_active": True,
            }
            test = existing_tests.get(test_data.slug)
            if test is None:
                test = ComprehensionTest(slug=test_data.slug, **values)
                new_tests.append(test)
            elif _apply_values(test, values):
                changed_tests.append(test)
            tests_by_slug[test_data.slug] = test

        ComprehensionTest.objects.bulk_create(
            new_tests,
            batch_size=IMPORT_BATCH_SIZE,
        )
        if changed_tests:
            ComprehensionTest.objects.bulk_update(
                changed_tests,
                test_fields,
                batch_size=IMPORT_BATCH_SIZE,
            )

        question_rows = [
            (tests_by_slug[test_data.slug], question_data)
            for test_data in tests
            for question_data in test_data.questions
        ]
        question_fields = [
            "test",
            "number",
            "passage_fr",
            "passage_en",
            "prompt_fr",
            "prompt_en",
            "correct_explanation",
            "listening",
            "is_active",
        ]
        existing_questions = ComprehensionQuestion.objects.in_bulk(
            [question_data.content_key for _test, question_data in question_rows],
            field_name="content_key",
        )
        questions_by_key = {}
        new_questions = []
        changed_questions = []
        for test, question_data in question_rows:
            values = {
                "test_id": test.pk,
                "number": question_data.number,
                "passage_fr": question_data.passage_fr,
                "passage_en": question_data.passage_en,
                "prompt_fr": question_data.prompt_fr,
                "prompt_en": question_data.prompt_en,
                "correct_explanation": question_data.correct_explanation,
                "listening": question_data.listening,
                "is_active": True,
            }
            question = existing_questions.get(question_data.content_key)
            if question is None:
                question = ComprehensionQuestion(
                    content_key=question_data.content_key,
                    **values,
                )
                new_questions.append(question)
            elif _apply_values(question, values):
                changed_questions.append(question)
            questions_by_key[question_data.content_key] = question

        ComprehensionQuestion.objects.bulk_create(
            new_questions,
            batch_size=IMPORT_BATCH_SIZE,
        )
        if changed_questions:
            ComprehensionQuestion.objects.bulk_update(
                changed_questions,
                question_fields,
                batch_size=IMPORT_BATCH_SIZE,
            )

        choice_fields = [
            "text_fr",
            "text_en",
            "rationale",
            "is_correct",
            "is_active",
        ]
        question_ids = [question.pk for question in questions_by_key.values()]
        existing_choices = {
            (choice.question_id, choice.letter): choice
            for choice in ComprehensionChoice.objects.filter(
                question_id__in=question_ids
            )
        }
        seen_choice_ids = set()
        new_choices = []
        changed_choices = []
        for _test, question_data in question_rows:
            question = questions_by_key[question_data.content_key]
            for choice_data in question_data.choices:
                values = {
                    "text_fr": choice_data.text_fr,
                    "text_en": choice_data.text_en,
                    "rationale": choice_data.rationale,
                    "is_correct": choice_data.is_correct,
                    "is_active": True,
                }
                choice = existing_choices.get(
                    (question.pk, choice_data.letter)
                )
                if choice is None:
                    choice = ComprehensionChoice(
                        question_id=question.pk,
                        letter=choice_data.letter,
                        **values,
                    )
                    new_choices.append(choice)
                elif _apply_values(choice, values):
                    changed_choices.append(choice)
                if choice.pk is not None:
                    seen_choice_ids.add(choice.pk)

        ComprehensionChoice.objects.bulk_create(
            new_choices,
            batch_size=IMPORT_BATCH_SIZE,
        )
        seen_choice_ids.update(
            choice.pk for choice in new_choices if choice.pk is not None
        )
        if changed_choices:
            ComprehensionChoice.objects.bulk_update(
                changed_choices,
                choice_fields,
                batch_size=IMPORT_BATCH_SIZE,
            )

        if question_ids:
            ComprehensionChoice.objects.filter(
                question_id__in=question_ids
            ).exclude(pk__in=seen_choice_ids).update(is_active=False)

        seen_question_ids = set(question_ids)
        seen_test_ids = {test.pk for test in tests_by_slug.values()}
        if seen_test_ids:
            ComprehensionQuestion.objects.filter(
                test_id__in=seen_test_ids
            ).exclude(pk__in=seen_question_ids).update(is_active=False)
        ComprehensionTest.objects.exclude(pk__in=seen_test_ids).update(
            is_active=False,
            is_published=False,
        )

    @staticmethod
    def _link_comprehension_vocabulary(vocabulary, *, retained=()):
        through_model = Phrase.source_questions.through
        through_model.objects.exclude(phrase_id__in=retained).delete()
        if not vocabulary:
            return

        phrases = Phrase.objects.in_bulk(
            [item.phrase.phrase_id for item in vocabulary],
            field_name="phrase_id",
        )
        question_keys = {
            (item.test_slug, number)
            for item in vocabulary
            for number in item.question_numbers
        }
        questions = {
            (test_slug, number): question_id
            for test_slug, number, question_id in (
                ComprehensionQuestion.objects.filter(
                    test__slug__in={
                        test_slug for test_slug, _number in question_keys
                    }
                ).values_list("test__slug", "number", "pk")
            )
        }
        missing = sorted(question_keys - set(questions))
        if missing:
            labels = ", ".join(
                f"{test_slug} Q{number}"
                for test_slug, number in missing
            )
            raise CommandError(
                "Comprehension vocabulary references unknown questions: "
                + labels
            )
        links = [
            through_model(
                phrase_id=phrases[item.phrase.phrase_id].pk,
                comprehensionquestion_id=questions[
                    (item.test_slug, number)
                ],
            )
            for item in vocabulary
            for number in item.question_numbers
        ]
        through_model.objects.bulk_create(
            links,
            batch_size=IMPORT_BATCH_SIZE,
        )

    def _import_responses(self, responses, theme_by_name, family_by_name):
        mapping = {}
        claimed = set()
        incoming_keys = {data.content_key for data in responses}
        prompt_response_ids = dict(
            Prompt.objects.exclude(content_key="")
            .exclude(content_key__isnull=True)
            .values_list("content_key", "response_id")
        )
        existing_by_key = Response.objects.in_bulk(
            incoming_keys,
            field_name="content_key",
        )
        existing_by_pk = Response.objects.in_bulk(
            set(prompt_response_ids.values())
        )
        previously_active = {pk for pk, response in existing_by_pk.items() if response.is_active}
        oral_members = {
            prompt.content_key
            for data in responses if data.semantic_group
            for prompt in data.prompts
        }
        oral_sources = Response.objects.in_bulk(oral_members, field_name="content_key")
        self._oral_pending_keys = set()
        self._oral_revisions = {}
        response_sources = {}
        new_responses = []
        changed_responses = []
        response_fields = [
            "content_key",
            "body_hash",
            "theme",
            "family",
            "prompt",
            "reformulation",
            "position",
            "position_claire",
            "nuance",
            "conclusion",
            "body",
            "body_html",
            "is_active",
            "semantic_group",
            "semantic_rationale",
            "semantic_owner",
        ]
        for data in responses:
            source_ids = {
                prompt_response_ids[prompt.content_key]
                for prompt in data.prompts
                if prompt.content_key in prompt_response_ids
            }
            if data.semantic_group:
                source_ids = {
                    oral_sources[prompt.content_key].pk
                    for prompt in data.prompts
                    if prompt.content_key in oral_sources
                }
            obj = existing_by_key.get(data.content_key)
            if obj is None and not data.semantic_group:
                candidates = (
                    existing_by_pk[response_id]
                    for response_id in source_ids
                    if response_id in existing_by_pk
                    and response_id not in claimed
                    and existing_by_pk[response_id].content_key
                    not in incoming_keys
                )
                obj = min(candidates, key=lambda item: item.pk, default=None)
            values = {
                "content_key": data.content_key,
                "body_hash": data.body_hash,
                "theme_id": theme_by_name[data.theme].pk,
                "family_id": family_by_name[data.family].pk,
                "prompt": data.prompt,
                "reformulation": data.reformulation,
                "position": data.position,
                "position_claire": data.position_claire,
                "nuance": data.nuance,
                "conclusion": data.conclusion,
                "body": data.body,
                "body_html": data.body_html,
                "is_active": True,
                "semantic_group": data.semantic_group,
                "semantic_rationale": data.semantic_rationale,
                "semantic_owner_id": None,
            }
            if data.semantic_group:
                revision = hashlib.sha256(json.dumps(
                    [data.content_key, sorted(prompt.content_key for prompt in data.prompts)]
                ).encode("utf-8")).hexdigest()
                self._oral_revisions[data.content_key] = revision
                if obj is None or obj.semantic_state_revision != revision:
                    self._oral_pending_keys.add(data.content_key)
            if obj is None:
                obj = Response(**values)
                new_responses.append(obj)
            else:
                source_ids.add(obj.pk)
                if _apply_values(obj, values):
                    changed_responses.append(obj)
            mapping[data.content_key] = obj
            response_sources[data.content_key] = source_ids
            if obj.pk is not None:
                claimed.add(obj.pk)

        if changed_responses:
            Response.objects.bulk_update(
                changed_responses,
                response_fields,
                batch_size=IMPORT_BATCH_SIZE,
            )
        Response.objects.bulk_create(
            new_responses,
            batch_size=IMPORT_BATCH_SIZE,
        )
        for data in responses:
            if data.semantic_group:
                Response.objects.filter(
                    pk__in=response_sources[data.content_key],
                ).exclude(pk=mapping[data.content_key].pk).update(
                    semantic_owner=mapping[data.content_key],
                )

        seen = {obj.pk for obj in mapping.values()}
        existing_arguments = {
            (argument.response_id, argument.order): argument
            for argument in Argument.objects.filter(response_id__in=seen)
        }
        desired_argument_keys = set()
        new_arguments = []
        changed_arguments = []
        argument_fields = [
            "idea",
            "developpement",
            "exemple",
            "consequence",
        ]
        for data in responses:
            response = mapping[data.content_key]
            for arg in data.arguments:
                key = (response.pk, arg.order)
                desired_argument_keys.add(key)
                values = {
                    "idea": arg.idea,
                    "developpement": arg.developpement,
                    "exemple": arg.exemple,
                    "consequence": arg.consequence,
                }
                argument = existing_arguments.get(key)
                if argument is None:
                    new_arguments.append(
                        Argument(
                            response_id=response.pk,
                            order=arg.order,
                            **values,
                        )
                    )
                elif _apply_values(argument, values):
                    changed_arguments.append(argument)

        removed_argument_ids = [
            argument.pk
            for key, argument in existing_arguments.items()
            if key not in desired_argument_keys
        ]
        if removed_argument_ids:
            Argument.objects.filter(pk__in=removed_argument_ids).delete()
        Argument.objects.bulk_create(
            new_arguments,
            batch_size=IMPORT_BATCH_SIZE,
        )
        if changed_arguments:
            Argument.objects.bulk_update(
                changed_arguments,
                argument_fields,
                batch_size=IMPORT_BATCH_SIZE,
            )

        Response.objects.exclude(pk__in=seen).update(is_active=False)
        self._response_sources = response_sources
        self._written_completion_sources = {
            key: (ids & previously_active) - {mapping[key].pk}
            for key, ids in response_sources.items()
            if key.startswith(content.EE_TACHE_THREE_CONTENT_PREFIX)
        }
        return mapping

    def _import_prompts(
        self, responses, response_by_key, theme_by_name, family_by_name
    ):
        index = {}
        prompt_rows = [
            (response_by_key[data.content_key], prompt)
            for data in responses
            for prompt in data.prompts
        ]
        existing_prompts = Prompt.objects.in_bulk(
            [prompt.content_key for _response, prompt in prompt_rows],
            field_name="content_key",
        )
        new_prompts = []
        changed_prompts = []
        renumbered_ids = set()
        prompt_fields = [
            "theme",
            "number",
            "response",
            "family",
            "text",
            "is_canonical",
            "is_active",
            "model_content",
        ]
        for response, prompt in prompt_rows:
            values = {
                "theme_id": theme_by_name[prompt.theme].pk,
                "number": prompt.number,
                "response_id": response.pk,
                "family_id": family_by_name[prompt.family].pk,
                "text": prompt.text,
                "is_canonical": prompt.is_canonical,
                "is_active": True,
                "model_content": prompt.model_content,
            }
            obj = existing_prompts.get(prompt.content_key)
            if obj is None:
                obj = Prompt(content_key=prompt.content_key, **values)
                new_prompts.append(obj)
            else:
                if obj.theme_id != values["theme_id"] or obj.number != values["number"]:
                    renumbered_ids.add(obj.pk)
                if _apply_values(obj, values):
                    changed_prompts.append(obj)
            index[(prompt.theme, prompt.number)] = obj

        if new_prompts or renumbered_ids:
            desired_slots = {
                (obj.theme_id, obj.number): obj.content_key for obj in index.values()
            }
            occupants = Prompt.objects.filter(
                theme_id__in={theme_id for theme_id, _number in desired_slots},
            ).values_list("pk", "theme_id", "number", "content_key")
            renumbered_ids.update(
                pk for pk, theme_id, number, content_key in occupants
                if desired_slots.get((theme_id, number), content_key) != content_key
            )
            if renumbered_ids:
                number_offset = max(
                    Prompt.objects.aggregate(max_number=Max("number"))["max_number"] or 0,
                    max(obj.number for obj in index.values()),
                )
                # Vacate slots before inserts or moves; uniqueness is checked within each update.
                Prompt.objects.bulk_update(
                    [
                        Prompt(pk=pk, number=number_offset + offset)
                        for offset, pk in enumerate(sorted(renumbered_ids), start=1)
                    ],
                    ["number"],
                    batch_size=IMPORT_BATCH_SIZE,
                )

        Prompt.objects.bulk_create(
            new_prompts,
            batch_size=IMPORT_BATCH_SIZE,
        )
        if changed_prompts:
            Prompt.objects.bulk_update(
                changed_prompts,
                prompt_fields,
                batch_size=IMPORT_BATCH_SIZE,
            )
        seen = {prompt.pk for prompt in index.values()}
        Prompt.objects.exclude(pk__in=seen).update(is_active=False)
        return index

    def _import_phrases(self, phrases, prompt_index, theme_by_name=None):
        theme_by_name = theme_by_name or {}
        for data in phrases:
            missing_sources = [
                key for key in data.sources if key not in prompt_index
            ]
            if missing_sources:
                labels = ", ".join(
                    f"{theme} P{number}" for theme, number in missing_sources
                )
                raise CommandError(
                    f"Phrase {data.phrase_id} references unknown prompts: {labels}"
                )
            if (
                data.vocabulary_theme
                and data.vocabulary_theme not in theme_by_name
            ):
                raise CommandError(
                    f"Phrase {data.phrase_id} references unknown vocabulary "
                    f"theme {data.vocabulary_theme!r}"
                )

        seen_categories = {}
        order = 0
        lot_orders = dict(
            Phrase.objects.values_list("phrase_id", "lot_order")
        )
        next_lot_order = max(lot_orders.values(), default=0) + 1
        existing_by_id = Phrase.objects.in_bulk(field_name="phrase_id")
        new_phrases = []
        changed_phrases = []
        phrase_fields = [
            "tier",
            "category",
            "english_cue",
            "expression",
            "anchor",
            "example",
            "note",
            "sources_raw",
            "vocabulary_theme",
            "order",
            "lot_order",
            "is_active",
        ]
        for data in phrases:
            if data.category not in seen_categories:
                order += 1
                category, _ = PhraseCategory.objects.update_or_create(
                    content_key=content.phrase_category_content_key(
                        data.category
                    ),
                    defaults={
                        "name": data.category,
                        "slug": content._slugify(data.category),
                        "order": order,
                        "is_active": True,
                    },
                )
                seen_categories[data.category] = category
            category = seen_categories[data.category]

            existing_lot_order = lot_orders.get(data.phrase_id)
            if existing_lot_order is None:
                lot_order = next_lot_order
                next_lot_order += 1
                lot_orders[data.phrase_id] = lot_order
            else:
                lot_order = existing_lot_order
            phrase = existing_by_id.get(data.phrase_id)
            values = {
                "tier": data.tier,
                "category_id": category.pk,
                "english_cue": data.english_cue,
                "expression": data.expression,
                "anchor": data.anchor,
                "example": data.example,
                "note": data.note,
                "sources_raw": data.sources_raw,
                "vocabulary_theme_id": (
                    theme_by_name[data.vocabulary_theme].pk
                    if data.vocabulary_theme
                    else None
                ),
                "order": data.order,
                "lot_order": lot_order,
                "is_active": True,
            }
            if phrase is None:
                phrase = Phrase(phrase_id=data.phrase_id, **values)
                new_phrases.append(phrase)
            elif _apply_values(phrase, values):
                changed_phrases.append(phrase)

        Phrase.objects.bulk_create(
            new_phrases,
            batch_size=IMPORT_BATCH_SIZE,
        )
        if changed_phrases:
            Phrase.objects.bulk_update(
                changed_phrases,
                phrase_fields,
                batch_size=IMPORT_BATCH_SIZE,
            )

        phrase_ids = [data.phrase_id for data in phrases]
        phrase_by_id = Phrase.objects.in_bulk(
            phrase_ids,
            field_name="phrase_id",
        )
        seen_phrases = {phrase.pk for phrase in phrase_by_id.values()}
        prompt_sources = Prompt.objects.filter(phrases__isnull=False).order_by()
        written = Q(vocabulary_theme__task__part__slug="ee")
        # A retired catalogue can still be the only definition for a card
        # shared with another active oral or comprehension source.
        surviving_themes = active_phrases(Phrase.objects.filter(tier=PhraseTier.THEME))
        retained = dict(
            Phrase.objects.filter(
                written
                | Q(pk__in=prompt_sources.filter(theme__task__part__slug="ee").values("phrases"))
                | Q(pk__in=surviving_themes.values("pk")),
            ).filter(
                Q(pk__in=prompt_sources.exclude(theme__task__part__slug="ee").values("phrases"))
                | Q(source_questions__isnull=False)
                | (Q(vocabulary_theme__isnull=False) & ~written),
            ).exclude(pk__in=seen_phrases).order_by().values_list("pk", "category_id")
        )
        Phrase.objects.exclude(pk__in=seen_phrases | retained.keys()).filter(
            is_active=True
        ).update(is_active=False)
        through_model = Phrase.source_prompts.through
        desired_links = {
            (
                phrase_by_id[data.phrase_id].pk,
                prompt_index[source].pk,
            )
            for data in phrases
            for source in data.sources
        }
        existing_links = {}
        seen_phrase_ids = list(seen_phrases)
        for start in range(0, len(seen_phrase_ids), IMPORT_BATCH_SIZE):
            rows = through_model.objects.filter(
                phrase_id__in=seen_phrase_ids[
                    start : start + IMPORT_BATCH_SIZE
                ]
            ).values_list("pk", "phrase_id", "prompt_id")
            existing_links.update(
                {
                    (phrase_id, prompt_id): link_id
                    for link_id, phrase_id, prompt_id in rows
                }
            )
        obsolete_link_ids = [
            link_id
            for pair, link_id in existing_links.items()
            if pair not in desired_links
        ]
        for start in range(0, len(obsolete_link_ids), IMPORT_BATCH_SIZE):
            through_model.objects.filter(
                pk__in=obsolete_link_ids[start : start + IMPORT_BATCH_SIZE]
            ).delete()
        source_links = [
            through_model(phrase_id=phrase_id, prompt_id=prompt_id)
            for phrase_id, prompt_id in desired_links
            if (phrase_id, prompt_id) not in existing_links
        ]
        through_model.objects.bulk_create(
            source_links,
            batch_size=IMPORT_BATCH_SIZE,
        )

        PhraseCategory.objects.exclude(
            pk__in={c.pk for c in seen_categories.values()} | set(retained.values()),
        ).update(is_active=False)
        return retained.keys()

    @staticmethod
    def _card_progress_rank(card):
        reviewed_at = (
            card.last_reviewed.timestamp() if card.last_reviewed else 0
        )
        return (
            reviewed_at,
            card.reps,
            card.interval_days,
            card.state != CardState.NEW,
            card.needs_revisit,
            card.suspended,
            -card.pk,
        )

    @staticmethod
    def _merged_annotation_values(target, source):
        body = target.body
        addition = source.body if source.body != target.body else ""
        if target.title and source.title and target.title != source.title:
            addition = "\n".join(part for part in (source.title, addition) if part)
        if addition:
            body = "\n\n".join(part for part in (body, addition) if part)
        values = {
            "study_later": target.study_later or source.study_later,
            "completed_at": target.completed_at or source.completed_at,
            "title": target.title or source.title,
            "body": body,
        }
        if body != target.body or values["title"] != target.title:
            values["updated_at"] = timezone.now()
        return values

    @staticmethod
    def _move_annotation_source_prefix(
        source_prefix, target_prefix, *, target_path=None, user_id=None,
        exclude_prefixes=(),
    ):
        """Move private annotations while coalescing duplicate highlights."""
        annotations = Annotation.objects.filter(
            source_key__startswith=source_prefix
        )
        if user_id is not None:
            annotations = annotations.filter(user_id=user_id)
        for prefix in exclude_prefixes:
            annotations = annotations.exclude(source_key__startswith=prefix)
        annotations = list(annotations.order_by("pk"))
        for annotation in annotations:
            source_path = target_path if target_path is not None else annotation.source_path
            target_key = (
                target_prefix
                + annotation.source_key.removeprefix(source_prefix)
            )
            duplicate = None
            if annotation.kind == AnnotationKind.HIGHLIGHT:
                duplicate = (
                    Annotation.objects.filter(
                        user_id=annotation.user_id,
                        kind=AnnotationKind.HIGHLIGHT,
                        source_path=source_path,
                        source_key=target_key,
                        start_offset=annotation.start_offset,
                        end_offset=annotation.end_offset,
                    )
                    .exclude(pk=annotation.pk)
                    .first()
                )
            if duplicate is None:
                Annotation.objects.filter(pk=annotation.pk).update(
                    source_key=target_key, source_path=source_path
                )
                continue
            Annotation.objects.filter(pk=duplicate.pk).update(
                **Command._merged_annotation_values(duplicate, annotation)
            )
            annotation.delete()

    @classmethod
    def _move_annotation_source_key(
        cls, source_key, target_key, *, target_path=None, user_id=None,
    ):
        cls._move_annotation_source_prefix(
            f"{source_key}:",
            f"{target_key}:",
            target_path=target_path,
            user_id=user_id,
        )
        annotations = Annotation.objects.filter(source_key=source_key)
        if user_id is not None:
            annotations = annotations.filter(user_id=user_id)
        annotations = list(annotations.order_by("pk"))
        for annotation in annotations:
            source_path = target_path if target_path is not None else annotation.source_path
            duplicate = None
            if annotation.kind == AnnotationKind.HIGHLIGHT:
                duplicate = (
                    Annotation.objects.filter(
                        user_id=annotation.user_id,
                        kind=AnnotationKind.HIGHLIGHT,
                        source_path=source_path,
                        source_key=target_key,
                        start_offset=annotation.start_offset,
                        end_offset=annotation.end_offset,
                    )
                    .exclude(pk=annotation.pk)
                    .first()
                )
            if duplicate is None:
                Annotation.objects.filter(pk=annotation.pk).update(
                    source_key=target_key, source_path=source_path
                )
                continue
            Annotation.objects.filter(pk=duplicate.pk).update(
                **cls._merged_annotation_values(duplicate, annotation)
            )
            annotation.delete()

    def _reconcile_personal_responses(self, response_by_key):
        """Move the latest learner version onto each newly canonical response."""
        source_plan = getattr(self, "_response_sources", {})
        content_fields = (
            "reformulation",
            "position",
            "position_claire",
            "arguments",
            "nuance",
            "conclusion",
        )
        for content_key, target_response in response_by_key.items():
            if target_response.semantic_group:
                continue
            source_ids = source_plan.get(content_key, set())
            if len(source_ids) < 2:
                continue
            versions_by_user = defaultdict(list)
            for personal in PersonalResponse.objects.filter(
                response_id__in=source_ids
            ).order_by("pk"):
                versions_by_user[personal.user_id].append(personal)
            for versions in versions_by_user.values():
                latest = max(
                    versions,
                    key=lambda item: (item.updated_at, item.pk),
                )
                target = next(
                    (
                        item
                        for item in versions
                        if item.response_id == target_response.pk
                    ),
                    None,
                )
                if target is None:
                    PersonalResponse.objects.filter(pk=latest.pk).update(
                        response_id=target_response.pk
                    )
                    target = latest
                elif latest.pk != target.pk:
                    values = {
                        field: getattr(latest, field)
                        for field in content_fields
                    }
                    values.update(
                        {
                            "created_at": min(
                                item.created_at for item in versions
                            ),
                            "updated_at": latest.updated_at,
                        }
                    )
                    PersonalResponse.objects.filter(pk=target.pk).update(
                        **values
                    )
                PersonalResponse.objects.filter(
                    pk__in=[
                        item.pk
                        for item in versions
                        if item.pk != target.pk
                    ]
                ).delete()

    def _reconcile_response_annotations(self, response_by_key):
        """Retarget notes/highlights when equivalent responses become aliases."""
        source_plan = getattr(self, "_response_sources", {})
        source_ids = {
            response_id
            for ids in source_plan.values()
            for response_id in ids
        }
        source_responses = Response.objects.in_bulk(source_ids)
        for content_key, target in response_by_key.items():
            if target.semantic_group:
                continue
            for source_id in source_plan.get(content_key, set()):
                source = source_responses.get(source_id)
                if source is None or source.content_key == target.content_key:
                    continue
                for namespace in ("response", "subject-sidebar"):
                    self._move_annotation_source_key(
                        f"{namespace}:{source.content_key}",
                        f"{namespace}:{target.content_key}",
                    )

    @transaction.atomic
    def _reconcile_response_cards(self, response_by_key):
        from study.expression.eo.history import snapshot

        all_source_plan = getattr(self, "_response_sources", {})
        self._oral_review_sessions = []
        source_plan = {
            key: ids for key, ids in all_source_plan.items()
            if not response_by_key[key].semantic_group
            or key in getattr(self, "_oral_pending_keys", set())
        }
        response_ids = {
            response_id
            for source_ids in source_plan.values()
            for response_id in source_ids
        }
        response_ids.update(
            response.pk for response in response_by_key.values()
        )
        if not response_ids:
            return

        oral_source_ids = {
            response_id
            for key, ids in source_plan.items()
            if response_by_key[key].semantic_group
            for response_id in ids | {response_by_key[key].pk}
        }
        all_oral_ids = {
            response_id
            for key, response in response_by_key.items() if response.semantic_group
            for response_id in all_source_plan.get(key, set()) | {response.pk}
        }
        response_ids.update(all_oral_ids)
        # Published review endpoints lock the session before the card. Keep that
        # order so queued old workers cannot replay an Undo across this barrier.
        sessions = list(ReviewSession.objects.select_for_update().filter(
            Q(user_id__in=Card.objects.filter(
                response_id__in=all_oral_ids,
            ).values("user_id")) | Q(user__isnull=True),
        ).order_by("pk")) if all_oral_ids else []
        self._oral_review_sessions = sessions
        cards_by_response = defaultdict(dict)
        cards = Card.objects.select_for_update().filter(
            card_type=CardType.SPINE,
            response_id__in=response_ids,
        ).order_by("pk")
        for card in cards:
            cards_by_response[card.response_id][card.user_id] = card
        for card in cards:
            if card.response_id in oral_source_ids:
                snapshot(card, "card")

        schedule_fields = (
            "state",
            "due",
            "interval_days",
            "ease",
            "reps",
            "lapses",
            "learning_step",
            "last_reviewed",
            "last_rating",
            "needs_revisit",
            "revisit_added_at",
            "started_at",
            "response_practice_started_at",
            "subject_completed_at",
            "suspended",
        )
        changed = []
        for content_key, target_response in response_by_key.items():
            source_ids = source_plan.get(content_key, set())
            target_cards = cards_by_response.get(target_response.pk, {})
            user_ids = {
                user_id
                for response_id in source_ids
                for user_id in cards_by_response.get(response_id, {})
            }
            for user_id in user_ids:
                target_card = target_cards.get(user_id)
                if target_card is None:
                    continue
                candidates = [
                    cards_by_response[response_id][user_id]
                    for response_id in source_ids
                    if user_id in cards_by_response.get(response_id, {})
                ]
                source_card = max(
                    candidates,
                    key=self._card_progress_rank,
                    default=target_card,
                )
                schedule_improves = self._card_progress_rank(
                    source_card
                ) > self._card_progress_rank(target_card)
                started_at = min(
                    (
                        card.started_at
                        for card in [target_card, *candidates]
                        if card.started_at is not None
                    ),
                    default=None,
                )
                response_practice_started_at = min(
                    (
                        card.response_practice_started_at
                        for card in [target_card, *candidates]
                        if card.response_practice_started_at is not None
                    ),
                    default=None,
                )
                subject_completed_at = min(
                    (
                        card.subject_completed_at
                        for card in [target_card, *candidates]
                        if card.subject_completed_at is not None
                    ),
                    default=None,
                )
                if (
                    not schedule_improves
                    and started_at == target_card.started_at
                    and response_practice_started_at
                    == target_card.response_practice_started_at
                    and subject_completed_at
                    == target_card.subject_completed_at
                ):
                    continue
                if schedule_improves:
                    for field in schedule_fields:
                        if field in {
                            "started_at",
                            "response_practice_started_at",
                            "subject_completed_at",
                        }:
                            continue
                        setattr(target_card, field, getattr(source_card, field))
                target_card.started_at = started_at
                target_card.response_practice_started_at = (
                    response_practice_started_at
                )
                target_card.subject_completed_at = subject_completed_at
                changed.append(target_card)

        projected_ids = {
            card.pk for card in changed if card.response_id in oral_source_ids
        }
        boundaries = {
            row["card_id"]: row["last_review_id"]
            for row in ReviewLog.objects.filter(card_id__in=projected_ids)
            .order_by().values("card_id").annotate(last_review_id=Max("pk"))
        }
        for card in changed:
            if card.pk in projected_ids:
                card.projection_review_boundary = max(
                    card.projection_review_boundary, boundaries.get(card.pk, 0),
                )
        if changed:
            Card.objects.bulk_update(changed, [*schedule_fields, "projection_review_boundary"])
        cards_by_id = {card.pk: card for card in cards}
        retired_ids = {
            card.pk for card in cards
            if card.response_id in all_oral_ids and card.response.semantic_owner_id
        }
        for session in sessions:
            if session.previous_review_id and session.previous_card_id in projected_ids | retired_ids:
                snapshot(session, "session", response=cards_by_id[session.previous_card_id].response)
                session.previous_review = None
                session.save(update_fields=["previous_review"])
        for key in getattr(self, "_oral_pending_keys", set()):
            Response.objects.filter(pk=response_by_key[key].pk).update(
                semantic_state_revision=self._oral_revisions[key],
            )

    def _reconcile_oral_review_sessions(self):
        from study.expression.eo.history import snapshot

        for session in self._oral_review_sessions:
            if session.current_card_id is None or session.current_card.response_id is None:
                continue
            source = session.current_card.response
            if source.semantic_owner_id is None:
                continue
            target = Card.objects.filter(
                user_id=session.user_id, response_id=source.semantic_owner_id,
                card_type=CardType.SPINE,
            ).first()
            if target is None:
                raise CommandError(f"Missing semantic review card for session {session.pk}")
            snapshot(session, "session", response=source)
            session.current_card = target
            if str(session.scope.get("response", "")) == str(source.pk):
                session.scope = {**session.scope, "response": str(source.semantic_owner_id)}
            # Previous card/review pointers remain intact for historical inspection.
            session.save(update_fields=["current_card", "scope"])

    def _reconcile_phrase_cards(self):
        legacy_oral_merges = (
            {} if getattr(self, "_oral_revisions", {}) else {
                **PHRASE_ID_MERGES,
                **content.tache_two_phrase_id_merges(),
            }
        )
        phrase_id_merges = legacy_oral_merges
        phrase_ids = set(phrase_id_merges)
        phrase_ids.update(phrase_id_merges.values())
        phrases = {
            phrase.phrase_id: phrase
            for phrase in Phrase.objects.filter(phrase_id__in=phrase_ids)
        }
        cards = Card.objects.filter(
            phrase__phrase_id__in=phrase_ids,
        ).select_related("phrase")
        cards_by_key = {
            (card.phrase.phrase_id, card.user_id, card.card_type): card
            for card in cards
        }
        cards_by_phrase = defaultdict(list)
        for card in cards_by_key.values():
            cards_by_phrase[card.phrase.phrase_id].append(card)
        schedule_fields = (
            "state",
            "due",
            "interval_days",
            "ease",
            "reps",
            "lapses",
            "learning_step",
            "last_reviewed",
            "last_rating",
            "needs_revisit",
            "revisit_added_at",
            "started_at",
            "suspended",
        )
        changed = []
        for source_id, target_id in phrase_id_merges.items():
            if source_id not in phrases or target_id not in phrases:
                continue
            for source_card in cards_by_phrase.get(source_id, ()):
                target_card = cards_by_key.get(
                    (target_id, source_card.user_id, source_card.card_type)
                )
                if target_card is None:
                    continue
                schedule_improves = self._card_progress_rank(
                    source_card
                ) > self._card_progress_rank(target_card)
                started_at = min(
                    (
                        value
                        for value in (
                            target_card.started_at,
                            source_card.started_at,
                        )
                        if value is not None
                    ),
                    default=None,
                )
                if (
                    not schedule_improves
                    and started_at == target_card.started_at
                ):
                    continue
                if schedule_improves:
                    for field in schedule_fields:
                        if field == "started_at":
                            continue
                        setattr(target_card, field, getattr(source_card, field))
                target_card.started_at = started_at
                changed.append(target_card)
        if changed:
            Card.objects.bulk_update(changed, schedule_fields)
        self._reconcile_phrase_learning_progress(phrase_id_merges, phrases)
        self._reconcile_phrase_annotations(phrase_id_merges)

    @staticmethod
    def _reconcile_phrase_learning_progress(phrase_id_merges, phrases):
        """Copy explicit learned state only across audited equivalent identities."""
        source_phrase_ids = {
            phrases[source_id].pk: phrases[target_id].pk
            for source_id, target_id in phrase_id_merges.items()
            if source_id in phrases and target_id in phrases
        }
        if not source_phrase_ids:
            return
        source_rows = ThemeVocabularyProgress.objects.filter(
            phrase_id__in=source_phrase_ids
        )
        existing = set(
            ThemeVocabularyProgress.objects.filter(
                phrase_id__in=source_phrase_ids.values(),
            ).values_list("user_id", "phrase_id")
        )
        additions = []
        for row in source_rows:
            target_phrase_id = source_phrase_ids[row.phrase_id]
            key = (row.user_id, target_phrase_id)
            if key in existing:
                continue
            existing.add(key)
            additions.append(ThemeVocabularyProgress(
                user_id=row.user_id,
                phrase_id=target_phrase_id,
                completed_at=row.completed_at,
            ))
        ThemeVocabularyProgress.objects.bulk_create(
            additions,
            batch_size=IMPORT_BATCH_SIZE,
            ignore_conflicts=True,
        )

    def _reconcile_phrase_annotations(self, phrase_id_merges):
        """Retarget only phrase IDs that actually have private annotations."""
        annotated_ids = set()
        for source_key in Annotation.objects.filter(
            source_key__startswith="phrase:"
        ).values_list("source_key", flat=True):
            phrase_id = source_key.removeprefix("phrase:").split(":", 1)[0]
            if phrase_id in phrase_id_merges:
                annotated_ids.add(phrase_id)
        for source_id in annotated_ids:
            self._move_annotation_source_key(
                f"phrase:{source_id}",
                f"phrase:{phrase_id_merges[source_id]}",
            )

    def _reconcile_local_phrase_directions(self):
        # Historical direction upgrades must not overwrite later learner work
        # when importing a new oral partition. Both original cards remain stored.
        if getattr(self, "_oral_revisions", {}):
            return
        cards = Card.objects.filter(
            phrase__tier="response",
            user_id__isnull=False,
            card_type__in=[
                CardType.PHRASE_PRODUCTION,
                CardType.PHRASE_RECOGNITION,
            ],
        )
        cards_by_key = {
            (card.phrase_id, card.user_id, card.card_type): card
            for card in cards
        }
        schedule_fields = (
            "state",
            "due",
            "interval_days",
            "ease",
            "reps",
            "lapses",
            "learning_step",
            "last_reviewed",
            "last_rating",
            "needs_revisit",
            "revisit_added_at",
            "started_at",
        )
        changed = []
        for (phrase_id, user_id, card_type), source_card in cards_by_key.items():
            if card_type != CardType.PHRASE_RECOGNITION:
                continue
            target_card = cards_by_key.get(
                (phrase_id, user_id, CardType.PHRASE_PRODUCTION)
            )
            if target_card is None:
                continue
            schedule_improves = self._card_progress_rank(
                source_card
            ) > self._card_progress_rank(target_card)
            started_at = min(
                (
                    value
                    for value in (
                        target_card.started_at,
                        source_card.started_at,
                    )
                    if value is not None
                ),
                default=None,
            )
            if (
                not schedule_improves
                and started_at == target_card.started_at
            ):
                continue
            if schedule_improves:
                for field in schedule_fields:
                    if field == "started_at":
                        continue
                    setattr(target_card, field, getattr(source_card, field))
            target_card.started_at = started_at
            changed.append(target_card)
        if changed:
            Card.objects.bulk_update(changed, schedule_fields)

    def _reconcile_written_response_completions(self, response_by_key):
        for key, source_ids in self._written_completion_sources.items():
            if source_ids:
                # Only previous live owners can contribute; archived markers
                # must not turn a subject back to Terminé after it was unchecked.
                source_markers = WrittenResponseCompletion.objects.filter(
                    response_id__in=source_ids,
                ).order_by().values("user_id").annotate(first_completed=Min("completed_at"))
                WrittenResponseCompletion.objects.bulk_create(
                    [
                        WrittenResponseCompletion(
                            user_id=row["user_id"], response_id=response_by_key[key].pk,
                            completed_at=row["first_completed"],
                        )
                        for row in source_markers
                    ],
                    ignore_conflicts=True,
                    batch_size=IMPORT_BATCH_SIZE,
                )

    def _sync_cards(self, response_by_key, user=None):
        """Create one card per studyable item; never reset existing state."""
        responses = list(response_by_key.values())
        existing_response_ids = set(
            Card.objects.filter(
                user=user,
                card_type=CardType.SPINE,
            ).values_list("response_id", flat=True)
        )
        existing_response_ids.update(written_response_ids().values_list("pk", flat=True))
        Card.objects.bulk_create(
            [
                Card(
                    user=user,
                    card_type=CardType.SPINE,
                    response=response,
                )
                for response in responses
                if response.pk not in existing_response_ids
            ],
            ignore_conflicts=True,
            batch_size=IMPORT_BATCH_SIZE,
        )

        phrases = list(active_phrases().filter(is_active=True))
        phrase_card_types = (
            (CardType.PHRASE_PRODUCTION, phrases),
            (
                CardType.PHRASE_RECOGNITION,
                [phrase for phrase in phrases if phrase.tier == "shared"],
            ),
        )
        for card_type, eligible_phrases in phrase_card_types:
            existing_phrase_ids = set(
                Card.objects.filter(
                    user=user,
                    card_type=card_type,
                ).values_list("phrase_id", flat=True)
            )
            Card.objects.bulk_create(
                [
                    Card(
                        user=user,
                        card_type=card_type,
                        phrase=phrase,
                    )
                    for phrase in eligible_phrases
                    if phrase.pk not in existing_phrase_ids
                ],
                ignore_conflicts=True,
                batch_size=IMPORT_BATCH_SIZE,
            )
