from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from study.accounts.services import provision_user_study_data
from study.management.commands.import_content import Command
from study.models import (
    Annotation, Card, CardState, CardType, Phrase, PhraseCategory, PhraseTier,
    PersonalResponse, Rating, ReviewLog, ReviewSession, Theme,
    ThemeVocabularyProgress, WrittenResponseCompletion,
)
from study.review.progress import subject_progress_by_response
from study.review.queue import scoped_cards

from . import factories


class WrittenReviewRetirementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = factories.make_user()
        cls.task = factories.make_task(factories.make_part("ee"), "tache-3")
        theme = factories.make_theme("ee-tache-3-test", task=cls.task)
        cls.response = factories.make_response(theme=theme, family=factories.make_family("ee-only"))
        cls.prompt = cls.response.prompts.get()
        cls.oral = factories.make_spine_card(user=cls.user)

    def setUp(self):
        self.client.force_login(self.user)

    def test_written_review_routes_and_inferred_scopes_are_gone(self):
        for route, args in (
            ("part_review", ["ee"]),
            ("task_review", ["ee", "tache-3"]),
            ("task_review_hub", ["ee", "tache-3"]),
            ("task_revisit_list", ["ee", "tache-3"]),
            ("task_phrases", ["ee", "tache-2"]),
            ("task_vocabulary_theme", ["ee", "tache-2", "ee-tache-2-voyages"]),
        ):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(reverse(f"study:{route}", args=args)).status_code, 404)
        for scope in (
            {"response": self.response.pk}, {"prompt": self.prompt.pk},
            {"theme": self.response.theme.slug}, {"family": self.response.family.slug},
        ):
            with self.subTest(scope=scope):
                self.assertEqual(self.client.get(reverse("study:review"), scope).status_code, 404)
                self.assertEqual(self.client.get(reverse("study:review_next"), scope).status_code, 404)
        written = {"part": "ee", "task": "tache-3"}
        self.assertEqual(self.client.get(reverse("study:review_previous"), written).status_code, 404)
        self.assertEqual(self.client.post(reverse("study:review_undo"), written).status_code, 404)
        self.assertEqual(self.client.post(reverse("study:review_answer"), {
            **written, "card_id": self.oral.pk, "action": "correct",
        }).status_code, 404)

    def test_old_written_session_resumes_the_remaining_queue_without_its_old_card(self):
        card = Card.objects.create(user=self.user, response=self.response, card_type=CardType.SPINE)
        ReviewSession.objects.create(
            user=self.user, current_card=card, scope={"response": str(self.response.pk)},
            presentation_token="old-token",
        )
        self.assertEqual(list(scoped_cards(user=self.user)), [self.oral])
        next_card = self.client.get(reverse("study:review_next")).json()
        self.assertEqual(next_card["card_id"], self.oral.pk)
        self.assertNotEqual(next_card["presentation_token"], "old-token")

    def test_completion_and_provisioning_never_recreate_written_cards(self):
        url = reverse("study:subject_completion", args=["ee", self.task.slug, self.response.pk])
        for completed in (True, False, True):
            page = self.client.post(url, {"completed": str(int(completed))}, HTTP_X_REQUESTED_WITH="fetch")
            self.assertEqual(page.status_code, 200)
            self.assertIs(page.json()["completed"], completed)
            self.assertIs(
                subject_progress_by_response(
                    self.user, [self.response.pk],
                )[self.response.pk].explicitly_completed,
                completed,
            )
        provision_user_study_data(self.user, force=True)
        Command()._sync_cards({self.response.content_key: self.response}, user=self.user)
        self.assertFalse(Card.objects.filter(response=self.response).exists())
        stats = self.client.get(reverse("study:task_stats", args=["ee", self.task.slug]))
        self.assertEqual(next(item["count"] for item in stats.context["breakdown"] if item["key"] == "subjects"), 1)
        data = self.client.get(reverse("study:export_account")).json()["written_response_completions"]
        self.assertEqual([item["response_key"] for item in data], [self.response.content_key])
        self.client.post(reverse("study:reset_progress"), {
            "current_pin": "123456", "confirmation": "REINITIALISER",
        })
        self.assertFalse(WrittenResponseCompletion.objects.filter(user=self.user).exists())

    def test_provisioning_consumes_duplicates_without_reviving_a_cleared_marker(self):
        owned = WrittenResponseCompletion.objects.create(user=self.user, response=self.response)
        WrittenResponseCompletion.objects.create(response=self.response)
        provision_user_study_data(self.user, force=True)
        self.assertEqual(list(WrittenResponseCompletion.objects.all()), [owned])

        self.client.post(reverse("study:subject_completion", args=["ee", self.task.slug, self.response.pk]), {
            "completed": "0",
        })
        provision_user_study_data(self.user, force=True)
        self.assertFalse(WrittenResponseCompletion.objects.exists())


class WrittenReviewMigrationTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        before = [("study", "0082_oral_bilan_refresh_version")]
        executor.migrate(before)
        self.legacy_apps = executor.loader.project_state(before).apps

    def test_only_exclusive_practice_data_is_deleted_and_completion_stays_exact(self):
        user, other = factories.make_user(), factories.make_user()
        ee = factories.make_part("ee")
        task = factories.make_task(ee, "tache-3")
        ee2 = factories.make_task(ee, "tache-2")
        theme = factories.make_theme("ee-tache-3-travail", task=task)
        deck = factories.make_theme("ee-tache-2-travail", task=ee2)
        category = PhraseCategory.objects.create(
            name="EE Tâche 2 · Verbes du récit", slug="ee2-verbes", content_key="legacy:ee2-verbes",
        )
        now = timezone.now()
        finished = factories.make_spine_card(user=user, theme=theme, subject_completed_at=now)
        practiced = factories.make_spine_card(user=user, theme=theme, state=CardState.REVIEW, reps=8)
        historic = factories.make_spine_card(user=user, theme=theme, subject_completed_at=now)
        historic.response.is_active = False
        historic.response.save(update_fields=["is_active"])
        historical_prompt = historic.response.prompts.get()
        historical_prompt.response = practiced.response
        historical_prompt.save(update_fields=["response"])
        unclaimed = Card.objects.create(
            card_type=CardType.SPINE, response=finished.response, subject_completed_at=now,
        )
        oral_task = factories.make_task(factories.make_part("eo"), "tache-1")
        oral = factories.make_spine_card(user=user, theme=factories.make_theme("oral", task=oral_task))
        oral_prompt = oral.response.prompts.get()
        ee_prompt = finished.response.prompts.get()
        ee2_phrase = factories.make_phrase(category=category, tier=PhraseTier.THEME, vocabulary_theme=deck)
        written_only = factories.make_phrase(tier=PhraseTier.SUBJECT)
        written_only.source_prompts.add(ee_prompt)
        shared_deck = factories.make_theme("ee-tache-2-shared", task=ee2)
        shared = factories.make_phrase(tier=PhraseTier.THEME, vocabulary_theme=shared_deck)
        shared.source_prompts.add(ee_prompt, oral_prompt)
        comp = factories.make_phrase(tier=PhraseTier.COMPREHENSION)
        comp.source_prompts.add(ee_prompt)
        comp.source_questions.add(factories.make_comprehension_test(question_count=1).questions.get())
        ee2_card, legacy_card, shared_card, comp_card = [
            factories.make_phrase_card(user=user, phrase=phrase)
            for phrase in (ee2_phrase, written_only, shared, comp)
        ]
        completed_vocab = ThemeVocabularyProgress.objects.create(user=user, phrase=ee2_phrase)
        logs = [
            ReviewLog.objects.create(
                user=user, card=card, rating=Rating.GOOD,
                state_before=CardState.NEW, state_after=CardState.REVIEW,
            )
            for card in (finished, ee2_card, oral, shared_card, comp_card)
        ]
        scoped = ReviewSession.objects.create(
            user=other, scope={"prompt": str(ee_prompt.pk), "kind": "spine"},
            revisit_seen_card_ids=[finished.pk], presentation_token="written-token",
        )
        mixed = ReviewSession.objects.create(
            user=user, scope={"kind": "revisit"}, current_card=oral,
            previous_card=ee2_card, previous_review=logs[1],
            presentation_token="oral-token", revisit_seen_card_ids=[oral.pk, ee2_card.pk],
        )
        note = Annotation.objects.create(
            user=user, task=task, kind="note", quote="Mon avis", body="À garder",
            source_path="/expression/ecrite/tache-3/revision/",
            source_key=f"response:{finished.response.content_key}:back", start_offset=0, end_offset=8,
        )
        personal = PersonalResponse.objects.create(user=user, response=finished.response, position="Mon avis")
        bookmark = self.legacy_apps.get_model("study", "SubjectBookmark").objects.create(
            user_id=user.pk, response_id=finished.response_id,
        )
        attempt = self.legacy_apps.get_model("study", "WritingSimulationAttempt").objects.create(
            user_id=user.pk, task_id=task.pk, prompt_id=ee_prompt.pk, body="Mon texte", deadline_at=now,
        )

        MigrationExecutor(connection).migrate([("study", "0083_retire_written_review")])

        self.assertEqual(
            set(WrittenResponseCompletion.objects.values_list("user_id", "response_id", "completed_at")),
            {(user.pk, finished.response_id, now), (user.pk, historic.response_id, now),
             (None, unclaimed.response_id, now)},
        )
        self.assertEqual(set(Card.objects.values_list("pk", flat=True)), {oral.pk, shared_card.pk, comp_card.pk})
        self.assertEqual(set(ReviewLog.objects.values_list("pk", flat=True)), {log.pk for log in logs[2:]})
        self.assertEqual(set(Phrase.objects.values_list("pk", flat=True)), {shared.pk, comp.pk})
        self.assertFalse(Theme.objects.filter(pk=deck.pk).exists())
        self.assertFalse(PhraseCategory.objects.filter(pk=category.pk).exists())
        self.assertFalse(ThemeVocabularyProgress.objects.filter(pk=completed_vocab.pk).exists())
        for item in (note, personal, bookmark, attempt, ee_prompt):
            item.refresh_from_db()
        scoped.refresh_from_db()
        mixed.refresh_from_db()
        self.assertEqual((scoped.scope, scoped.presentation_token, scoped.revisit_seen_card_ids), ({}, "", []))
        self.assertEqual((mixed.previous_card_id, mixed.previous_review_id), (None, None))
        self.assertEqual((mixed.current_card_id, mixed.presentation_token, mixed.revisit_seen_card_ids),
                         (oral.pk, "oral-token", [oral.pk]))

        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        self.assertEqual(subject_progress_by_response(user, [practiced.response_id])[practiced.response_id].status, "new")
        command = Command()
        retained = command._import_phrases([], {})
        command._link_comprehension_vocabulary([], retained=retained)
        self.assertEqual(
            list(scoped_cards({"part": "eo", "task": oral_task.slug, "kind": "theme_vocab"}, user=user)),
            [shared_card],
        )
        self.assertEqual(list(scoped_cards({"kind": "vocab"}, user=user)), [comp_card])
        self.assertEqual(set(ReviewLog.objects.values_list("pk", flat=True)), {log.pk for log in logs[2:]})
