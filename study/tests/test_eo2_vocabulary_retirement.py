from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from study.catalogue.retirement import active_phrases
from study.management.commands.import_content import Command
from study.models import (
    Annotation, Card, CardState, Phrase, PhraseCategory, PhraseTier, Rating,
    ReviewLog, ReviewSession, ThemeVocabularyProgress,
)
from study.review.queue import scoped_cards

from . import factories


class Eo2VocabularyMigrationTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        before = [("study", "0088_writing_evaluation_queue")]
        executor.migrate(before)
        self.legacy_apps = executor.loader.project_state(before).apps

    def test_only_eo2_theme_phrases_and_their_learning_records_are_removed(self):
        user = factories.make_user()
        part = factories.make_part("eo")
        task = factories.make_task(part, "tache-2")
        theme = factories.make_theme("tache-2-sport", task=task)
        spine = factories.make_spine_card(user=user, theme=theme, subject_completed_at=timezone.now())
        prompt = spine.response.prompts.get()
        other_task = factories.make_task(part, "tache-1")
        other_theme = factories.make_theme("oral", task=other_task)
        other_prompt = factories.make_response(theme=other_theme).prompts.get()
        category = PhraseCategory.objects.create(
            name="Thème · Mots clés", slug="theme-mots-cles", content_key="legacy:theme-mots-cles",
        )
        retired = factories.make_phrase(tier=PhraseTier.THEME, category=category)
        retired.source_prompts.add(prompt)
        direct = factories.make_phrase(tier=PhraseTier.THEME, vocabulary_theme=theme, is_active=False)
        subject = factories.make_phrase(tier=PhraseTier.SUBJECT)
        subject.source_prompts.add(prompt)
        shared = factories.make_phrase(tier=PhraseTier.THEME, vocabulary_theme=theme)
        shared.source_prompts.add(prompt, other_prompt)
        listening = factories.make_phrase(tier=PhraseTier.THEME)
        listening.source_prompts.add(prompt)
        question = factories.make_legacy_listening_question(self.legacy_apps)
        listening.source_questions.add(question.pk)
        cards = [
            factories.make_phrase_card(user=user, phrase=phrase)
            for phrase in (retired, direct, subject, shared, listening)
        ]
        logs = [
            ReviewLog.objects.create(
                user=user, card=card, rating=Rating.GOOD,
                state_before=CardState.NEW, state_after=CardState.REVIEW,
            )
            for card in cards
        ]
        for phrase in (retired, shared):
            ThemeVocabularyProgress.objects.create(user=user, phrase=phrase)
        directory = "/expression/orale/tache-2/vocabulaire-par-theme/sport/"
        for phrase in (retired, shared, subject):
            Annotation.objects.create(
                user=user, task=task, kind="highlight", source_key=f"phrase:{phrase.phrase_id}:catalog",
                source_path=directory if phrase == shared else "/revision/",
                quote="mot", start_offset=0, end_offset=3,
            )
        Annotation.objects.create(
            user=user, task=task, kind="note", source_key="old:directory", source_path=directory,
            quote="mot", start_offset=0, end_offset=3,
        )
        mixed = ReviewSession.objects.create(
            user=user, current_card=spine, scope={"kind": "revisit"}, presentation_token="keep",
            previous_card=cards[0], previous_review=logs[0], revisit_seen_card_ids=[cards[0].pk, spine.pk],
        )
        scoped = ReviewSession.objects.create(
            user=factories.make_user(), scope={"kind": "theme_vocab", "theme": theme.slug},
            presentation_token="old-deck", revisit_seen_card_ids=[cards[0].pk],
        )
        self.assertEqual(set(active_phrases()), {subject, shared, listening})
        self.assertEqual(set(scoped_cards({
            "part": "eo", "task": task.slug, "response": spine.response_id,
        }, user=user)), {spine, cards[2]})

        MigrationExecutor(connection).migrate([("study", "0089_retire_eo2_theme_vocabulary")])

        self.assertEqual(set(Phrase.objects.all()), {subject, shared, listening})
        self.assertFalse(PhraseCategory.objects.filter(pk=category.pk).exists())
        self.assertEqual(set(Card.objects.all()), {spine, *cards[2:]})
        self.assertEqual(set(ReviewLog.objects.all()), set(logs[2:]))
        self.assertEqual(ThemeVocabularyProgress.objects.get().phrase, shared)
        self.assertEqual(set(Annotation.objects.values_list("source_key", flat=True)), {
            f"phrase:{phrase.phrase_id}:catalog" for phrase in (subject, shared)
        })
        mixed.refresh_from_db()
        scoped.refresh_from_db()
        self.assertEqual((mixed.previous_card_id, mixed.previous_review_id), (None, None))
        self.assertEqual((mixed.current_card, mixed.presentation_token, mixed.revisit_seen_card_ids),
                         (spine, "keep", [spine.pk]))
        self.assertEqual((scoped.scope, scoped.presentation_token, scoped.revisit_seen_card_ids), ({}, "", []))
        self.assertEqual(list(prompt.phrases.all()), [subject])
        self.assertIsNotNone(Card.objects.get(pk=spine.pk).subject_completed_at)
        shared.refresh_from_db()
        self.assertIsNone(shared.vocabulary_theme_id)
        self.assertEqual(list(shared.source_prompts.all()), [other_prompt])

        command = Command()
        retained = command._import_phrases([], {})
        command._link_comprehension_vocabulary([], retained=retained)
        self.assertEqual(list(listening.source_questions.values_list("pk", flat=True)), [question.pk])
        self.assertEqual(list(scoped_cards({
            "part": "eo", "task": other_task.slug, "kind": "theme_vocab",
        }, user=user)), [cards[3]])
