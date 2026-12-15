import json
import re
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from study.catalogue import loader as content
from study.accounts.services import provision_user_study_data
from study.expression.ee.annotations import rendered_writing_body
from study.expression.ee.formulations.catalogue import get_ee_formulations
from study.expression.ee.formulations.progress import formulation_language_content_key
from study.expression.ee.prompts import display_writing_prompt
from study.management.commands.import_content import Command
from study.models import (
    Annotation,
    AnnotationKind,
    CardState,
    CardType,
    MemoryQuestionProgress,
    PersonalResponse,
    PersonalWritingResponse,
    Phrase,
    Task,
    ThemeVocabularyProgress,
    SubjectRetry,
    WritingSimulationAttempt,
    WritingSimulationAttemptStatus,
    WritingSujet,
    WritingSujetAdoptedActivity,
    WritingSujetCompletion,
    WritingResponseOverride,
    WrittenSubjectReset,
)
from study.templatetags.study_markdown import french_wordcount
from study.expression.ee.responses import model_version_keys, writing_model_versions
from study.views.helpers import expression_task_summaries

from . import factories
from .vocabulary_assertions import assert_vocabulary_lot_tables


_QUE = r"qu(?:e\b|['’])"
_EE2_FORMULATION_THEMES = ("voyages", "vie-quartier", "travail")
_SUBJUNCTIVE_TRIGGER_RE = re.compile(
    "|".join(
        (
            rf"\b(?:pour|afin|bien|sans|quoique|à condition)\s+{_QUE}",
            rf"\b(?:éviter|évite|évitent|éviterait|éviteraient)"
            rf"(?:\s+[a-zà-ÿ]+){{0,3}}\s+{_QUE}",
            rf"\bavant(?:\s+même)?\s+{_QUE}",
            rf"\bil\s+(?:faut|faudrait|suffit|suffirait)"
            rf"(?:\s+[a-zà-ÿ]+){{0,3}}\s+{_QUE}",
            rf"\bil\s+(?:vaut|vaudrait)(?:\s+[a-zà-ÿ]+){{0,2}}"
            rf"\s+mieux\s+{_QUE}",
            rf"\bil\s+est(?:\s+[a-zà-ÿ]+){{0,3}}\s+"
            rf"(?:essentiel|important|nécessaire|indispensable|préférable|"
            rf"souhaitable)(?:\s+[a-zà-ÿ]+){{0,2}}\s+{_QUE}",
            rf"\b(?:j['’](?:aimerais|aurais|ai)|"
            rf"je\s+(?:souhaite|voudrais|veux|propose|recommande|préfère|suis)|"
            rf"tu\s+veux|nous\s+(?:souhaitons|proposons|recommandons|sommes)|"
            rf"elle\s+a\s+exigé)(?:\s+[a-zà-ÿ'’]+){{0,4}}\s+{_QUE}",
            rf"\b(?:ravi|ravie|ravis|ravies|heureux|heureuse|content|contente|"
            rf"super\s+nouvelle)(?:\s+[a-zà-ÿ]+){{0,2}}\s+{_QUE}",
        )
    ),
    re.IGNORECASE,
)


class EeWritingContentTests(SimpleTestCase):
    def test_prompt_display_removes_only_leading_extraction_labels(self):
        question = "Vivre avec une personne âgée : comment faire ?"
        for prefix in (
            "Analysez le sujet d'examen suivant : ",
            "INFOS FAMILLES ",
            "\nCopier le sujet\n\nAnalysez le sujet d’examen suivant : INFOS FAMILLES\n",
        ):
            with self.subTest(prefix=prefix):
                self.assertEqual(display_writing_prompt(prefix + question), question)
        for text in ("", question, "Vous lisez « INFOS FAMILLES ». Racontez votre expérience."):
            with self.subTest(text=text):
                self.assertEqual(display_writing_prompt(text), text)

    def test_monthly_and_aggregate_sources_contain_no_extraction_prefixes(self):
        for tache in (1, 2):
            directory = content.EE_TACHE_DIRS[tache]
            paths = [*sorted((directory / "subjects").glob("*.json"))]
            paths.extend(directory / f"sujets-2025.{extension}" for extension in ("json", "md"))
            for path in paths:
                with self.subTest(path=path):
                    source = path.read_text(encoding="utf-8")
                    self.assertNotIn("Analysez le sujet d'examen suivant", source)
                    self.assertNotIn("INFOS FAMILLES", source)
                    self.assertNotIn("Copier le sujet", source)

    def test_default_examiner_prompts_are_loaded_once_per_process(self):
        content._load_default_ee_ai_examiner_prompt.cache_clear()

        with patch.object(
            content,
            "_load_master_prompt",
            wraps=content._load_master_prompt,
        ) as load_prompt:
            for tache in (1, 2, 3):
                content.load_ee_ai_examiner_prompt(tache)
                content.load_ee_ai_examiner_prompt(tache)

        self.assertEqual(load_prompt.call_count, 3)

    def test_written_examiner_prompts_include_scoring_guidance(self):
        for tache in (1, 2, 3):
            task_prompt = content.load_ee_ai_examiner_prompt(tache)
            self.assertIn(
                f"Expression écrite, Tâche {tache}",
                task_prompt,
            )
            self.assertIn("linguistic:", task_prompt)
            self.assertIn("pragmatic:", task_prompt)
            self.assertIn("sociolinguistic:", task_prompt)
            self.assertIn("estimated task-level CEFR", task_prompt)
            self.assertIn(
                "best-estimate projected " + "T" + "CF writing score",
                task_prompt,
            )
            self.assertIn("projected NCLC", task_prompt)
            self.assertIn("1 = A1; 2–5 = A2", task_prompt)
            self.assertIn("16–20 = NCLC 10 or higher", task_prompt)
            self.assertIn(
                "Choose CEFR first, derive the point",
                task_prompt,
            )
            self.assertIn(
                "may cross an adjacent CEFR or NCLC boundary",
                task_prompt,
            )
            self.assertRegex(
                task_prompt,
                r"six\s+task-level judgments from two independent evaluations",
            )
            self.assertNotIn("NCLC 8 readiness", task_prompt)
        self.assertNotEqual(
            content.load_ee_ai_examiner_prompt(1),
            content.load_ee_ai_examiner_prompt(2),
        )
        self.assertNotEqual(
            content.load_ee_ai_examiner_prompt(2),
            content.load_ee_ai_examiner_prompt(3),
        )

    def test_displayed_word_count_uses_the_validated_french_rules(self):
        text = "Aujourd’hui, l’auteur explique qu’un week-end bien organisé aide."
        self.assertEqual(
            french_wordcount(text),
            content._ee_word_count(text),
        )

    def test_advanced_author_responses_use_natural_subjunctive_triggers(
        self,
    ):
        responses = []
        for tache in (2,):
            responses.extend(
                (tache, sujet.source_key, version.body)
                for category in content.load_ee_writing_categories(tache)
                for sujet in category.sujets
                for version in sujet.versions
                if version.origin == "author"
            )
        responses.extend(
            (
                3,
                content_key,
                f"{response['synthese']} {response['point_de_vue']}",
            )
            for content_key, response in (
                content.load_ee_tache_three_author_responses().items()
            )
        )

        self.assertEqual(
            {
                tache: sum(item[0] == tache for item in responses)
                for tache in (2, 3)
            },
            {2: 3, 3: 10},
        )
        for tache, content_key, body in responses:
            with self.subTest(tache=tache, content_key=content_key):
                trigger_count = len(_SUBJUNCTIVE_TRIGGER_RE.findall(body))
                self.assertGreaterEqual(trigger_count, 1)
                self.assertLessEqual(trigger_count, 2)

    def test_final_equivalence_counts_match_the_audited_corpora(self):
        expected = {
            1: (41, 116, 63),
            2: (36, 104, 70),
            3: (35, 95, 78),
        }
        for tache, counts in expected.items():
            group_count, grouped_count, distinct_count = counts
            groups = content.load_ee_equivalent_groups(tache)
            with self.subTest(tache=tache):
                self.assertEqual(len(groups), group_count)
                self.assertEqual(
                    sum(len(group.members) for group in groups),
                    grouped_count,
                )
                self.assertEqual(
                    138 - grouped_count + group_count,
                    distinct_count,
                )

    def test_task_two_titles_follow_the_requested_format(self):
        sources = {
            sujet.source_key: sujet
            for category in content.load_ee_writing_categories(2)
            for sujet in category.sujets
        }
        self.assertEqual(
            sources["ee-tache2:janvier:combinaison-6"].versions[0].body.splitlines()[0],
            "Mon expérience aux États-Unis",
        )
        self.assertEqual(
            sources["ee-tache2:janvier:combinaison-12"].versions[0].body.splitlines()[0],
            "Coucou Aaron et Perla,",
        )
        self.assertEqual(
            sources["ee-tache2:janvier:combinaison-2"].versions[0].body.splitlines()[:2],
            ["Mon parcours en français", ""],
        )
        article = sources["ee-tache2:avril:combinaison-14"]
        email = sources["ee-tache2:juin:combinaison-2"]
        self.assertEqual(len(article.versions), 1)
        self.assertEqual(len(email.versions), 1)
        self.assertTrue(all(not version.body.startswith("Objet :") for version in article.versions))
        self.assertEqual(
            email.versions[0].body.splitlines()[0], "Objet : Retour sur notre journée de formation",
        )
        mapping = content.ee_canonical_by_content_key(2)
        self.assertEqual(mapping.get(email.source_key, email.source_key), email.source_key)
        self.assertEqual(mapping["ee-tache2:mai:combinaison-7"], article.source_key)

    def test_published_answers_and_copy_prompts_do_not_promote_study_sites(self):
        texts = [content.load_ee_ai_examiner_prompt(tache) for tache in (1, 2, 3)]
        for tache in (1, 2):
            for category in content.load_ee_writing_categories(tache):
                for sujet in category.sujets:
                    for version in sujet.versions:
                        body = version.body
                        if sujet.source_key == "ee-tache2:janvier:combinaison-2" and version.origin == "practice":
                            # A single reference quoted verbatim from the saved practice answer.
                            body = body.replace("j’ai utilisé le site Kwiziq ainsi que", "", 1)
                        texts.append(body)
        for text in texts:
            self.assertNotRegex(
                text.lower(),
                r"formation.tcf|r[ée]ussir.tcf|kwiziq|innerfrench|learn adebi",
            )

    def test_every_distinct_tache_one_and_two_subject_has_a_valid_response(self):
        expected = {1: (11, 63, 60, 120), 2: (13, 70, 120, 150)}
        for tache, (theme_count, canonical_count, minimum, maximum) in expected.items():
            with self.subTest(tache=tache):
                categories = content.load_ee_writing_categories(tache)
                sujets = [
                    sujet
                    for category in categories
                    for sujet in category.sujets
                ]
                canonical = [sujet for sujet in sujets if sujet.versions]
                versions = [
                    version
                    for sujet in canonical
                    for version in sujet.versions
                ]

                self.assertEqual(len(categories), theme_count)
                self.assertEqual(len(sujets), 138)
                self.assertEqual(len(canonical), canonical_count)
                self.assertTrue(versions)
                for version in versions:
                    ceiling = 180 if version.origin == "practice" else maximum
                    self.assertLessEqual(
                        minimum, content._ee_word_count(version.body), version.origin,
                    )
                    self.assertLessEqual(
                        content._ee_word_count(version.body), ceiling, version.origin,
                    )
                    if tache == 2 and version.origin != "practice":
                        self.assertTrue(minimum <= len(version.body.split()) <= maximum)
                if tache == 2:
                    self.assertEqual(len(versions), canonical_count)
                    self.assertEqual(sum(v.origin == "practice" for v in versions), 55)
                else:
                    self.assertEqual(len(versions), 63)
                    self.assertTrue(all(
                        not re.search(r"\bCorn\b", version.body)
                        for version in versions
                    ))
                self.assertEqual(
                    {version.origin for version in versions},
                    {"author"} if tache == 1 else {"author", "original", "practice"},
                )
                for sujet in canonical:
                    origins = [version.origin for version in sujet.versions]
                    if "author" in origins:
                        self.assertEqual(origins[0], "author")
                        self.assertEqual(
                            origins,
                            sorted(
                                origins,
                                key={"author": 0, "original": 1}.get,
                            ),
                        )

    def test_trimmed_themes_keep_only_their_main_response(self):
        categories = {
            category.slug: category
            for category in content.load_ee_writing_categories(1)
        }
        for theme, expected_count in (("invitations", 9), ("sorties", 8), ("accueil", 5)):
            with self.subTest(theme=theme):
                canonical = [
                    sujet for sujet in categories[theme].sujets
                    if sujet.slug == sujet.canonical_slug
                ]
                self.assertEqual(len(canonical), expected_count)
                for sujet in canonical:
                    self.assertEqual(len(sujet.versions), 1, sujet.source_key)

    def test_every_equivalent_occurrence_points_to_one_canonical_slug(self):
        for tache in (1, 2):
            with self.subTest(tache=tache):
                categories = content.load_ee_writing_categories(tache)
                sujets = {
                    sujet.source_key: sujet
                    for category in categories
                    for sujet in category.sujets
                }
                canonical_by_key = content.ee_canonical_by_content_key(tache)

                for key, sujet in sujets.items():
                    canonical_key = canonical_by_key.get(key, key)
                    self.assertEqual(
                        sujet.canonical_slug,
                        content.ee_writing_sujet_slug(canonical_key),
                    )
                    self.assertEqual(
                        bool(sujet.versions),
                        key == canonical_key,
                    )


class EeTacheThreeUnifiedResponseTests(SimpleTestCase):
    def test_themed_responses_collapse_only_audited_equivalent_groups(self):
        responses = content.parse_ee_tache_three_responses()
        prompt_to_response = {
            prompt.content_key: response.content_key
            for response in responses
            for prompt in response.prompts
        }

        self.assertEqual(len(responses), 78)
        self.assertEqual(len(prompt_to_response), 138)
        self.assertEqual(
            set(prompt_to_response),
            set(content.load_ee_subject_keys(3)),
        )
        for response in responses:
            self.assertEqual(
                [
                    prompt.content_key
                    for prompt in response.prompts
                    if prompt.is_canonical
                ],
                [response.content_key],
            )
        for group in content.load_ee_equivalent_groups(3):
            for member in group.members:
                self.assertEqual(
                    prompt_to_response[member],
                    group.canonical,
                )

    def test_author_overrides_and_all_tache_three_models_respect_part_limits(self):
        author = content.load_ee_tache_three_author_responses()
        responses = content.parse_ee_tache_three_responses()

        self.assertEqual(len(author), 10)
        for response in responses:
            with self.subTest(response=response.content_key):
                self.assertLessEqual(
                    40,
                    content._ee_word_count(response.position),
                )
                self.assertLessEqual(
                    content._ee_word_count(response.position),
                    60,
                )
                self.assertLessEqual(
                    80,
                    content._ee_word_count(response.position_claire),
                )
                self.assertLessEqual(
                    content._ee_word_count(response.position_claire),
                    120,
                )

    def test_source_defects_are_exposed_without_inventing_a_second_view(self):
        responses = {
            response.content_key: response
            for response in content.parse_ee_tache_three_responses()
        }
        prompts = {
            prompt.content_key: prompt
            for response in responses.values()
            for prompt in response.prompts
        }

        self.assertIn(
            "Les deux documents publiés sont identiques",
            responses["ee-tache3:mai:combinaison-3-bis"].position,
        )
        self.assertIn(
            "Un seul document traite réellement",
            responses["ee-tache3:decembre:combinaison-10"].position,
        )
        self.assertEqual(
            prompts["ee-tache3:avril:combinaison-11"].text,
            "Les effets des jeux vidéo (sur le cerveau et le comportement "
            "des enfants)",
        )
        invalid = next(
            combinaison
            for month in content.load_ee_tache_three_months()
            for combinaison in month.combinaisons
            if combinaison.content_key
            == "ee-tache3:decembre:combinaison-10"
        )
        self.assertTrue(invalid.document1_invalid)
        self.assertEqual(invalid.document1, "")








class EeWritingImportPreservationTests(TestCase):
    def setUp(self):
        self.part = factories.make_part("ee")
        self.task = factories.make_task(self.part, "tache-1")
        self.command = Command()
        self.task_by_slug = {"ee/tache-1": self.task}
        self.categories = content.load_ee_writing_categories(1)
        self.user = factories.make_user("ee-writing-import")

    def test_prompt_cleanup_updates_existing_subject_without_changing_saved_work(self):
        source = next(
            sujet for category in self.categories for sujet in category.sujets
            if sujet.slug == "decembre-combinaison-11"
        )
        self.command._import_writing_sujets(self.categories, self.task_by_slug)
        sujet = WritingSujet.objects.get(task=self.task, slug=source.slug)
        sujet.prompt = "Analysez le sujet d'examen suivant : " + source.prompt
        sujet.save(update_fields=["prompt"])
        canonical = WritingSujet.objects.get(
            task=self.task, slug=content.ee_writing_canonical_slug_by_slug(1)[source.slug],
        )
        PersonalWritingResponse.objects.create(user=self.user, sujet=canonical, body="Mon texte.")
        WritingSujetCompletion.objects.create(user=self.user, sujet=canonical)
        for kind in (AnnotationKind.HIGHLIGHT, AnnotationKind.NOTE):
            Annotation.objects.create(
                user=self.user, task=self.task, kind=kind,
                source_key=f"writing-sujet:{canonical.pk}:personal", quote="Mon texte",
                start_offset=0, end_offset=9, body="Ma note.",
            )
        before = {
            model: list(model.objects.order_by("pk").values())
            for model in (PersonalWritingResponse, WritingSujetCompletion, Annotation)
        }
        for _ in range(2):
            self.command._import_writing_sujets(self.categories, self.task_by_slug)
            sujet.refresh_from_db()
            self.assertEqual(sujet.prompt, source.prompt)
            self.assertEqual(WritingSujet.objects.get(task=self.task, slug=source.slug).pk, sujet.pk)
            for model, rows in before.items():
                self.assertEqual(list(model.objects.order_by("pk").values()), rows)

    def test_retiring_an_ee2_alternate_preserves_other_saved_work_without_publishing_it(self):
        task = factories.make_task(self.part, "tache-2")
        categories = content.load_ee_writing_categories(2)
        source = next(
            sujet for category in categories for sujet in category.sujets
            if sujet.source_key == "ee-tache2:janvier:combinaison-6"
        )
        models = [{"body": v.body, "origin": v.origin} for v in source.versions]
        old_models = [*models, {"body": "Ancienne variante de ce récit.", "origin": "original"}]
        sujet = WritingSujet.objects.create(
            task=task, slug=source.slug, prompt=source.prompt, versions=old_models,
        )
        old_key = model_version_keys(sujet.model_versions)[1]
        private = WritingResponseOverride.objects.create(
            user=self.user, sujet=sujet, version_key=old_key, body="Mon texte privé.",
        )
        other = factories.make_user("hidden-ee2-model")
        hidden = WritingResponseOverride.objects.create(
            user=other, sujet=sujet, version_key=old_key, is_deleted=True,
        )
        highlight = Annotation.objects.create(
            user=other, task=task, kind=AnnotationKind.HIGHLIGHT,
            source_key=f"writing-sujet:{sujet.pk}:model-2", quote="Ancienne variante",
            start_offset=0, end_offset=len("Ancienne variante"),
        )
        expected_mark = Annotation.objects.values().get(pk=highlight.pk)
        expected_mark["source_key"] = f"writing-sujet:{sujet.pk}:archived-model-{old_key}"
        updated_at = private.updated_at
        for _ in range(2):
            self.command._import_writing_sujets(
                categories, {"ee/tache-2": task}, task_key="ee/tache-2",
            )
            sujet.refresh_from_db()
            private.refresh_from_db()
            hidden.refresh_from_db()
            self.assertEqual(sujet.model_versions, models)
            self.assertEqual(private.version_key, old_key)
            self.assertEqual(private.body, "Mon texte privé.")
            self.assertEqual(private.updated_at, updated_at)
            self.assertEqual(hidden.version_key, old_key)
            self.assertTrue(hidden.is_deleted)
            self.assertEqual(
                [card["content"] for card in writing_model_versions(sujet, {old_key: private})],
                models,
            )
            self.assertEqual(len(writing_model_versions(sujet, {old_key: hidden})), 1)
            self.assertEqual(Annotation.objects.values().get(pk=highlight.pk), expected_mark)

    def test_study_site_cleanup_keeps_private_model_edits(self):
        task = factories.make_task(self.part, "tache-2")
        categories = content.load_ee_writing_categories(2)
        old_keys = {
            "janvier-combinaison-2": "6c9a89797e97927c069e90125e50979bc3b1bfce85ca753d0a2dc6444e68c761-1",
            "mars-combinaison-4": "0e68589958392833218b86182e8cd4e5e3d9929f454067546cb211bb10ea6bd8-1",
        }
        sources = {
            source.slug: source for category in categories for source in category.sujets
        }
        private_edits = []
        for slug, old_key in old_keys.items():
            source = sources[slug]
            sujet = WritingSujet.objects.create(
                task=task, slug=slug, prompt=source.prompt,
                versions=[{"body": v.body, "origin": v.origin} for v in source.versions],
            )
            private_edits.append(WritingResponseOverride.objects.create(
                user=self.user, sujet=sujet, version_key=old_key,
                body=f"Mon texte privé pour {slug}.",
            ))
        for _ in range(2):
            self.command._import_writing_sujets(
                categories, {"ee/tache-2": task}, task_key="ee/tache-2",
            )
            for private in private_edits:
                private.refresh_from_db()
                private.sujet.refresh_from_db()
                key = model_version_keys(private.sujet.model_versions)[0]
                self.assertEqual(private.version_key, key)
                self.assertEqual(private.body, f"Mon texte privé pour {private.sujet.slug}.")
                self.assertEqual(
                    writing_model_versions(private.sujet, {key: private})[0]["content"]["body"],
                    private.body,
                )

    def test_training_email_split_moves_specific_work_without_copying_completion(self):
        task = factories.make_task(self.part, "tache-2")
        categories = content.load_ee_writing_categories(2)
        sources = {
            sujet.source_key: sujet for category in categories for sujet in category.sujets
        }
        article_source = sources["ee-tache2:avril:combinaison-14"]
        email_source = sources["ee-tache2:juin:combinaison-2"]
        # This is the email stored as the third model before the subject split.
        old_email = (
            "Objet : Retour sur notre journée de formation\n\n"
            "Bonjour à toutes et à tous,\n\n"
            "Je souhaite partager quelques impressions sur la formation à la cybersécurité suivie "
            "hier au siège. Le matin, nous avons appris à reconnaître les courriels frauduleux et "
            "à créer des mots de passe solides. Le formateur nous a ensuite placés face à de faux "
            "messages : par équipes, nous devions repérer les liens suspects et justifier nos "
            "réponses. Après le déjeuner, une simulation de fuite de données nous a montré "
            "précisément qui prévenir et quelles mesures prendre.\n\n"
            "J’ai apprécié le ton accessible du formateur ainsi que les exemples tirés de "
            "situations professionnelles récentes. Surtout, je comprends maintenant que la "
            "sécurité dépend de petits réflexes quotidiens, pas seulement du service informatique. "
            "Je vous enverrai mes notes et la liste de vérification distribuée pendant la séance.\n\n"
            "Bien cordialement,"
        )
        old_models = [
            {"body": version.body, "origin": version.origin}
            for version in article_source.versions
        ] + [
            {"body": "Ancienne variante de l’article.", "origin": "original"},
            {"body": old_email, "origin": "original"},
        ]
        article = WritingSujet.objects.create(
            task=task, slug=article_source.slug, prompt=article_source.prompt, versions=old_models,
        )
        email = WritingSujet.objects.create(
            task=task, slug=email_source.slug, prompt=email_source.prompt, versions=[],
        )
        old_key = model_version_keys(article.model_versions)[2]
        private = WritingResponseOverride.objects.create(
            user=self.user, sujet=article, version_key=old_key, body="Mon courriel personnel.",
        )
        other = factories.make_user("deleted-old-email")
        deleted = WritingResponseOverride.objects.create(
            user=other, sujet=article, version_key=old_key, is_deleted=True,
        )
        personal = PersonalWritingResponse.objects.create(
            user=self.user, sujet=article, body="Ma réponse partagée, conservée.",
        )
        completed = WritingSujetCompletion.objects.create(user=self.user, sujet=article)
        original_personal = PersonalWritingResponse.objects.values().get(pk=personal.pk)
        old_path = reverse("study:writing_sujet_detail", args=["ee", "tache-2", article.pk])
        new_path = reverse("study:writing_sujet_detail", args=["ee", "tache-2", email.pk])
        quote = "reconnaître les courriels frauduleux"
        start = rendered_writing_body(old_email).text.index(quote.encode("utf-16-le")) // 2
        for source_key, source_path, body in (
            (f"writing-sujet:{article.pk}:model-3", old_path, "Premier commentaire"),
            (f"writing-sujet:{email.pk}:model-1", new_path, "Second commentaire"),
        ):
            Annotation.objects.create(
                user=other, task=task, kind=AnnotationKind.HIGHLIGHT,
                source_key=source_key, source_path=source_path, quote=quote, body=body,
                start_offset=start, end_offset=start + len(quote), study_later=True,
            )
        for _ in range(2):
            self.command._import_writing_sujets(
                categories, {"ee/tache-2": task}, task_key="ee/tache-2",
            )
            private.refresh_from_db()
            deleted.refresh_from_db()
            article.refresh_from_db()
            email.refresh_from_db()
            self.assertEqual((len(article.model_versions), len(email.model_versions)), (1, 1))
            self.assertEqual(private.sujet_id, email.pk)
            self.assertEqual(private.version_key, model_version_keys(email.model_versions)[0])
            self.assertEqual(private.body, "Mon courriel personnel.")
            self.assertEqual(deleted.sujet_id, article.pk)
            self.assertEqual(len(writing_model_versions(email, {})), 1)
            self.assertTrue(WritingSujetCompletion.objects.filter(pk=completed.pk, sujet=article).exists())
            self.assertFalse(WritingSujetCompletion.objects.filter(sujet=email).exists())
            self.assertEqual(
                PersonalWritingResponse.objects.values().get(pk=personal.pk), original_personal
            )
            mark = Annotation.objects.get(
                source_key=f"writing-sujet:{email.pk}:model-1", source_path=new_path,
            )
            self.assertIn("Premier commentaire", mark.body)
            self.assertIn("Second commentaire", mark.body)
            self.assertFalse(Annotation.objects.filter(source_key__startswith="writing-import:").exists())
        self.client.force_login(other)
        marks = self.client.get(
            reverse("study:annotations_for_source"), {"source_path": new_path}
        ).json()["highlights"]
        self.assertEqual([item["id"] for item in marks], [mark.pk])
        self.assertEqual(
            rendered_writing_body(email_source.versions[0].body).slice(
                marks[0]["start_offset"], marks[0]["end_offset"],
            ),
            quote,
        )

    def test_promoting_primary_and_trimming_alternatives_preserves_private_work(self):
        source = next(
            sujet for category in self.categories for sujet in category.sujets
            if sujet.source_key == "ee-tache1:janvier:combinaison-2"
        )
        main = source.versions[0].body
        previous_main = (
            "Salut Cédric, voici mon ancienne réponse modèle de référence."
        )
        alternative = "Une ancienne alternative."
        sujet = factories.make_writing_sujet(
            self.task, slug=source.slug, prompt=source.prompt,
            versions=(previous_main, alternative),
        )
        previous_keys = model_version_keys(sujet.model_versions)
        private = WritingResponseOverride.objects.create(
            user=self.user,
            sujet=sujet,
            version_key=previous_keys[0],
            body="Mon adaptation privée du modèle principal.",
        )
        other = factories.make_user("hidden-ee1-primary")
        hidden = WritingResponseOverride.objects.create(
            user=other,
            sujet=sujet,
            version_key=previous_keys[0],
            is_deleted=True,
        )
        private_updated_at = private.updated_at
        personal = PersonalWritingResponse.objects.create(
            user=self.user, sujet=sujet, body="Ma version choisie, à conserver.",
        )
        completion = WritingSujetCompletion.objects.create(user=self.user, sujet=sujet)
        for number, body in enumerate((previous_main, alternative), 1):
            Annotation.objects.create(
                user=self.user, task=self.task, kind=AnnotationKind.HIGHLIGHT,
                quote=body[:7], start_offset=0, end_offset=7,
                source_key=f"writing-sujet:{sujet.pk}:model-{number}",
                source_path=reverse(
                    "study:writing_sujet_detail", args=["ee", "tache-1", sujet.pk],
                ),
            )
        saved_personal = PersonalWritingResponse.objects.values().get(pk=personal.pk)
        saved_completion = WritingSujetCompletion.objects.values().get(pk=completion.pk)
        saved_annotations = list(Annotation.objects.order_by("pk").values())
        for annotation, version_key in zip(
            saved_annotations,
            previous_keys,
        ):
            annotation["source_key"] = (
                f"writing-sujet:{sujet.pk}:archived-model-{version_key}"
            )
        for _ in range(2):
            self.command._import_writing_sujets(self.categories, self.task_by_slug)
            sujet.refresh_from_db()
            private.refresh_from_db()
            hidden.refresh_from_db()
            new_key = model_version_keys(sujet.model_versions)[0]
            self.assertEqual(sujet.prompt, source.prompt)
            self.assertEqual(
                sujet.model_versions,
                [{"body": main, "origin": source.versions[0].origin}],
            )
            self.assertEqual(private.version_key, new_key)
            self.assertEqual(
                private.body,
                "Mon adaptation privée du modèle principal.",
            )
            self.assertEqual(private.updated_at, private_updated_at)
            self.assertEqual(hidden.version_key, new_key)
            self.assertTrue(hidden.is_deleted)
            self.assertEqual(
                writing_model_versions(
                    sujet,
                    {new_key: private},
                )[0]["content"]["body"],
                private.body,
            )
            self.assertEqual(
                writing_model_versions(
                    sujet,
                    {new_key: hidden},
                ),
                [],
            )
            self.assertEqual(
                PersonalWritingResponse.objects.values().get(pk=personal.pk),
                saved_personal,
            )
            self.assertEqual(
                WritingSujetCompletion.objects.values().get(pk=completion.pk),
                saved_completion,
            )
            self.assertEqual(list(Annotation.objects.order_by("pk").values()), saved_annotations)

    def test_linking_subjects_preserves_supplied_versions_and_learner_work(self):
        sources = {
            sujet.source_key: sujet
            for category in self.categories
            for sujet in category.sujets
        }
        source = sources["ee-tache1:janvier:combinaison-6"]
        alias_source = sources["ee-tache1:janvier:combinaison-10"]
        source = replace(source, versions=(
            source.versions[0],
            content.WritingVersionData(body="Une autre proposition de restaurant.", origin="author"),
            content.WritingVersionData(body="Un déjeuner à Gas Works Park.", origin="author"),
        ))
        categories = tuple(
            replace(category, sujets=tuple(
                source if sujet.slug == source.slug else sujet
                for sujet in category.sujets
            ))
            for category in self.categories
        )
        self.assertFalse(alias_source.versions)
        self.assertEqual(alias_source.canonical_slug, source.slug)
        canonical = factories.make_writing_sujet(
            self.task,
            slug=source.slug,
            prompt=source.prompt,
            versions=tuple(version.body for version in source.versions[:2]),
        )
        alias = factories.make_writing_sujet(
            self.task,
            slug=alias_source.slug,
            prompt=alias_source.prompt,
            versions=(source.versions[2].body,),
        )
        personal = PersonalWritingResponse.objects.create(
            user=self.user,
            sujet=alias,
            body="Ma réponse à Barbara.",
        )
        completion = WritingSujetCompletion.objects.create(
            user=self.user, sujet=alias
        )
        highlights = []
        primary_quote = source.versions[0].body.split()[0]
        for sujet, quote, body in (
            (canonical, primary_quote, source.versions[0].body),
            (alias, "Gas Works Park", source.versions[2].body),
        ):
            start = body.index(quote)
            highlights.append(
                Annotation.objects.create(
                    user=self.user,
                    task=self.task,
                    kind=AnnotationKind.HIGHLIGHT,
                    quote=quote,
                    source_path=reverse(
                        "study:writing_sujet_detail",
                        args=["ee", "tache-1", sujet.pk],
                    ),
                    source_key=f"writing-sujet:{sujet.pk}:model-1",
                    start_offset=start,
                    end_offset=start + len(quote),
                    study_later=True,
                )
            )

        for _ in range(2):
            self.command._import_writing_sujets(
                categories, self.task_by_slug
            )
            canonical.refresh_from_db()
            alias.refresh_from_db()
            personal.refresh_from_db()
            completion.refresh_from_db()
            self.assertTrue(canonical.is_active)
            self.assertTrue(alias.is_active)
            self.assertEqual(canonical.prompt, source.prompt)
            self.assertEqual(alias.prompt, alias_source.prompt)
            self.assertEqual(
                [version["body"] for version in canonical.model_versions],
                [version.body for version in source.versions],
            )
            self.assertFalse(alias.model_versions)
            self.assertEqual(personal.sujet_id, canonical.pk)
            self.assertEqual(personal.body, "Ma réponse à Barbara.")
            self.assertEqual(completion.sujet_id, canonical.pk)
            for highlight, version_number in zip(highlights, (1, 3)):
                highlight.refresh_from_db()
                self.assertEqual(
                    highlight.source_key,
                    f"writing-sujet:{canonical.pk}:model-{version_number}",
                )
                body = canonical.model_versions[version_number - 1]["body"]
                self.assertEqual(
                    body[highlight.start_offset:highlight.end_offset],
                    highlight.quote,
                )
                self.assertTrue(highlight.study_later)

    def test_new_author_version_keeps_existing_canonical_highlights_on_their_text(self):
        source = next(
            sujet
            for category in self.categories
            for sujet in category.sujets
            if sujet.source_key == "ee-tache1:aout:combinaison-14"
        )
        self.assertEqual(source.versions[0].origin, "author")
        original_body = (
            "Chambre lumineuse près du centre, avec un balcon calme."
        )
        source = replace(
            source,
            versions=(
                source.versions[0],
                content.WritingVersionData(
                    body=original_body,
                    origin="original",
                ),
            ),
        )
        categories = tuple(
            replace(category, sujets=tuple(
                source if sujet.slug == source.slug else sujet
                for sujet in category.sujets
            ))
            for category in self.categories
        )
        canonical = factories.make_writing_sujet(
            self.task,
            slug=source.slug,
            prompt=source.prompt,
            versions=(original_body,),
        )
        start = original_body.index("Chambre")
        highlight = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Chambre",
            source_key=f"writing-sujet:{canonical.pk}:model-1",
            start_offset=start,
            end_offset=start + len("Chambre"),
        )

        self.command._import_writing_sujets(categories, self.task_by_slug)
        highlight.refresh_from_db()
        canonical.refresh_from_db()
        self.assertEqual(
            highlight.source_key, f"writing-sujet:{canonical.pk}:model-2"
        )
        self.assertEqual(canonical.model_versions[1]["body"], original_body)
        self.assertFalse(
            Annotation.objects.filter(source_key__startswith="writing-import:").exists()
        )

    def test_matching_legacy_sujet_keeps_its_identity_and_private_draft(self):
        source = next(
            sujet
            for category in self.categories
            for sujet in category.sujets
            if sujet.versions
        )
        legacy = factories.make_writing_sujet(
            self.task,
            slug="legacy-sujet",
            prompt=source.prompt,
        )
        personal = PersonalWritingResponse.objects.create(
            user=self.user,
            sujet=legacy,
            body="Brouillon privé à préserver.",
        )

        self.command._import_writing_sujets(
            self.categories,
            self.task_by_slug,
        )

        migrated = WritingSujet.objects.get(
            task=self.task,
            slug=source.slug,
        )
        personal.refresh_from_db()
        self.assertEqual(migrated.pk, legacy.pk)
        self.assertEqual(personal.sujet_id, migrated.pk)

    def test_alias_private_state_moves_to_the_canonical_sujet(self):
        group = content.load_ee_equivalent_groups(1)[0]
        canonical_slug = content.ee_writing_sujet_slug(group.canonical)
        alias_slug = content.ee_writing_sujet_slug(
            next(member for member in group.members if member != group.canonical)
        )
        alias = factories.make_writing_sujet(
            self.task,
            slug=alias_slug,
            prompt="Alias historique.",
        )
        personal = PersonalWritingResponse.objects.create(
            user=self.user,
            sujet=alias,
            body="Version écrite sur l’alias.",
        )
        completion = WritingSujetCompletion.objects.create(
            user=self.user,
            sujet=alias,
        )
        annotation = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Version écrite",
            source_path="/expression/ecrite/tache-1/sujets/",
            source_key=f"writing-sujet:{alias.pk}:personal",
            start_offset=0,
            end_offset=14,
        )

        self.command._import_writing_sujets(
            self.categories,
            self.task_by_slug,
        )

        canonical = WritingSujet.objects.get(
            task=self.task,
            slug=canonical_slug,
        )
        personal.refresh_from_db()
        completion.refresh_from_db()
        annotation.refresh_from_db()
        self.assertEqual(personal.sujet_id, canonical.pk)
        self.assertEqual(completion.sujet_id, canonical.pk)
        self.assertEqual(
            annotation.source_key,
            f"writing-sujet:{canonical.pk}:personal",
        )

    def test_response_alias_annotations_move_to_the_canonical_key(self):
        theme = factories.make_theme("ee-alias-theme", task=self.task)
        source = factories.make_response(theme=theme)
        target = factories.make_response(theme=theme)
        source.content_key = "ee-tache3:mars:combinaison-8"
        source.save(update_fields=["content_key"])
        target.content_key = "ee-tache3:janvier:combinaison-19"
        target.save(update_fields=["content_key"])
        annotation = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="À mon avis",
            source_path="/expression/ecrite/tache-3/sujets/1/",
            source_key=f"response:{source.content_key}",
            start_offset=0,
            end_offset=10,
        )
        self.command._response_sources = {
            target.content_key: {source.pk, target.pk},
        }
        PersonalResponse.objects.create(
            user=self.user,
            response=target,
            arguments=[{"idea": "Ancienne version"}],
        )
        PersonalResponse.objects.create(
            user=self.user,
            response=source,
            arguments=[{"idea": "Version alias la plus récente"}],
        )

        self.command._reconcile_personal_responses(
            {target.content_key: target}
        )
        self.command._reconcile_response_annotations(
            {target.content_key: target}
        )

        annotation.refresh_from_db()
        personal = PersonalResponse.objects.get(user=self.user)
        self.assertEqual(personal.response_id, target.pk)
        self.assertEqual(
            personal.arguments,
            [{"idea": "Version alias la plus récente"}],
        )
        self.assertEqual(
            annotation.source_key,
            f"response:{target.content_key}",
        )



class EeWritingPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        command = Command()
        task_by_slug = command._import_sections(content.load_sections())
        command._import_themes(
            [
                *content.ee_writing_themes(1),
                *content.ee_writing_themes(2),
            ],
            task_by_slug,
        )
        for tache in (1, 2):
            command._import_writing_sujets(
                content.load_ee_writing_categories(tache),
                task_by_slug,
                task_key=f"ee/tache-{tache}",
            )
        cls.tasks = {
            tache: task_by_slug[f"ee/tache-{tache}"]
            for tache in (1, 2)
        }
        cls.user = factories.make_user("ee-writing-pages")
        provision_user_study_data(cls.user)

    def setUp(self):
        self.client.force_login(self.user)

    def test_known_prompt_prefixes_are_removed_from_sources_database_display_and_copy(self):
        affected = {
            1: {"decembre-combinaison-11"},
            2: {
                "janvier-combinaison-9", "mars-combinaison-4", "mai-combinaison-3-bis",
                "octobre-combinaison-3", "decembre-combinaison-2",
            },
        }
        for tache, task in self.tasks.items():
            sources = {
                content.ee_writing_sujet_slug(source.content_key): source.prompt
                for month in content.load_ee_writing_months(tache)
                for source in month.sujets
            }
            self.assertTrue(affected[tache] <= sources.keys())
            for prompt in sources.values():
                self.assertEqual(display_writing_prompt(prompt), prompt)
            directory = self.client.get(
                reverse("study:task_browse", args=["ee", task.slug]), {"deduplicate": "0"},
            )
            displayed = {
                row["sujet"].pk: row["prompt"]
                for category in directory.context["categories"]
                for row in category["sujets"]
            }
            for sujet in WritingSujet.objects.filter(task=task):
                if sujet.slug not in affected[tache]:
                    continue
                expected = sources[sujet.slug]
                self.assertEqual(sujet.prompt, expected)
                with self.subTest(tache=tache, sujet=sujet.slug):
                    page = self.client.get(
                        reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk]),
                        {"deduplicate": "0"},
                    )
                    self.assertEqual(page.context["prompt"], expected)
                    copied = re.search(
                        r'<script id="ee-writing-subject-content" type="application/json">(.*?)</script>',
                        page.content.decode(), re.DOTALL,
                    )
                    self.assertIsNotNone(copied)
                    self.assertEqual(json.loads(copied[1]), expected)
                    self.assertEqual(displayed[sujet.pk], expected)
                    self.assertContains(page, 'aria-label="Copier le sujet"')
                    self.assertEqual(WritingSujet.objects.get(pk=sujet.pk).prompt, sujet.prompt)

    def test_both_tasks_have_overviews_and_group_published_subjects_by_theme(self):
        for tache, themes, publications, distinct in ((1, 11, 138, 63), (2, 13, 138, 70)):
            task = self.tasks[tache]
            with self.subTest(tache=tache):
                self.assertTrue(task.available)
                response = self.client.get(
                    reverse(
                        "study:task_detail",
                        args=[task.part.slug, task.slug],
                    )
                )

                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(
                    response,
                    "study/expression/ee/ee_writing_overview.html",
                )
                self.assertEqual(response.context["category_count"], themes)
                self.assertEqual(response.context["sujet_count"], publications)
                self.assertEqual(response.context["distinct_count"], distinct)
                self.assertEqual(
                    response.context["formulation_count"],
                    len(get_ee_formulations(tache).entries),
                )
                self.assertContains(response, "data-task-choice", count=2)
                self.assertNotContains(response, 'data-task-choice="vocabulary"')
                if tache == 1:
                    self.assertNotIn(
                        "theme_vocabulary",
                        response.context,
                    )
                    self.assertContains(response, "AI Practice Prompt")
                else:
                    self.assertNotContains(response, "AI Practice Prompt")
                    self.assertNotContains(response, "memory-overview-hero__metrics")

                subjects = self.client.get(
                    reverse(
                        "study:task_browse",
                        args=[task.part.slug, task.slug],
                    ),
                    {"deduplicate": "0"},
                )
                self.assertTemplateUsed(
                    subjects,
                    "study/expression/task_subjects.html",
                )
                self.assertEqual(subjects.context["response_count"], distinct)
                if tache == 2:
                    self.assertEqual(
                        [(group["slug"], group["count"]) for group in subjects.context["categories"]],
                        [
                            (category.slug, len(category.sujets))
                            for category in content.load_ee_writing_categories(2)
                        ],
                    )
                self.assertContains(subjects, "data-t1-table-theme", count=themes)
                self.assertContains(subjects, "data-t1-table-subject", count=publications)
                self.assertContains(subjects, "data-nested-sort-table", count=themes)
                self.assertContains(
                    subjects,
                    'data-nested-table-sort="progress"',
                    count=themes,
                )
                self.assertContains(subjects, "data-nested-sort-row", count=publications)
                self.assertContains(subjects, "data-subject-collection-row", count=publications)
                self.assertContains(subjects, "data-writing-sujet-progress-row=", count=publications)
                self.assertContains(subjects, "data-writing-sujet-completion-form", count=publications)
                self.assertContains(subjects, "data-writing-sujet-reset-form", count=publications)
                self.assertContains(subjects, "data-subject-retry-key=", count=publications)
                self.assertContains(subjects, 'class="t1-table__versions-col">Versions', count=themes if tache == 1 else 0)
                self.assertContains(subjects, 'class="t1-table__versions t1-table__questions"', count=publications if tache == 1 else 0)
                self.assertNotContains(subjects, 'data-prompt-copy-source="ee-writing-prompts"')
                self.assertNotContains(subjects, "data-collection-view-panel")
                self.assertContains(subjects, "data-subject-directory-search")
                self.assertContains(subjects, 'class="subject-table-row-link"', count=publications)
                self.assertNotRegex(subjects.content.decode(), r'<a class="subject-table-row-link"[^>]*\btarget=')
                self.assertNotContains(subjects, "publications liées")
                self.assertNotContains(subjects, "Personnalisé")
                self.assertNotContains(subjects, "Combinaison")
                self.assertNotContains(subjects, 'data-dialog-open="writing-methodology-dialog"')
                self.assertNotContains(subjects, "data-writing-methodology=")
                self.assertNotContains(subjects, "formation-tcfcanada")
                self.assertContains(subjects, "data-collection-toolbar", count=1)
                self.assertContains(
                    subjects, f'data-collection-progress-value>0/{publications}</span>', count=1
                )
                self.assertNotContains(subjects, "progress-summary")

    def test_ee2_replacement_themes_are_flat_in_sujets_and_simulation(self):
        browse_url = reverse("study:task_browse", args=["ee", "tache-2"])
        picker_url = reverse("study:ee2_subject_picker")
        themes = (
            ("sorties-evenements", "Sorties & événements culturels", 14, 10),
            ("artistes-personnalites", "Artistes & personnalités", 10, 3),
            ("activites-participation", "Activités & participation", 4, 3),
        )
        directory = self.client.get(browse_url, {"deduplicate": "0"})
        categories = {group["slug"]: group["count"] for group in directory.context["categories"]}
        self.assertNotContains(directory, "Loisirs &amp; culture")
        self.assertNotContains(directory, "data-subject-family-group")
        picker = self.client.get(picker_url)
        choices = dict(picker.context["directory_selection"]["themes"])
        self.assertEqual(set(choices), set(categories))
        self.assertNotIn("loisirs-culture", choices)
        for slug, label, publications, distinct in themes:
            with self.subTest(theme=slug):
                self.assertContains(directory, f'id="theme-{slug}"')
                self.assertEqual(categories[slug], publications)
                self.assertEqual(choices[slug], label)
                for deduplicate, count in (("1", distinct), ("0", publications)):
                    filters = {"theme": slug, "deduplicate": deduplicate}
                    page = self.client.get(browse_url, filters)
                    rows = page.context["directory_selection"]["rows"]
                    self.assertContains(page, "data-t1-table-subject", count=count)
                    self.assertContains(page, "data-writing-sujet-reset-form", count=count)
                    self.assertNotContains(page, "t1-table__questions")
                    self.assertNotContains(page, 'scope="rowgroup"')
                    filtered_picker = self.client.get(picker_url, filters, HTTP_X_REQUESTED_WITH="fetch")
                    self.assertNotContains(filtered_picker, 'scope="rowgroup"')
                    self.assertCountEqual(
                        [row["subject_id"] for row in filtered_picker.context["page"]],
                        [row["sujet"].pk for row in rows],
                    )

    def test_ee2_theme_reimport_preserves_alias_progress_and_saved_simulation(self):
        task = self.tasks[2]
        canonical = task.writing_sujets.get(slug="avril-combinaison-4")
        alias = task.writing_sujets.get(slug="aout-combinaison-13")
        original_models = canonical.model_versions
        task.writing_sujets.filter(category__in=(
            "sorties-evenements", "artistes-personnalites", "activites-participation",
        )).update(category="loisirs-culture", category_label="Loisirs & culture")
        completion = WritingSujetCompletion.objects.create(user=self.user, sujet=canonical)
        before_reset = completion.completed_at - timedelta(days=2)
        WrittenSubjectReset.objects.create(
            user=self.user, sujet=alias, reset_at=completion.completed_at - timedelta(days=1),
        )
        earlier_adopted = WritingSujetAdoptedActivity.objects.create(
            user=self.user, sujet=alias, started_at=before_reset, latest_at=before_reset,
        )
        adopted = WritingSujetAdoptedActivity.objects.create(
            user=self.user, sujet=alias,
            started_at=before_reset, latest_at=completion.completed_at,
        )
        retry = SubjectRetry.objects.create(user=self.user, sujet=canonical)
        edit = WritingResponseOverride.objects.create(
            user=self.user, sujet=canonical, version_key=model_version_keys(original_models)[0],
            body="Ma version de cet article.",
        )
        start = self.client.post(reverse("study:ee2_simulation_start"), {"sujet_id": alias.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.user, sujet=alias)
        snapshot = attempt.snapshot.copy()
        self.assertEqual(snapshot["category"], "loisirs-culture")
        attempt_url = reverse("study:ee2_simulation_attempt", args=[attempt.pk])
        self.assertRedirects(start, attempt_url, fetch_redirect_response=False)
        draft = "Mon brouillon est toujours là."
        attempt.body = draft
        attempt.save(update_fields=["body"])

        Command()._import_writing_sujets(
            content.load_ee_writing_categories(2), {"ee/tache-2": task}, task_key="ee/tache-2",
        )
        canonical.refresh_from_db()
        self.assertEqual(canonical.model_versions, original_models)
        alias_url = reverse("study:writing_sujet_detail", args=["ee", task.slug, alias.pk])
        detail = self.client.get(alias_url)
        self.assertEqual(detail.context["progress_sujet"].pk, canonical.pk)
        self.assertEqual(detail.context["category_label"], "Artistes & personnalités")
        self.assertTrue(detail.context["explicitly_completed"])
        self.assertIn(edit.body, detail.context["response_copy_texts"].values())
        self.assertTrue(WritingSujetCompletion.objects.filter(pk=completion.pk, sujet=canonical).exists())
        adopted.refresh_from_db()
        earlier_adopted.refresh_from_db()
        self.assertEqual((adopted.sujet_id, adopted.started_at), (canonical.pk, completion.completed_at))
        self.assertEqual((earlier_adopted.sujet_id, earlier_adopted.started_at), (alias.pk, before_reset))
        self.assertTrue(SubjectRetry.objects.filter(pk=retry.pk, sujet=canonical).exists())

        for stage in (WritingSimulationAttemptStatus.ACTIVE, WritingSimulationAttemptStatus.SUBMITTED):
            attempt.status = stage
            attempt.save(update_fields=["status"])
            for deduplicate, total in (("1", 3), ("0", 10)):
                with self.subTest(stage=stage, deduplicate=deduplicate):
                    page = self.client.get(attempt_url, {"deduplicate": deduplicate})
                    picker_query = {"theme": "artistes-personnalites"}
                    setup_query = {"sujet_id": alias.pk}
                    if deduplicate == "0":
                        picker_query["deduplicate"] = setup_query["deduplicate"] = "0"
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(page.context["session_debrief_prompt"], snapshot["prompt"])
                    self.assertEqual(page.context["session_subject_label"], "Artistes & personnalités")
                    self.assertEqual(page.context["session_back_url"], reverse("study:ee2_subject_picker", query=picker_query))
                    nav = page.context["session_subject_nav"]
                    self.assertEqual(nav["total"], total)
                    selected, = (choice for choice in nav["choices"] if choice["selected"])
                    self.assertEqual(selected["url"], reverse("study:ee2_simulation", query=setup_query))
        attempt.refresh_from_db()
        self.assertEqual(attempt.snapshot, snapshot)
        self.assertEqual(attempt.sujet_id, alias.pk)
        self.assertEqual(attempt.body, draft)

    def test_ee2_reset_from_an_alias_keeps_saved_work_and_resets_canonical_progress(self):
        task = self.tasks[2]
        canonical = task.writing_sujets.get(slug="avril-combinaison-4")
        alias = task.writing_sujets.get(slug="aout-combinaison-13")
        other = factories.make_user("ee2-reset-other")
        WritingSujetCompletion.objects.create(user=other, sujet=canonical)
        WritingSujetCompletion.objects.create(user=self.user, sujet=canonical)
        personal = PersonalWritingResponse.objects.create(
            user=self.user, sujet=canonical, body="Ma réponse à conserver.",
        )
        edit = WritingResponseOverride.objects.create(
            user=self.user, sujet=canonical, version_key=model_version_keys(canonical.model_versions)[0],
            body="Mon autre version.",
        )
        highlight = Annotation.objects.create(
            user=self.user, task=task, kind=AnnotationKind.HIGHLIGHT,
            source_key=f"writing-sujet:{canonical.pk}:personal", quote="Ma réponse",
        )
        retry = SubjectRetry.objects.create(user=self.user, sujet=canonical)
        self.client.post(reverse("study:ee2_simulation_start"), {"sujet_id": alias.pk})
        draft = "Mon brouillon de simulation."
        WritingSimulationAttempt.objects.filter(user=self.user, sujet=alias).update(body=draft)

        url = reverse("study:writing_sujet_completion", args=["ee", task.slug, alias.pk])
        for invalid in ({"completed": "1", "action": "reset"}, {"completed": "0", "action": "unknown"}):
            self.assertEqual(self.client.post(url, invalid, HTTP_X_REQUESTED_WITH="fetch").status_code, 400)
        reset = self.client.post(url, {"completed": "0", "action": "reset"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(reset.json(), {
            "sujet_id": canonical.pk, "completed": False,
            "sujet": {"status": "new", "label": "À commencer"},
        })
        self.assertFalse(WritingSujetCompletion.objects.filter(user=self.user, sujet=canonical).exists())
        self.assertTrue(WritingSujetCompletion.objects.filter(user=other, sujet=canonical).exists())
        self.assertTrue(WritingResponseOverride.objects.filter(pk=edit.pk, body=edit.body).exists())
        self.assertTrue(Annotation.objects.filter(pk=highlight.pk, hidden_on_source=False).exists())
        self.assertTrue(SubjectRetry.objects.filter(pk=retry.pk).exists())
        self.assertEqual(WritingSimulationAttempt.objects.get(user=self.user, sujet=alias).body, draft)

        directory = reverse("study:task_browse", args=["ee", task.slug])
        page = self.client.get(directory, {"etat": "new", "deduplicate": "0", "tri": "az"})
        self.assertNotContains(page, "t1-table__questions")
        self.assertNotContains(page, "<th scope=\"col\">Versions</th>")
        rows = [row for row in page.context["directory_selection"]["rows"] if row["progress_sujet"] == canonical]
        self.assertTrue({canonical.pk, alias.pk} <= {row["sujet"].pk for row in rows})
        overview = self.client.get(reverse("study:task_detail", args=["ee", task.slug]))
        self.assertEqual(overview.context["subject_progress"].started, 0)
        detail_url = reverse("study:writing_sujet_detail", args=["ee", task.slug, alias.pk])
        detail = self.client.get(detail_url)
        self.assertEqual(detail.context["writing_progress"].status, "new")
        self.assertIsNone(detail.context["writing_started_at"])
        self.assertContains(detail, personal.body)

        personal.body = "Ma reprise du sujet."
        personal.save()
        detail = self.client.get(detail_url)
        self.assertEqual(detail.context["writing_progress"].status, "active")
        self.assertEqual(detail.context["writing_started_at"], personal.updated_at)
        overview = self.client.get(reverse("study:task_detail", args=["ee", task.slug]))
        self.assertEqual(overview.context["subject_progress"].started, len(rows))
        fallback_url = reverse("study:task_browse", args=["ee", task.slug], query={"theme": canonical.category})
        reset = self.client.post(url, {"completed": "0", "action": "reset", "next": fallback_url})
        self.assertRedirects(reset, fallback_url, fetch_redirect_response=False)

    def test_ee2_studies_theme_is_openable_searchable_and_available_in_simulation(self):
        sujet = self.tasks[2].writing_sujets.get(slug="janvier-combinaison-2")
        self.assertEqual(sujet.category, "etudes-langues")
        detail = self.client.get(reverse(
            "study:writing_sujet_detail", args=["ee", "tache-2", sujet.pk],
        ))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.context["source"].slug, sujet.slug)
        self.assertEqual(
            detail.context["primary_version"]["body"], sujet.model_versions[0]["body"],
        )
        for route, args in (("study:search", []), ("study:task_search", ["ee", "tache-2"])):
            with self.subTest(route=route):
                result = self.client.get(reverse(route, args=args), {"q": sujet.prompt, "scope": "subjects"})
                self.assertEqual(result.status_code, 200)
                self.assertIn(sujet, result.context["writing_sujet_results"])
        picker = self.client.get(reverse("study:ee2_subject_picker"), {"theme": sujet.category})
        self.assertContains(picker, sujet.prompt)
        self.assertEqual(picker.context["total"], 70)
        self.assertEqual(len(picker.context["directory_selection"]["themes"]), 13)

    def test_ee2_venue_proposal_appears_under_work_with_shared_progress(self):
        task = self.tasks[2]
        canonical = task.writing_sujets.get(slug="mars-combinaison-7")
        publications = {canonical.slug, "juillet-combinaison-12", "decembre-combinaison-12"}
        WritingSujetCompletion.objects.create(user=self.user, sujet=canonical)

        page = self.client.get(
            reverse("study:task_browse", args=["ee", task.slug]), {"deduplicate": "0"},
        )
        self.assertEqual(
            {
                (category["slug"], row["sujet"].slug, row["progress_sujet"].pk, row["progress"].status)
                for category in page.context["categories"]
                for row in category["sujets"]
                if row["sujet"].slug in publications
            },
            {("travail", slug, canonical.pk, "done") for slug in publications},
        )
        picker_url = reverse("study:ee2_subject_picker")
        self.assertContains(self.client.get(picker_url, {"theme": "travail"}), canonical.prompt)
        self.assertNotContains(
            self.client.get(picker_url, {"theme": "fetes-traditions"}), canonical.prompt,
        )

    def test_ee2_retry_shares_the_simulation_marker_across_publications(self):
        task = self.tasks[2]
        group = content.load_ee_equivalent_groups(2)[0]
        canonical, alias = [
            task.writing_sujets.get(slug=content.ee_writing_sujet_slug(key))
            for key in (group.canonical, next(key for key in group.members if key != group.canonical))
        ]
        browse = reverse("study:task_browse", args=["ee", task.slug])
        filters = {"theme": alias.category, "etat": "retry", "tri": "za", "deduplicate": "0"}
        endpoint = reverse("study:subject_retry", args=["ee", task.slug, "writing-sujet", alias.pk])
        expected = reverse("study:task_browse", args=["ee", task.slug], query=filters)
        self.assertRedirects(self.client.post(endpoint, {"retry": "1", "next": expected}), expected)
        self.assertEqual(SubjectRetry.objects.get(user=self.user).sujet_id, canonical.pk)
        rows = self.client.get(browse, filters).context["directory_selection"]["rows"]
        self.assertEqual(len(rows), len(group.members))
        self.assertEqual({row["progress_sujet"].pk for row in rows}, {canonical.pk})
        self.assertEqual({row["progress"].status for row in rows}, {"new"})
        self.assertEqual(
            self.client.get(browse, {**filters, "etat": "bookmarked"}).context["directory_selection"]["rows"], rows,
        )
        picker = self.client.get(reverse("study:ee2_subject_picker"), {"etat": "retry"})
        self.assertContains(picker, canonical.prompt)
        self.client.post(
            reverse("study:subject_retry", args=["ee", task.slug, "writing-sujet", canonical.pk]), {"retry": "0"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        self.assertEqual(self.client.get(browse, filters).context["directory_selection"]["rows"], [])

    def test_tache_two_formulations_keep_the_curated_scope(self):
        task = self.tasks[2]
        directory = self.client.get(reverse("study:ee_tache_two_formulations"))
        self.assertContains(directory, "Fonctions d’écriture")
        self.assertContains(directory, "Thèmes")
        self.assertContains(directory, "Vocabulaire utile", count=3)
        self.assertNotContains(directory, ">Vocabulaire</a>")
        functions, themes = directory.context["tables"]
        self.assertEqual(functions["items"][0]["category"].slug, "objet-titre")
        self.assertEqual(
            [theme["category"].slug for theme in themes["items"]],
            list(_EE2_FORMULATION_THEMES),
        )
        source_urls = set()
        for theme in themes["items"]:
            with self.subTest(theme=theme["category"].slug):
                page = self.client.get(theme["reference_url"])
                self.assertContains(page, '<th scope="col" lang="en">Usage</th>', html=True)
                self.assertContains(page, "data-formulation-language-row", count=6)
                source_urls.update(
                    source["url"]
                    for row in page.context["language_sections"][0]["items"]
                    for example in row["examples"]
                    for source in example["sources"]
                )
        travel = self.client.get(themes["items"][0]["url"])
        self.assertContains(travel, '<td lang="en">Say where you stayed:')
        titles = self.client.get(functions["items"][0]["url"])
        self.assertContains(titles, "Objet : Retour sur notre journée de formation")
        self.assertContains(titles, "comment s’est passée ma première semaine")
        self.assertContains(titles, "Mon expérience aux États-Unis")
        self.assertContains(titles, "Un pique-nique mémorable entre collègues")
        lessons = self.client.get(reverse("study:ee_tache_two_formulation_search"))
        source_urls.update(
            example["source_url"]
            for row in lessons.context["rows"]
            for example in row["examples"]
        )
        self.assertEqual(len(source_urls), 22)
        for url in sorted(source_urls):
            with self.subTest(url=url):
                self.assertTrue(url)
                source = self.client.get(url)
                self.assertEqual(source.status_code, 200)
                self.assertEqual(source.context["task"], task)
                self.assertIn(source.context["sujet"].category, _EE2_FORMULATION_THEMES)
        self.assertEqual(self.client.get(reverse(
            "study:ee_tache_two_formulation_language", args=["etudes-langues"],
        )).status_code, 404)

    def test_tache_two_english_guidance_is_visible_and_searchable(self):
        slug = "objet-nouvelle-personnelle"
        detail = self.client.get(reverse(
            "study:ee_tache_two_formulation_entry", args=[slug],
        ))
        search = self.client.get(
            reverse("study:ee_tache_two_formulation_search"),
            {"q": "employer's name"},
        )
        self.assertEqual([row["entry"].slug for row in search.context["rows"]], [slug])
        for page in (detail, search):
            self.assertContains(page, '<dt lang="en">When to use it</dt>', html=True)
            self.assertContains(page, '<dd lang="en">A subject line can sound friendly.')
            self.assertContains(page, '<dt lang="en">Structure and grammar</dt>', html=True)
            self.assertContains(page, '<dd lang="en">Choose the preposition that fits')
            self.assertContains(page, '<dd lang="en">Write the subject line for an email to a friend')
            self.assertContains(page, "comment s’est passée ma première semaine")

    def test_tache_two_annotations_and_learning_keep_private_task_progress(self):
        entry = get_ee_formulations(2).entries[0]
        url = reverse("study:ee_tache_two_formulation_entry", args=[entry.slug])
        note = self.client.post(
            reverse("study:annotation_create"),
            {
                "kind": AnnotationKind.NOTE,
                "quote": entry.french,
                "body": "À réutiliser.",
                "source_path": url,
                "source_key": entry.content_key,
                "source_title": entry.label,
                "task_id": self.tasks[2].pk,
                "start_offset": 0,
                "end_offset": len(entry.french),
            },
            HTTP_X_REQUESTED_WITH="fetch",
        )
        self.assertEqual(note.status_code, 201)
        self.assertEqual(note.json()["formulation_progress"]["status"], "active")
        detail = self.client.get(url)
        self.assertEqual(detail.context["row"]["status"], "active")
        self.assertRedirects(
            self.client.post(detail.context["row"]["progress_url"], {"completed": "1", "next": url}),
            url + f"#formulation-{entry.slug}",
        )

        vocabulary_url = reverse("study:ee_tache_two_formulation_language", args=["travail"])
        language = self.client.get(vocabulary_url).context["language_sections"][0]["items"][0]
        learned = self.client.post(
            language["progress_url"], {"completed": "1"}, HTTP_X_REQUESTED_WITH="fetch",
        )
        self.assertEqual(learned.json()["progress"]["completed"], 1)
        self.assertCountEqual(
            MemoryQuestionProgress.objects.filter(user=self.user).values_list("question_key", flat=True),
            [entry.content_key, formulation_language_content_key("travail", language["item"].french, tache=2)],
        )
        stats = self.client.get(reverse("study:task_stats", args=["ee", "tache-2"]))
        self.assertContains(stats, reverse("study:ee_tache_two_formulations") + "?status=new")
        self.assertEqual(
            {row["key"]: row["count"] for row in stats.context["breakdown"]}["formulations"],
            2,
        )

        self.client.force_login(factories.make_user("ee2-formulations-other"))
        self.assertEqual(self.client.get(url).context["row"]["status"], "new")
        self.assertEqual(self.client.get(vocabulary_url).context["language_progress"].completed, 0)

    def test_tache_one_themes_include_response_grounded_vocabulary(self):
        directory = self.client.get(
            reverse("study:ee_tache_one_formulations"),
        )
        themes = next(
            table for table in directory.context["tables"]
            if table["slug"] == "themes"
        )["items"]
        self.assertEqual(len(themes), 11)
        for theme in themes:
            with self.subTest(theme=theme["category"].slug):
                self.assertEqual(
                    theme["reference_label"],
                    "Vocabulaire utile",
                )
                self.assertEqual(theme["reference_count"], 10)
                page = self.client.get(theme["reference_url"])
                self.assertEqual(page.status_code, 200)
                self.assertTemplateUsed(
                    page,
                    "study/expression/ee/formulations/formulation_language.html",
                )
                self.assertEqual(
                    page.context["language_progress"].total,
                    theme["reference_count"],
                )
                self.assertContains(page, "Emploi utile")
                self.assertContains(page, "Exemples en contexte")
                self.assertContains(
                    page,
                    'data-formulation-language-recall',
                    count=1,
                )
                self.assertContains(
                    page,
                    'data-recall-column="french"',
                    count=1,
                )
                self.assertContains(
                    page,
                    'data-recall-column="english"',
                    count=1,
                )
                self.assertContains(
                    page,
                    'data-recall-cell="french"',
                )
                self.assertContains(
                    page,
                    'data-recall-cell="english"',
                    count=theme["reference_count"],
                )
                self.assertContains(
                    page,
                    reverse(
                        "study:writing_sujet_detail",
                        args=[
                            "ee",
                            "tache-1",
                            WritingSujet.objects.get(
                                task=self.tasks[1],
                                slug=content.ee_writing_sujet_slug(
                                    page.context[
                                        "language_bank"
                                    ][0].examples[0].provenance[0][0]
                                ),
                            ).pk,
                        ],
                    ),
                )

    def test_writing_pages_keep_publication_dates_without_study_site_links(self):
        for tache, task in self.tasks.items():
            sujet = task.writing_sujets.filter(is_active=True).first()
            for route in (
                "study:task_detail", "study:task_browse",
                "study:writing_sujet_detail", "study:writing_sujet_edit",
            ):
                with self.subTest(tache=tache, route=route):
                    args = [task.part.slug, task.slug]
                    if route.startswith("study:writing_sujet_"):
                        args.append(sujet.pk)
                    response = self.client.get(reverse(route, args=args))
                    self.assertEqual(response.status_code, 200)
                    self.assertNotContains(response, "formation-tcfcanada")
                    self.assertNotContains(response, "reussir-tcf")
                    self.assertContains(response, "https://translate.google.com/")
                    if route.startswith("study:writing_sujet_"):
                        self.assertContains(response, "Publication")
                    elif tache == 1 and route == "study:task_detail":
                        self.assertContains(
                            response, f'data-writing-methodology="{tache}"', count=1
                        )
                    else:
                        self.assertNotContains(response, f'data-writing-methodology="{tache}"')

    def test_deduplicated_directories_keep_first_subject_and_shared_progress(self):
        for tache, distinct, publications in ((1, 63, 138), (2, 70, 138)):
            with self.subTest(tache=tache):
                task = self.tasks[tache]
                url = reverse("study:task_browse", args=["ee", task.slug])
                original = self.client.get(url, {"deduplicate": "0"})
                expected = {}
                for category in original.context["categories"]:
                    for row in category["sujets"]:
                        expected.setdefault(row["progress_sujet"].pk, row)
                selected = next(
                    row for row in expected.values() if row["equivalent_count"]
                )
                canonical = selected["progress_sujet"]
                PersonalWritingResponse.objects.create(
                    user=self.user, sujet=canonical, body="Ma réponse personnelle.",
                )

                page = self.client.get(url)
                self.assertEqual(page.status_code, 200)
                self.assertTrue(page.context["deduplicate_subjects"])
                self.assertContains(page, 'aria-pressed="true"')
                self.assertContains(original, 'name="deduplicate" value="0"')
                enabled = self.client.get(url, {"deduplicate": "1"})
                self.assertEqual(
                    enabled.context["subject_progress"].total,
                    page.context["subject_progress"].total,
                )
                rows = [
                    row for category in page.context["categories"]
                    for row in category["sujets"]
                ]
                self.assertEqual(
                    [row["sujet"].pk for row in rows],
                    [row["sujet"].pk for row in expected.values()],
                )
                self.assertEqual(len(rows), distinct)
                self.assertContains(page, "data-subject-collection-row", count=distinct)
                self.assertEqual(page.context["subject_progress"].total, distinct)
                self.assertEqual(page.context["subject_progress"].started, 1)
                for category in page.context["categories"]:
                    self.assertGreater(category["count"], 0)
                    self.assertEqual(category["count"], len(category["sujets"]))
                    self.assertEqual(category["progress"].total, category["count"])
                representative = next(
                    row for row in rows if row["progress_sujet"].pk == canonical.pk
                )
                self.assertEqual(representative["progress"].status, "active")
                if tache == 1:
                    self.assertEqual(
                        representative["version_count"],
                        selected["version_count"] or 1,
                    )
                self.assertEqual(representative["source"], selected["source"])
                self.assertNotContains(page, "publications liées")
                self.assertNotContains(page, "Personnalisé")

                completed = self.client.post(
                    reverse(
                        "study:writing_sujet_completion",
                        args=["ee", task.slug, representative["sujet"].pk],
                    ),
                    {"completed": "1"},
                    HTTP_X_REQUESTED_WITH="fetch",
                )
                self.assertEqual(completed.status_code, 200)
                finished = self.client.get(url, {"deduplicate": "1"})
                self.assertEqual(finished.context["subject_progress"].completed, 1)
                restored = self.client.get(url, {"deduplicate": "0"})
                restored_rows = [
                    row for category in restored.context["categories"]
                    for row in category["sujets"]
                ]
                self.assertEqual(len(restored_rows), publications)
                linked = [
                    row for row in restored_rows
                    if row["progress_sujet"].pk == canonical.pk
                ]
                self.assertEqual(len(linked), selected["equivalent_count"] + 1)
                self.assertTrue(all(row["progress"].status == "done" for row in linked))
                self.assertEqual(
                    PersonalWritingResponse.objects.get(
                        user=self.user, sujet=canonical,
                    ).body,
                    "Ma réponse personnelle.",
                )

    def test_subject_navigation_uses_distinct_groups_and_preserves_opt_out(self):
        for tache, task in self.tasks.items():
            with self.subTest(tache=tache):
                browse_url = reverse("study:task_browse", args=["ee", task.slug])
                original = self.client.get(browse_url, {"deduplicate": "0"})
                category = next(
                    category for category in original.context["categories"]
                    if category["slug"] == "invitations"
                ) if tache == 1 else original.context["categories"][0]
                rows = category["sujets"]
                representatives = {}
                for row in rows:
                    representatives.setdefault(row["progress_sujet"].pk, row["sujet"])
                selected = list(representatives.values())
                if tache == 1:
                    self.assertEqual(len(rows), 20)
                    self.assertEqual(len(selected), 9)
                self.assertLess(len(selected), len(rows))
                for raw_index, row in enumerate(rows):
                    sujet = row["sujet"]
                    index = list(representatives).index(row["progress_sujet"].pk)
                    detail_url = reverse(
                        "study:writing_sujet_detail", args=["ee", task.slug, sujet.pk],
                    )
                    page = self.client.get(detail_url)
                    self.assertEqual(page.context["sujet"], sujet)
                    self.assertEqual(page.context["progress_sujet"], row["progress_sujet"])
                    self.assertEqual(page.context["position"], index + 1)
                    self.assertEqual(page.context["total"], len(selected))
                    self.assertEqual(
                        page.context["previous_sujet"],
                        selected[index - 1] if index else None,
                    )
                    self.assertEqual(
                        page.context["next_sujet"],
                        selected[index + 1] if index + 1 < len(selected) else None,
                    )
                    self.assertEqual(page.context["sujet_choices"], [
                        {
                            "label": candidate.prompt,
                            "position": number,
                            "selected": number == index + 1,
                            "url": reverse(
                                "study:writing_sujet_detail",
                                args=["ee", task.slug, candidate.pk],
                            ),
                        }
                        for number, candidate in enumerate(selected, start=1)
                    ])
                    self.assertContains(
                        page, f"Sujet {index + 1} sur {len(selected)}", count=3,
                    )
                    self.assertContains(
                        page,
                        f'data-short-label="Sujet {index + 1} sur {len(selected)}" selected',
                        count=2,
                    )
                    self.assertContains(page, "data-custom-select data-subject-select", count=2)
                    self.assertNotContains(page, "<optgroup")
                    self.assertContains(page, "prompt-nav--subject", count=2)
                    self.assertContains(page, "prompt-nav--bottom", count=1)
                    self.assertContains(original, f'href="{detail_url}?deduplicate=0"')
                    all_page = self.client.get(detail_url, {"deduplicate": "0"})
                    self.assertEqual(all_page.context["position"], raw_index + 1)
                    self.assertEqual(all_page.context["total"], len(rows))
                    self.assertEqual(
                        [choice["url"] for choice in all_page.context["sujet_choices"]],
                        [
                            reverse(
                                "study:writing_sujet_detail",
                                args=["ee", task.slug, item["sujet"].pk],
                            ) + "?deduplicate=0"
                            for item in rows
                        ],
                    )
                    self.assertEqual(
                        [choice["selected"] for choice in all_page.context["sujet_choices"]],
                        [number == raw_index for number in range(len(rows))],
                    )
                    self.assertEqual(
                        all_page.context["previous_sujet"],
                        rows[raw_index - 1]["sujet"] if raw_index else None,
                    )
                    self.assertEqual(
                        all_page.context["next_sujet"],
                        rows[raw_index + 1]["sujet"] if raw_index + 1 < len(rows) else None,
                    )
                    self.assertContains(
                        all_page,
                        f'href="{browse_url}?deduplicate=0#theme-{category["slug"]}"',
                    )
                    if raw_index + 1 < len(rows):
                        next_url = reverse(
                            "study:writing_sujet_detail",
                            args=["ee", task.slug, rows[raw_index + 1]["sujet"].pk],
                        )
                        self.assertContains(all_page, f'href="{next_url}?deduplicate=0"')

    def test_theme_boundary_arrows_follow_directory_order_and_preserve_selection_mode(self):
        for tache, task in self.tasks.items():
            for mode in ("1", "0"):
                with self.subTest(tache=tache, mode=mode):
                    directory = self.client.get(
                        reverse("study:task_browse", args=["ee", task.slug]),
                        {"deduplicate": mode},
                    )
                    categories = directory.context["categories"]
                    suffix = "?deduplicate=0" if mode == "0" else ""

                    def url(sujet):
                        return reverse(
                            "study:writing_sujet_detail", args=["ee", task.slug, sujet.pk],
                        )

                    for current, following in zip(categories, categories[1:]):
                        last = current["sujets"][-1]["sujet"]
                        first = following["sujets"][0]["sujet"]
                        last_page = self.client.get(url(last), {"deduplicate": mode})
                        first_page = self.client.get(url(first), {"deduplicate": mode})
                        self.assertEqual(last_page.context["theme_navigation"]["next"]["url"], url(first) + suffix)
                        self.assertEqual(first_page.context["theme_navigation"]["previous"]["url"], url(current["sujets"][0]["sujet"]) + suffix)
                        self.assertIsNone(last_page.context["next_sujet"])
                        self.assertIsNone(first_page.context["previous_sujet"])
                        self.assertEqual(last_page.context["position"], last_page.context["total"])
                        self.assertEqual(first_page.context["position"], 1)
                        self.assertContains(last_page, "prompt-nav__link--theme", count=2)
                        self.assertContains(last_page, escape(f"Thème suivant : {following['label']} · premier sujet"), count=4)
                        self.assertContains(first_page, escape(f"Thème précédent : {current['label']} · premier sujet"), count=4)
                    start = self.client.get(url(categories[0]["sujets"][0]["sujet"]), {"deduplicate": mode})
                    end = self.client.get(url(categories[-1]["sujets"][-1]["sujet"]), {"deduplicate": mode})
                    self.assertNotIn("previous", start.context["theme_navigation"])
                    self.assertNotIn("next", end.context["theme_navigation"])

    def test_publication_mode_survives_edit_save_and_reset(self):
        sujet = self.tasks[1].writing_sujets.filter(category="invitations").first()
        PersonalWritingResponse.objects.create(
            user=self.user, sujet=sujet, body="Ma réponse personnelle existante.",
        )
        detail_url = reverse("study:writing_sujet_detail", args=["ee", "tache-1", sujet.pk])
        edit_url = reverse("study:writing_sujet_edit", args=["ee", "tache-1", sujet.pk])
        detail = self.client.get(detail_url, {"deduplicate": "0"})
        self.assertContains(detail, f'href="{edit_url}?deduplicate=0"')
        edit = self.client.get(edit_url, {"deduplicate": "0"})
        self.assertEqual(edit.context["detail_url"], f"{detail_url}?deduplicate=0")
        for body, flag in (({"body": "Ma réponse choisie."}, "saved"), ({"action": "reset"}, "reset")):
            response = self.client.post(f"{edit_url}?deduplicate=0", body)
            self.assertRedirects(response, f"{detail_url}?{flag}=1&deduplicate=0")

    def test_deduplicated_search_matches_aliases_before_grouping_and_limiting(self):
        for tache, task in self.tasks.items():
            with self.subTest(tache=tache):
                url = reverse("study:task_search", args=["ee", task.slug])
                canonical_slugs = content.ee_writing_canonical_slug_by_slug(tache)
                eligible = task.writing_sujets.all()
                sujets = {
                    sujet.slug: sujet
                    for sujet in eligible
                }
                alias = next(
                    sujet for slug, sujet in sujets.items()
                    if sujet.prompt != sujets[canonical_slugs[slug]].prompt
                    and sujet.prompt not in sujets[canonical_slugs[slug]].prompt
                )
                canonical = sujets[canonical_slugs[alias.slug]]
                PersonalWritingResponse.objects.create(
                    user=self.user, sujet=canonical, body="Ma réponse à ce sujet.",
                )
                page = self.client.get(url, {
                    "q": alias.prompt, "scope": "subjects",
                })
                matches = page.context["writing_sujet_results"]
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0].prompt, alias.prompt)
                self.assertEqual(matches[0].progress_sujet.pk, canonical.pk)
                self.assertEqual(matches[0].subject_progress.status, "active")

                expected = {}
                for sujet in eligible.filter(prompt__icontains="vous").order_by("order", "id"):
                    expected.setdefault(canonical_slugs[sujet.slug], sujet.pk)
                self.assertGreater(len(expected), 12)
                broad = self.client.get(url, {
                    "q": "vous", "scope": "subjects",
                })
                self.assertEqual(
                    broad.context["writing_sujet_result_count"], len(expected),
                )
                self.assertEqual(
                    [sujet.pk for sujet in broad.context["writing_sujet_results"]],
                    list(expected.values())[:12],
                )
                self.assertTrue(broad.context["results_truncated"])

    def test_subject_detail_matches_oral_consigne_and_copies_subject(self):
        for tache in (1, 2):
            task = self.tasks[tache]
            sujet = WritingSujet.objects.filter(
                task=task,
                is_active=True,
            ).order_by("order", "pk").first()

            with self.subTest(tache=tache):
                response = self.client.get(
                    reverse(
                        "study:writing_sujet_detail",
                        args=[task.part.slug, task.slug, sujet.pk],
                    )
                )

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "tache-two-consigne")
                self.assertContains(response, "Copier le sujet")
                self.assertContains(
                    response,
                    'aria-label="Copier le sujet"',
                    count=1,
                )
                self.assertContains(
                    response,
                    'data-prompt-copy-source="ee-writing-subject-content"',
                )
                self.assertNotContains(response, "AI Examiner Prompt")
                self.assertNotContains(response, "Combinaison")
                edit = self.client.get(
                    reverse(
                        "study:writing_sujet_edit",
                        args=[task.part.slug, task.slug, sujet.pk],
                    )
                )
                self.assertNotContains(edit, "Combinaison")

    def test_trimmed_responses_use_plain_headings_for_models_and_personal_answers(self):
        for theme, count in (("invitations", 9), ("sorties", 8), ("accueil", 5)):
            sujets = [
                sujet for sujet in WritingSujet.objects.filter(
                    task=self.tasks[1], category=theme, is_active=True,
                )
                if sujet.model_versions
            ]
            self.assertEqual(len(sujets), count)
            for sujet in sujets:
                with self.subTest(theme=theme, sujet=sujet.slug):
                    versions = sujet.model_versions
                    url = reverse("study:writing_sujet_detail", args=["ee", "tache-1", sujet.pk])
                    page = self.client.get(url)
                    self.assertContains(
                        page, '<div class="spine-label" id="t1-model-label">Réponse</div>',
                        html=True,
                    )
                    self.assertEqual(page.context["primary_version"], versions[0])
                    self.assertEqual(page.context["other_version_count"], 0)
                    self.assertNotContains(page, "Voir les autres versions")
                    personal = PersonalWritingResponse.objects.create(
                        user=self.user, sujet=sujet, body="Ma réponse choisie reste intacte.",
                    )
                    page = self.client.get(url)
                    self.assertContains(
                        page, '<div class="spine-label" id="t1-personal-label">Réponse</div>',
                        html=True,
                    )
                    self.assertContains(page, "data-annotation-root", count=1)
                    self.assertNotContains(page, "Voir la réponse modèle")
                    self.assertEqual(
                        page.context["response_copy_texts"],
                        {"personal": personal.body},
                    )
                    sujet.refresh_from_db()
                    self.assertEqual(sujet.model_versions, versions)

    def test_response_controls_are_shared_by_aliases_and_survive_content_import(self):
        task = self.tasks[1]
        mapping = content.ee_writing_canonical_slug_by_slug(1)
        sujets = {sujet.slug: sujet for sujet in task.writing_sujets.all()}
        alias = next(
            sujet for slug, sujet in sujets.items()
            if mapping[slug] != slug and sujets[mapping[slug]].model_versions
        )
        canonical = sujets[mapping[alias.slug]]
        original = canonical.versions
        alias_url = reverse("study:writing_sujet_detail", args=["ee", task.slug, alias.pk])
        canonical_url = reverse("study:writing_sujet_detail", args=["ee", task.slug, canonical.pk])
        card = self.client.get(alias_url).context["model_version_cards"][0]
        personal = PersonalWritingResponse.objects.create(
            user=self.user, sujet=canonical, body="Ma réponse principale reste la même.",
        )
        self.assertEqual(self.client.post(card["edit_url"], {"body": "Mon autre réponse."}).status_code, 302)
        self.assertEqual(
            self.client.get(canonical_url).context["response_copy_texts"][card["copy_key"]],
            "Mon autre réponse.",
        )
        delete_url = reverse(
            "study:writing_response_delete", args=["ee", task.slug, alias.pk, card["key"]],
        )
        self.assertEqual(self.client.post(delete_url).status_code, 302)
        Command()._import_writing_sujets(
            content.load_ee_writing_categories(1),
            {"ee/tache-1": task},
            task_key="ee/tache-1",
        )
        for url in (alias_url, canonical_url):
            page = self.client.get(url)
            self.assertNotIn(card["copy_key"], page.context["response_copy_texts"])
            self.assertEqual(page.context["personal"].body, personal.body)
        canonical.refresh_from_db()
        self.assertEqual(canonical.versions, original)
        override = WritingResponseOverride.objects.get(user=self.user, sujet=canonical)
        self.assertTrue(override.is_deleted)
        self.assertEqual(override.body, "Mon autre réponse.")

    def test_untrimmed_themes_and_other_tasks_keep_existing_response_headings(self):
        for tache, theme in ((1, "voyages"), (2, "travail")):
            with self.subTest(tache=tache):
                sujet = factories.make_writing_sujet(
                    self.tasks[tache], slug=f"heading-control-{tache}", category=theme,
                    versions=("Cette réponse conserve son intitulé.",),
                )
                url = reverse("study:writing_sujet_detail", args=["ee", f"tache-{tache}", sujet.pk])
                page = self.client.get(url)
                self.assertContains(
                    page, '<div class="spine-label" id="t1-model-label">Réponse modèle</div>',
                    html=True,
                )
                PersonalWritingResponse.objects.create(
                    user=self.user, sujet=sujet, body="Une réponse personnelle inchangée.",
                )
                page = self.client.get(url)
                self.assertContains(
                    page,
                    '<div class="spine-label" id="t1-personal-label">'
                    'Ma version <span class="chip chip--accent">Personnelle</span></div>',
                    html=True,
                )

    def test_multiline_subject_keeps_its_visible_structure(self):
        task = self.tasks[1]
        sujet = WritingSujet.objects.filter(
            task=task,
            is_active=True,
        ).order_by("order", "pk").first()
        sujet.prompt = "Message reçu : Bonjour !\nRépondez avec deux conseils."
        sujet.save(update_fields=["prompt"])

        response = self.client.get(
            reverse(
                "study:writing_sujet_detail",
                args=[task.part.slug, task.slug, sujet.pk],
            )
        )

        self.assertContains(
            response,
            "Message reçu : Bonjour !<br>Répondez avec deux conseils.",
            html=True,
        )

    def test_equivalent_sujets_share_personal_response_and_completion(self):
        for tache in (1, 2):
            task = self.tasks[tache]
            group = content.load_ee_equivalent_groups(tache)[0]
            canonical_slug = content.ee_writing_sujet_slug(group.canonical)
            alias_slug = content.ee_writing_sujet_slug(
                next(member for member in group.members if member != group.canonical)
            )
            canonical = WritingSujet.objects.get(
                task=task,
                slug=canonical_slug,
            )
            alias = WritingSujet.objects.get(task=task, slug=alias_slug)
            edit_url = reverse(
                "study:writing_sujet_edit",
                args=[task.part.slug, task.slug, alias.pk],
            )
            completion_url = reverse(
                "study:writing_sujet_completion",
                args=[task.part.slug, task.slug, alias.pk],
            )

            with self.subTest(tache=tache):
                saved = self.client.post(
                    edit_url,
                    {"action": "save", "body": "Ma réponse personnelle partagée."},
                )
                self.assertEqual(saved.status_code, 302)
                edit = WritingResponseOverride.objects.get(user=self.user, sujet__task=task)
                self.assertEqual(edit.sujet_id, canonical.pk)
                self.assertEqual(edit.body, "Ma réponse personnelle partagée.")
                self.assertFalse(PersonalWritingResponse.objects.filter(user=self.user, sujet__task=task).exists())

                detail = self.client.get(
                    reverse(
                        "study:writing_sujet_detail",
                        args=[task.part.slug, task.slug, alias.pk],
                    )
                )
                self.assertEqual(detail.context["progress_sujet"], canonical)
                self.assertContains(detail, "Ma réponse personnelle partagée.")
                self.assertContains(detail, "Sujets équivalents")
                self.assertContains(detail, "progression sont partagées")

                completed = self.client.post(
                    completion_url,
                    {"completed": "1"},
                    HTTP_X_REQUESTED_WITH="fetch",
                )
                self.assertEqual(completed.status_code, 200)
                self.assertTrue(
                    WritingSujetCompletion.objects.filter(
                        user=self.user,
                        sujet=canonical,
                    ).exists()
                )
                self.assertFalse(
                    WritingSujetCompletion.objects.filter(
                        user=self.user,
                        sujet=alias,
                    ).exists()
                )

    def test_each_writing_response_version_has_its_own_plain_text_copy(self):
        other_user = factories.make_user("other-response-copy-user")
        for tache in (1, 2):
            task = self.tasks[tache]
            sujets = list(WritingSujet.objects.filter(task=task, is_active=True))
            sujet = next(
                (
                    sujet for sujet in sujets
                    if len(sujet.model_versions) > 1
                ),
                None,
            )
            if sujet is None:
                sujet = sujets[0]
                sujet.versions = [
                    *sujet.model_versions,
                    {
                        "body": "Une seconde réponse modèle pour vérifier la copie.",
                        "origin": "author",
                    },
                ]
                sujet.save(update_fields=["versions"])
            PersonalWritingResponse.objects.create(
                user=other_user, sujet=sujet, body="Réponse privée d'un autre compte."
            )
            expected = {
                f"model-{number}": version["body"]
                for number, version in enumerate(sujet.model_versions, 1)
            }
            for has_personal in (False, True):
                with self.subTest(tache=tache, personal=has_personal):
                    if has_personal:
                        body = "Bonjour !\n\nTexte <personnel> & fidèle.\n</script>"
                        PersonalWritingResponse.objects.create(
                            user=self.user, sujet=sujet, body=body
                        )
                        expected["personal"] = body
                        expected.pop("model-1")
                    page = self.client.get(
                        reverse(
                            "study:writing_sujet_detail",
                            args=["ee", task.slug, sujet.pk],
                        )
                    )
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(page.context["response_copy_texts"], expected)
                    payload = re.search(
                        r'<script id="ee-writing-response-content" type="application/json">(.*?)</script>',
                        page.content.decode(),
                        re.DOTALL,
                    )
                    self.assertIsNotNone(payload)
                    self.assertEqual(json.loads(payload.group(1)), expected)
                    self.assertContains(
                        page,
                        'data-prompt-copy-source="ee-writing-response-content"',
                        count=len(expected),
                    )
                    for key in expected:
                        self.assertContains(page, f'data-prompt-copy-key="{key}"')
                    self.assertNotContains(page, "Réponse privée d'un autre compte.")

    def test_barbara_subjects_display_shared_versions_links_and_progress(self):
        task = self.tasks[1]
        canonical, alias = [
            WritingSujet.objects.get(
                task=task,
                slug=content.ee_writing_sujet_slug(
                    f"ee-tache1:janvier:combinaison-{number}"
                ),
            )
            for number in (6, 10)
        ]
        Annotation.objects.create(
            user=self.user,
            task=task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Coucou Barbara",
            source_key=f"writing-sujet:{canonical.pk}:model-1",
            source_path=reverse(
                "study:writing_sujet_detail",
                args=["ee", "tache-1", canonical.pk],
            ),
            start_offset=0,
            end_offset=14,
        )
        directory = self.client.get(
            reverse("study:task_browse", args=["ee", "tache-1"]),
            {"deduplicate": "0"},
        )
        rows = [
            row
            for category in directory.context["categories"]
            for row in category["sujets"]
            if row["sujet"].pk in {canonical.pk, alias.pk}
        ]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["progress_sujet"], canonical)
            self.assertEqual(row["progress"].status, "active")
            self.assertEqual(row["version_count"], 1)
            self.assertEqual(row["equivalent_count"], 1)
        self.assertNotContains(directory, "publications liées")

        saved = self.client.post(
            reverse(
                "study:writing_sujet_edit",
                args=["ee", "tache-1", alias.pk],
            ),
            {"action": "save", "body": "Voici ma suggestion pour Barbara."},
        )
        self.assertEqual(saved.status_code, 302)
        completed = self.client.post(
            reverse(
                "study:writing_sujet_completion",
                args=["ee", "tache-1", alias.pk],
            ),
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        self.assertEqual(completed.status_code, 200)
        for current, linked in ((canonical, alias), (alias, canonical)):
            with self.subTest(sujet=current.slug):
                page = self.client.get(
                    reverse(
                        "study:writing_sujet_detail",
                        args=["ee", "tache-1", current.pk],
                    )
                )
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.context["progress_sujet"], canonical)
                self.assertEqual(len(page.context["model_versions"]), 1)
                self.assertEqual(
                    page.context["equivalent_sujets"][0]["sujet"], linked
                )
                self.assertEqual(page.context["writing_progress"].status, "done")
                self.assertEqual(
                    page.context["primary_version"]["body"],
                    "Voici ma suggestion pour Barbara.",
                )
                self.assertContains(page, "Sujets équivalents")
                self.assertContains(
                    page,
                    reverse(
                        "study:writing_sujet_detail",
                        args=["ee", "tache-1", linked.pk],
                    ),
                )

    def test_all_equivalent_directory_rows_share_versions_and_progress(self):
        for tache in (1, 2):
            task = self.tasks[tache]
            sujets = {
                sujet.slug: sujet
                for sujet in WritingSujet.objects.filter(task=task)
            }
            groups = content.load_ee_equivalent_groups(tache)
            for index, group in enumerate(groups):
                canonical = sujets[content.ee_writing_sujet_slug(group.canonical)]
                if index % 3 == 1:
                    PersonalWritingResponse.objects.create(
                        user=self.user, sujet=canonical, body="Ma réponse."
                    )
                elif index % 3 == 2:
                    WritingSujetCompletion.objects.create(
                        user=self.user, sujet=canonical
                    )
            page = self.client.get(
                reverse("study:task_browse", args=["ee", task.slug]),
                {"deduplicate": "0"},
            )
            self.assertEqual(page.status_code, 200)
            rows = {
                row["source"].source_key: row
                for category in page.context["categories"]
                for row in category["sujets"]
            }
            self.assertEqual(len(rows), 138)
            for index, group in enumerate(groups):
                canonical = sujets[content.ee_writing_sujet_slug(group.canonical)]
                for member in group.members:
                    with self.subTest(tache=tache, member=member):
                        row = rows[member]
                        self.assertEqual(row["progress_sujet"], canonical)
                        if tache == 1:
                            self.assertEqual(
                                row["version_count"],
                                len(canonical.model_versions) or int(index % 3 == 1),
                            )
                        self.assertEqual(row["equivalent_count"], len(group.members) - 1)
                        self.assertEqual(
                            row["progress"].status,
                            ("new", "active", "done")[index % 3],
                        )

    def test_search_uses_canonical_progress_and_controls_across_writing_tasks(self):
        other_user = factories.make_user("other-writing-search")
        pairs = {}
        for tache in (1, 2):
            task = self.tasks[tache]
            group = content.load_ee_equivalent_groups(tache)[0]
            canonical, alias = [
                WritingSujet.objects.get(
                    task=task, slug=content.ee_writing_sujet_slug(key)
                )
                for key in (group.canonical, group.members[1])
            ]
            WritingSujet.objects.filter(pk__in=[canonical.pk, alias.pk]).update(
                prompt="Repère de recherche partagé"
            )
            if tache == 1:
                Annotation.objects.create(
                    user=self.user,
                    task=task,
                    kind=AnnotationKind.HIGHLIGHT,
                    source_key=f"writing-sujet:{canonical.pk}:model-1",
                    source_path=reverse(
                        "study:writing_sujet_detail",
                        args=["ee", task.slug, canonical.pk],
                    ),
                    quote=canonical.model_versions[0]["body"][:7],
                    start_offset=0,
                    end_offset=7,
                )
            else:
                PersonalWritingResponse.objects.create(
                    user=self.user, sujet=canonical, body="Ma version personnelle."
                )
            pairs[tache] = (canonical, alias)
        WritingSujetCompletion.objects.create(
            user=other_user, sujet=pairs[2][0]
        )

        def assert_results(url, expected, count):
            page = self.client.get(
                url, {"q": "Repère de recherche", "scope": "subjects", "deduplicate": "0"}
            )
            self.assertEqual(page.status_code, 200)
            self.assertEqual(len(page.context["writing_sujet_results"]), count)
            for sujet in page.context["writing_sujet_results"]:
                tache = int(sujet.task.slug[-1])
                canonical, _ = pairs[tache]
                self.assertEqual(sujet.progress_sujet.pk, canonical.pk)
                self.assertEqual(sujet.subject_progress.status, expected[tache])
                self.assertContains(
                    page, f'data-writing-sujet-progress-row="{canonical.pk}"'
                )
                self.assertContains(
                    page, f'data-writing-sujet-id="{canonical.pk}"'
                )
                completion_url = reverse(
                    "study:writing_sujet_completion",
                    args=["ee", sujet.task.slug, canonical.pk],
                )
                self.assertContains(page, f'action="{completion_url}"')
                self.assertContains(
                    page,
                    reverse(
                        "study:writing_sujet_detail",
                        args=["ee", sujet.task.slug, sujet.pk],
                    ),
                )

        for tache in (1, 2):
            assert_results(
                reverse("study:task_search", args=["ee", f"tache-{tache}"]),
                {tache: "active"},
                2,
            )
        assert_results(reverse("study:search"), {1: "active", 2: "active"}, 4)
        for canonical, _ in pairs.values():
            WritingSujet.objects.filter(pk=canonical.pk).update(
                prompt="Le sujet canonique ne correspond pas au filtre."
            )
        assert_results(reverse("study:search"), {1: "active", 2: "active"}, 2)

        canonical, alias = pairs[1]
        completed = self.client.post(
            reverse(
                "study:writing_sujet_completion",
                args=["ee", "tache-1", alias.pk],
            ),
            {"completed": "1"},
        )
        self.assertEqual(completed.status_code, 302)
        assert_results(reverse("study:search"), {1: "done", 2: "active"}, 2)
        self.client.force_login(other_user)
        assert_results(reverse("study:search"), {1: "new", 2: "done"}, 2)

    def test_search_batches_canonicals_missing_from_the_result_slice(self):
        from study.views.library import _canonical_writing_sujets

        groups = content.load_ee_equivalent_groups(1)[:10]
        aliases = list(
            WritingSujet.objects.filter(
                task=self.tasks[1],
                slug__in=[
                    content.ee_writing_sujet_slug(group.members[1])
                    for group in groups
                ],
            ).select_related("task__part")
        )
        for subset in (aliases[:1], aliases):
            with self.subTest(size=len(subset)):
                with self.assertNumQueries(1):
                    canonicals = _canonical_writing_sujets(subset)
                self.assertEqual(len(canonicals), len(subset))
                for alias in subset:
                    self.assertNotEqual(canonicals[alias.pk].pk, alias.pk)

    def test_equivalent_writing_paths_share_and_canonicalize_highlights(self):
        task = self.tasks[1]
        group = content.load_ee_equivalent_groups(1)[0]
        canonical = WritingSujet.objects.get(
            task=task,
            slug=content.ee_writing_sujet_slug(group.canonical),
        )
        alias = WritingSujet.objects.get(
            task=task,
            slug=content.ee_writing_sujet_slug(
                next(
                    member
                    for member in group.members
                    if member != group.canonical
                )
            ),
        )
        canonical_path = reverse(
            "study:writing_sujet_detail",
            args=[task.part.slug, task.slug, canonical.pk],
        )
        alias_path = reverse(
            "study:writing_sujet_detail",
            args=[task.part.slug, task.slug, alias.pk],
        )
        source_key = f"writing-sujet:{canonical.pk}:model-1"
        canonical.versions = [{"body": "Réponse modèle."}]
        canonical.save(update_fields=["versions"])

        created = self.client.post(
            reverse("study:annotation_create"),
            {
                "kind": AnnotationKind.HIGHLIGHT,
                "quote": "Réponse",
                "start_offset": "0",
                "end_offset": "7",
                "prefix": "",
                "suffix": "",
                "source_path": f"{alias_path}?saved=1",
                "source_key": source_key,
                "source_title": "Sujet équivalent",
                "task_id": str(task.pk),
                "overlap_ids": "",
            },
        )

        self.assertEqual(created.status_code, 201)
        annotation = Annotation.objects.get(pk=created.json()["id"])
        self.assertEqual(annotation.source_path, canonical_path)
        for source_path in (canonical_path, alias_path):
            with self.subTest(source_path=source_path):
                response = self.client.get(
                    reverse("study:annotations_for_source"),
                    {"source_path": source_path},
                )
                self.assertEqual(
                    [row["id"] for row in response.json()["highlights"]],
                    [annotation.pk],
                )

        alias_edit_path = reverse(
            "study:writing_sujet_edit",
            args=[task.part.slug, task.slug, alias.pk],
        )
        canonical_edit_path = reverse(
            "study:writing_sujet_edit",
            args=[task.part.slug, task.slug, canonical.pk],
        )
        edited = self.client.post(
            reverse("study:annotation_create"),
            {
                "kind": AnnotationKind.HIGHLIGHT,
                "quote": "modèle",
                "start_offset": "8",
                "end_offset": "14",
                "prefix": "",
                "suffix": "",
                "source_path": alias_edit_path,
                "source_key": source_key,
                "source_title": "Édition équivalente",
                "task_id": str(task.pk),
                "overlap_ids": "",
            },
        )
        edit_annotation = Annotation.objects.get(pk=edited.json()["id"])
        self.assertEqual(edit_annotation.source_path, canonical_edit_path)
        response = self.client.get(
            reverse("study:annotations_for_source"),
            {"source_path": canonical_path},
        )
        self.assertEqual(
            {row["id"] for row in response.json()["highlights"]},
            {annotation.pk, edit_annotation.pk},
        )

    def test_expression_summaries_count_canonical_once_and_include_formulations(self):
        task = self.tasks[1]
        group = content.load_ee_equivalent_groups(1)[0]
        canonical = WritingSujet.objects.get(
            task=task,
            slug=content.ee_writing_sujet_slug(group.canonical),
        )
        WritingSujetCompletion.objects.create(
            user=self.user,
            sujet=canonical,
        )

        summaries = expression_task_summaries(
            timezone.now(), self.user, Task.objects.filter(part=task.part).select_related("part"),
        )
        first = summaries[task.pk]["stats"]["progress"]
        second = summaries[self.tasks[2].pk]["stats"]["progress"]
        self.assertEqual(first.completed, 1)
        self.assertEqual(first.total, 63 + len(get_ee_formulations(1).entries))
        self.assertEqual(second.total, 138 + len(get_ee_formulations(2).entries))
