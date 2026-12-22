"""EE3 titles are answer content, not synthesis text or a new study identity."""

import json
import hashlib
import re
from dataclasses import replace
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from django.utils.html import escape

from study.catalogue import loader as content
from study.management.commands.import_content import Command
from study.models import (
    Annotation,
    AnnotationKind,
    Card,
    CardState,
    CardType,
    ContentImportState,
    OralStateSnapshot,
    PersonalResponse,
    Prompt,
    Response,
    ReviewLog,
    ReviewSession,
)
from study.expression.eo.history import snapshot, variant_annotation_key
from study.expression.personalization import effective_response
from study.navigation.routing import prompt_detail_url

from . import factories
from .test_ee_tache_three_memory_translations import AnnotationRootText


SOURCE_TITLE_DIGEST = (
    "3711a94be5902bd16959edf7562a7339db6479a0994bce397295cbfe61d0e518"
)


class EeTacheThreeTitleContentTests(SimpleTestCase):
    def test_monthly_sources_retain_the_published_titles(self):
        source_titles = []
        for path in sorted(content.EE_TACHE_THREE_RESPONSES_DIR.glob("*.md")):
            text = path.read_text(encoding="utf-8")
            source_titles.extend(
                f"{path.stem}|{label}|{heading}"
                for label, heading in re.findall(
                    r"^## (Combinaison[^\n]*)\n.*?^### ([^\n]+)$",
                    text,
                    re.MULTILINE | re.DOTALL,
                )
            )
        self.assertEqual(len(source_titles), 138)
        self.assertEqual(
            hashlib.sha256("\n".join(source_titles).encode()).hexdigest(),
            SOURCE_TITLE_DIGEST,
        )

    def test_all_source_totals_include_the_title_without_changing_part_counts(self):
        count = 0
        for path in content.EE_TACHE_THREE_RESPONSES_DIR.glob("*.md"):
            text = path.read_text(encoding="utf-8")
            essays = content._ee_tache_three_parse_essays(text)
            totals = re.findall(r"\*\*Total : (\d+) mots \(titre compris\)\*\*", text)
            syntheses = re.findall(r"Partie 1 — Synthèse \((\d+) mots\)", text)
            positions = re.findall(r"Partie 2 — Point de vue personnel \((\d+) mots\)", text)
            self.assertEqual(len(totals), len(essays))
            self.assertEqual(len(syntheses), len(essays))
            self.assertEqual(len(positions), len(essays))
            for essay, total, synthese, position in zip(essays, totals, syntheses, positions):
                with self.subTest(path=path.name, label=essay["label"]):
                    answer = content.ee_tache_three_answer_text(
                        essay["heading"], essay["synthese"], essay["point_de_vue"],
                    )
                    self.assertEqual(int(total), content._ee_word_count(answer))
                    self.assertEqual(int(synthese), content._ee_word_count(essay["synthese"]))
                    self.assertEqual(int(position), content._ee_word_count(essay["point_de_vue"]))
                    self.assertTrue(120 <= int(total) <= 180)
                    self.assertTrue(40 <= int(synthese) <= 60)
                    self.assertTrue(80 <= int(position) <= 120)
                    count += 1
        self.assertEqual(count, 138)

    def test_each_model_uses_the_canonical_monthly_answer(self):
        responses = content.parse_ee_tache_three_responses()
        sources = {
            row.content_key: row
            for month in content.load_ee_tache_three_months()
            for row in month.combinaisons
        }
        self.assertEqual(len(responses), 78)
        self.assertEqual(sum(len(row.prompts) for row in responses), 138)
        for row in responses:
            with self.subTest(key=row.content_key):
                source = sources[row.content_key]
                self.assertEqual(row.reformulation, source.heading)
                self.assertEqual(row.position, source.synthese)
                self.assertEqual(row.position_claire, source.point_de_vue)
                answer = content.ee_tache_three_answer_text(
                    row.reformulation, row.position, row.position_claire,
                )
                self.assertTrue(row.body.endswith(answer))
                self.assertTrue(120 <= content._ee_word_count(answer) <= 180)
                self.assertTrue(40 <= content._ee_word_count(row.position) <= 60)
                self.assertTrue(80 <= content._ee_word_count(row.position_claire) <= 120)
                self.assertNotRegex(answer, r"https?://|www\.")

    def test_source_parser_rejects_a_title_that_pushes_the_total_over_180(self):
        source = (
            "## Combinaison 1\n\n**Sujet :** Un débat\n\n### Un titre\n\n"
            "**Partie 1 — Synthèse (60 mots)**\n\n"
            + " ".join(["synthèse"] * 60)
            + "\n\n**Partie 2 — Point de vue personnel (120 mots)**\n\n"
            + " ".join(["opinion"] * 120)
            + "\n\n**Total : 180 mots**"
        )
        with self.assertRaisesMessage(ValueError, "including title) has 182 words"):
            content._ee_tache_three_parse_essays(source)

    def test_parser_validates_the_effective_answer_with_its_title(self):
        months = content.load_ee_tache_three_months()
        response = months[0].combinaisons[3]
        body_count = content._ee_word_count(
            response.synthese + " " + response.point_de_vue
        )
        invalid = replace(
            response,
            heading=" ".join(["titre"] * (181 - body_count)),
        )
        months = (replace(months[0], combinaisons=(invalid,)),)
        with self.assertRaisesMessage(ValueError, "including title) has 181 words"):
            content.parse_ee_tache_three_responses(months)


class EeTacheThreeTitlePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        command = Command()
        cls.months = content.load_ee_tache_three_months()
        tasks = command._import_sections(content.load_sections())
        cls.themes = command._import_themes(content.ee_tache_three_themes(cls.months), tasks)
        cls.families = command._import_families(content.ee_tache_three_families(cls.months))
        cls.responses = content.parse_ee_tache_three_responses(cls.months)
        rows = command._import_responses(cls.responses, cls.themes, cls.families)
        command._import_prompts(cls.responses, rows, cls.themes, cls.families)
        cls.task = tasks["ee/tache-3"]
        cls.user = factories.make_user()

    def setUp(self):
        self.command = Command()
        self.client.force_login(self.user)
        self.prompt = Prompt.objects.get(content_key="ee-tache3:janvier:combinaison-1")

    def copied_answer(self, page):
        payload = re.search(
            r'<script id="ee-tache-three-response-content" type="application/json">(.*?)</script>',
            page.content.decode(), re.DOTALL,
        )
        self.assertIsNotNone(payload)
        return json.loads(payload.group(1))

    def annotation_text(self, page):
        parser = AnnotationRootText()
        parser.feed(page.content.decode())
        prefix = f"response:{self.prompt.content_key}:variant-"
        keys = [key for key in parser.roots if key.startswith(prefix)]
        self.assertEqual(len(keys), 1)
        return parser.roots[keys[0]]

    def test_title_is_in_the_answer_and_copy_including_for_an_equivalent_subject(self):
        sources = {
            row.content_key: row
            for month in self.months
            for row in month.combinaisons
        }
        for key in (
            self.prompt.content_key,
            self.prompt.response.prompts.filter(is_canonical=False).first().content_key,
            "ee-tache3:mai:combinaison-4",
            "ee-tache3:janvier:combinaison-4",
        ):
            with self.subTest(key=key):
                prompt = Prompt.objects.get(content_key=key)
                page = self.client.get(prompt_detail_url(prompt))
                self.assertEqual(page.status_code, 200)
                row = sources[key]
                answer = "\n\n".join((row.heading, row.synthese, row.point_de_vue))
                self.assertEqual(self.copied_answer(page), answer)
                self.assertContains(
                    page, f'<h2 class="spine-text">{row.heading}</h2>', html=True,
                )
                self.assertContains(page, 'aria-label="Réponse complète"', count=1)
                self.assertContains(page, '<div class="spine-label">Réponse modèle</div>', html=True)
                self.assertContains(page, 'class="detail-head detail-head--compact"')
                self.assertContains(page, f"<p data-eo3-read-prompt>{escape(prompt.text)}</p>", html=True)
                self.assertNotContains(page, "120–180 mots · Partie 1")
                rendered = page.content.decode()
                self.assertLess(
                    rendered.index('class="detail-head detail-head--compact"'),
                    rendered.index('class="prompt-nav prompt-nav--subject"'),
                )
                self.assertLess(
                    rendered.index('class="prompt-nav prompt-nav--subject"'),
                    rendered.index("tache-two-consigne"),
                )
                self.assertLess(
                    rendered.index("tache-two-consigne"),
                    rendered.index("section-card--ee-documents"),
                )
                self.assertLess(
                    rendered.index("section-card--ee-documents"),
                    rendered.index("section-card--ee-response"),
                )
                self.assertNotContains(page, "data-outline-label")
                self.assertContains(
                    page, f'<p class="spine-text">{escape(row.point_de_vue)}</p>', html=True, count=1,
                )
                self.assertNotContains(page, '<p class="reform">')
                self.assertContains(
                    page, f"Total : {content._ee_word_count(answer)} mots, titre compris",
                )
                self.assertNotIn("Document 1", answer)
                self.assertNotIn("Partie 1", answer)
                self.assertNotIn("Total :", answer)

    def test_changing_the_title_does_not_shift_the_existing_annotation_root(self):
        before = self.client.get(prompt_detail_url(self.prompt))
        Response.objects.filter(pk=self.prompt.response_id).update(
            reformulation="Un autre titre pour la réponse",
        )
        after = self.client.get(prompt_detail_url(self.prompt))
        self.assertEqual(self.annotation_text(before), self.annotation_text(after))
        self.assertNotIn(self.prompt.response.reformulation, self.annotation_text(before))
        self.assertNotIn("Total :", self.annotation_text(before))

    def test_grouped_response_preserves_historical_annotation_whitespace(self):
        text = self.annotation_text(self.client.get(prompt_detail_url(self.prompt)))
        response = self.prompt.response
        section_separator = "\n        \n      \n\n      \n        \n          "

        documents_label = text.index("Documents sources")
        part_one_label = text.index("Partie 1 — Synthèse")
        part_two_label = text.index("Partie 2 — Point de vue personnel")
        part_one_end = text.index(response.position, part_one_label) + len(response.position)
        part_two_end = (
            text.index(response.position_claire, part_two_label)
            + len(response.position_claire)
        )

        self.assertEqual(text[:documents_label], "\n      \n      \n        \n          ")
        self.assertTrue(text[:part_one_label].endswith(section_separator))
        self.assertEqual(text[part_one_end:part_two_label], section_separator)
        self.assertEqual(text[part_two_end:], "\n        \n      \n      ")

    def test_personal_title_and_titleless_correspondence_are_not_replaced(self):
        personal = PersonalResponse.objects.create(
            user=self.user, response=self.prompt.response,
            reformulation="Mon titre <personnel>",
            position="Madame, Monsieur,\n\nMerci pour votre message.",
            position_claire="Voici mon avis.\n\nCordialement,\nCamille",
        )
        for heading in ("Mon titre <personnel>", ""):
            with self.subTest(heading=heading):
                personal.reformulation = heading
                personal.save(update_fields=["reformulation"])
                before = PersonalResponse.objects.values().get(pk=personal.pk)
                page = self.client.get(prompt_detail_url(self.prompt))
                expected = "\n\n".join(part for part in (
                    heading, personal.position, personal.position_claire,
                ) if part)
                self.assertEqual(self.copied_answer(page), expected)
                self.assertContains(
                    page, f'<p class="spine-text">{escape(personal.position_claire)}</p>', html=True,
                )
                self.assertContains(page, f"Total : {content._ee_word_count(expected)} mots")
                self.assertNotIn(self.prompt.response.reformulation, self.copied_answer(page))
                self.assertNotIn(self.prompt.response.reformulation, self.annotation_text(page))
                if heading:
                    self.assertContains(page, "Mon titre &lt;personnel&gt;")
                else:
                    self.assertNotContains(page, "titre compris")
                self.assertEqual(PersonalResponse.objects.values().get(pk=personal.pk), before)

    def test_ee3_reset_publishes_only_the_selected_answers_and_clears_all_existing_overrides(self):
        migration = import_module("study.migrations.0100_publish_ee3_education_and_health")
        author = factories.make_user("corn")
        author.is_staff = author.is_superuser = True
        author.save()
        self.client.force_login(author)
        school = Prompt.objects.get(content_key="ee-tache3:juillet:combinaison-10")
        meal = Prompt.objects.get(content_key="ee-tache3:janvier:combinaison-12")
        outside = Prompt.objects.get(content_key="ee-tache3:mai:combinaison-4")

        def edit(user, prompt, title):
            return PersonalResponse.objects.create(
                user=user, response=prompt.response, source_prompt=prompt,
                reformulation=title, position=prompt.response.position,
                position_claire=prompt.response.position_claire + " Voilà mon choix.",
            )

        school_edit = edit(author, school, "Mon école")
        meal_edit = edit(author, meal, "Mon repas")
        other = edit(self.user, school, "Ma version privée")
        outside_edit = edit(author, outside, "Un autre thème")
        for saved in (school_edit, other, outside_edit):
            snapshot(saved, "personal")
        OralStateSnapshot.objects.update(created_at=migration.REQUESTED_AT)
        PersonalResponse.objects.update(updated_at=migration.REQUESTED_AT)
        later = edit(author, self.prompt, "Une modification ultérieure")
        PersonalResponse.objects.filter(pk=later.pk).update(updated_at=migration.REQUESTED_AT + timedelta(seconds=1))
        mark = Annotation.objects.create(
            user=author, task=self.task, kind=AnnotationKind.HIGHLIGHT, source_path=prompt_detail_url(school),
            source_key=variant_annotation_key(school, effective_response(school.response, author, prompt=school)),
            quote="mon choix", start_offset=10, end_offset=19,
        )
        migration.publish_answers(apps, SimpleNamespace(connection=connection))
        rows = self.command._import_responses(self.responses, self.themes, self.families)
        self.command._import_prompts(self.responses, rows, self.themes, self.families)

        self.assertCountEqual(PersonalResponse.objects.all(), [later])
        self.assertFalse(OralStateSnapshot.objects.filter(kind="personal").exists())
        self.assertEqual(
            self.client.get(prompt_detail_url(outside)).context["response_content"],
            effective_response(outside.response, None, prompt=outside),
        )
        self.assertTrue(self.client.get(prompt_detail_url(self.prompt)).context["response_content"].is_personal)
        for saved, prompt in ((school_edit, school), (school_edit, school.response.canonical_prompt), (meal_edit, meal)):
            with self.subTest(key=prompt.content_key):
                page = self.client.get(prompt_detail_url(prompt))
                self.assertContains(page, "Réponse modèle")
                self.assertNotContains(page, "Ma réponse")
                self.assertEqual(self.copied_answer(page), "\n\n".join((
                    saved.reformulation, saved.position, saved.position_claire,
                )))
                self.assertFalse(page.context["response_content"].is_personal)
        mark.refresh_from_db()
        self.assertEqual(mark.source_key, self.client.get(prompt_detail_url(school)).context["ee_annotation_key"])
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(prompt_detail_url(meal)).context["response_content"].reformulation, "Mon repas")
        shared = self.client.get(prompt_detail_url(school))
        self.assertEqual(shared.context["response_content"].reformulation, "Mon école")
        self.assertNotContains(shared, "Ma réponse")
        self.assertNotContains(shared, "Ma version privée")

        # An actual change to the bundled subject must still reach the model.
        original = next(row for row in self.responses if row.content_key == meal.response.content_key)
        revised = replace(original, reformulation="Un nouveau titre", body_hash="new-source-revision")
        self.command._import_responses([revised], self.themes, self.families)
        meal.response.refresh_from_db()
        self.assertEqual(meal.response.reformulation, revised.reformulation)

    def test_reset_without_an_author_copy_removes_inactive_ee3_drafts_but_not_other_tasks(self):
        migration = import_module("study.migrations.0100_publish_ee3_education_and_health")
        oral = factories.make_response()
        for response in (self.prompt.response, oral):
            saved = PersonalResponse.objects.create(
                user=self.user, response=response, position="Mon brouillon", is_active=response == oral,
            )
            snapshot(saved, "personal")
        PersonalResponse.objects.update(updated_at=migration.REQUESTED_AT)
        OralStateSnapshot.objects.update(created_at=migration.REQUESTED_AT)

        migration.publish_answers(apps, SimpleNamespace(connection=connection))

        self.assertEqual(PersonalResponse.objects.get().response, oral)
        self.assertEqual(OralStateSnapshot.objects.get().response, oral)

    def test_uniform_revert_keeps_the_already_published_answer_and_later_private_edits(self):
        migration = import_module("study.migrations.0101_restore_ee3_quebec_uniform")
        prompt = Prompt.objects.get(content_key=migration.SUBJECT)
        response = prompt.response
        response.position_claire = "L’avis déjà publié."
        response.save(update_fields=["position_claire"])
        ContentImportState.objects.create(pk=f"ee3:{response.pk}", fingerprint=migration.REWRITE)
        author = factories.make_user("corn")
        author.is_staff = author.is_superuser = True
        author.save()
        later = PersonalResponse.objects.create(
            user=author, response=response, position="Ma synthèse.", position_claire="Mon brouillon suivant.",
        )
        PersonalResponse.objects.filter(pk=later.pk).update(updated_at=migration.REQUESTED_AT + timedelta(seconds=1))

        migration.restore_uniform(apps, SimpleNamespace(connection=connection))
        self.command._import_responses(self.responses, self.themes, self.families)

        page = self.client.get(prompt_detail_url(prompt))
        self.assertEqual(page.context["response_content"].position_claire, response.position_claire)
        self.assertTrue(PersonalResponse.objects.filter(pk=later.pk).exists())

    def test_uniform_revert_publishes_a_newly_saved_answer_verbatim_only_for_this_subject(self):
        migration = import_module("study.migrations.0101_restore_ee3_quebec_uniform")
        prompt = Prompt.objects.get(content_key=migration.SUBJECT)
        author = factories.make_user("corn")
        author.is_staff = author.is_superuser = True
        author.save()
        saved = PersonalResponse.objects.create(
            user=author, response=prompt.response, reformulation="Mon titre", position="Ma synthèse.",
            position_claire="Mon avis, sans réécriture.",
        )
        other = PersonalResponse.objects.create(user=self.user, response=prompt.response, position="Privé")
        unrelated = PersonalResponse.objects.create(user=author, response=self.prompt.response, position="Autre sujet")
        PersonalResponse.objects.update(updated_at=migration.REQUESTED_AT)

        migration.restore_uniform(apps, SimpleNamespace(connection=connection))
        rows = self.command._import_responses(self.responses, self.themes, self.families)
        self.command._import_prompts(self.responses, rows, self.themes, self.families)

        self.assertCountEqual(PersonalResponse.objects.all(), [other, unrelated])
        self.client.force_login(author)
        page = self.client.get(prompt_detail_url(prompt))
        self.assertFalse(page.context["response_content"].is_personal)
        self.assertEqual(self.copied_answer(page), "\n\n".join((
            saved.reformulation, saved.position, saved.position_claire,
        )))

    def test_reimport_preserves_identity_private_state_and_historical_snapshots(self):
        response = self.prompt.response
        response.reformulation = "Ancien titre conservé dans l’historique"
        response.body = "Ancien contenu archivé"
        response.body_hash = "old-content-hash"
        response.save(update_fields=["reformulation", "body", "body_hash"])
        now = timezone.now()
        personal = PersonalResponse.objects.create(
            user=self.user, response=response, reformulation="Mon propre titre",
            position="Ma synthèse personnelle.", position_claire="Mon avis personnel.",
        )
        card = Card.objects.create(
            user=self.user, response=response, card_type=CardType.SPINE,
            state=CardState.REVIEW, reps=9, lapses=2, interval_days=21, due=now,
            started_at=now, response_practice_started_at=now, subject_completed_at=now,
        )
        for kind in (AnnotationKind.NOTE, AnnotationKind.HIGHLIGHT):
            Annotation.objects.create(
                user=self.user, task=self.task, kind=kind,
                source_key=f"response:{response.content_key}",
                source_path=prompt_detail_url(self.prompt),
                quote="Les deux documents", body="Ma note à conserver",
                start_offset=12, end_offset=30, completed_at=now,
            )
        log = ReviewLog.objects.create(
            user=self.user, card=card, rating=3, state_before="learning", state_after="review",
            card_before={"title": response.reformulation, "body": response.body},
        )
        ReviewSession.objects.create(
            user=self.user, current_card=card, previous_card=card, previous_review=log,
            scope={"part": "ee", "task": "tache-3"},
        )
        snapshot(personal, "personal")
        snapshot(card, "card")
        models = (PersonalResponse, Card, Annotation, ReviewLog, ReviewSession, OralStateSnapshot)
        saved = {model: list(model.objects.order_by("pk").values()) for model in models}
        prompt_ids = dict(Prompt.objects.values_list("content_key", "pk"))
        response_ids = dict(Response.objects.values_list("content_key", "pk"))
        for _ in range(2):
            rows = self.command._import_responses(self.responses, self.themes, self.families)
            self.command._import_prompts(self.responses, rows, self.themes, self.families)
            self.command._reconcile_personal_responses(rows)
            self.command._reconcile_response_annotations(rows)
            self.command._reconcile_response_cards(rows)
            self.assertEqual(dict(Prompt.objects.values_list("content_key", "pk")), prompt_ids)
            self.assertEqual(dict(Response.objects.values_list("content_key", "pk")), response_ids)
            for model in models:
                self.assertEqual(list(model.objects.order_by("pk").values()), saved[model])
            response.refresh_from_db()
            self.assertEqual(response.reformulation, "Distributeurs scolaires : la santé d’abord")
            self.assertIn(response.reformulation, response.body)
