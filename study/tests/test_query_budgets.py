"""Query budgets and legacy-equality proofs for the audited page families.

Each optimization has two guards here: an absolute budget (or a no-growth
check) so a regression is visible, and an equality check against the query
shape it replaced so the numbers cannot drift.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

from django.db import connection
from django.db.models import Count, Q
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from study.catalogue import loader as content_module
from study.review import queue as queue_module
from study.accounts.services import provision_user_study_data
from study.expression.ee.formulations.catalogue import get_ee_formulations
from study.management.commands.import_content import Command
from study.models import (
    Annotation,
    AnnotationKind,
    Card,
    CardState,
    CardType,
    ComprehensionAttempt,
    ComprehensionAttemptStatus,
    ComprehensionMode,
    ComprehensionTest,
    ComprehensionTestCompletion,
    ContentImportState,
    MemoryQuestionProgress,
    PersonalResponse,
    Phrase,
    PhraseCategory,
    PhraseTier,
    Prompt,
    Rating,
    Response,
    ReviewLog,
    Task,
    Theme,
    WrittenResponseCompletion,
)
from study.navigation.routing import FORMULATION_ROUTE_NAMES, prompt_detail_url
from study.review.progress import (
    card_unit_progress_from_rows,
    subject_progress_by_response,
)
from study.views.helpers import (
    _review_batches,
    deck_stats,
)
from study.views.library import _distinct_count, _limited_results

from . import factories
from .test_french_audio import SETTINGS as AUDIO_SETTINGS





def legacy_forecast(active_cards, today):
    """The fourteen per-day counts the stats page used to run separately."""
    active = active_cards.filter(
        state__in=[CardState.REVIEW, CardState.LEARNING, CardState.RELEARNING]
    )
    forecast = []
    for offset in range(0, 14):
        day = today + timezone.timedelta(days=offset)
        start = timezone.make_aware(
            timezone.datetime.combine(day, timezone.datetime.min.time())
        )
        end = start + timezone.timedelta(days=1)
        if offset == 0:
            count = active.filter(due__lt=end).count()
        else:
            count = active.filter(due__gte=start, due__lt=end).count()
        forecast.append({"date": day, "count": count})
    return forecast


class QueryBudgetTestCase(TestCase):
    """Shared plumbing: a logged-in learner and a warm query counter."""

    def _query_count(self, url):
        self.client.get(url)  # warm the content-loader caches
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        return len(ctx.captured_queries)

    def _queries(self, url):
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        return response, ctx.captured_queries


class ExpressionPageBudgetTests(QueryBudgetTestCase):
    """Part, task, browse, review hub and stats pages of one task family."""

    def setUp(self):
        self.user = factories.make_user("budgets")
        self.client.force_login(self.user)
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-3")
        self.functional_category = PhraseCategory.objects.create(
            slug="budget-nuancer-et-comparer",
            name="Nuancer et comparer",
            content_key="test-category:budget-nuancer",
            order=10,
        )
        self.themes = [
            self._theme_with_content(f"theme-{index}", responses=3)
            for index in range(3)
        ]

    def _theme_with_content(self, slug, *, responses):
        theme = factories.make_theme(slug, task=self.task)
        for _ in range(responses):
            card = factories.make_spine_card(theme=theme, user=self.user)
            prompt = card.response.prompts.first()
            shared = factories.make_phrase(
                tier=PhraseTier.SHARED,
                category=self.functional_category,
            )
            shared.source_prompts.add(prompt)
            factories.make_phrase_card(phrase=shared, user=self.user)
            subject = factories.make_phrase(tier=PhraseTier.SUBJECT)
            subject.source_prompts.add(prompt)
            factories.make_phrase_card(phrase=subject, user=self.user)
        return theme

    def _add_theme(self, slug):
        return self._theme_with_content(slug, responses=3)

    def _pages(self):
        args = [self.part.slug, self.task.slug]
        return {
            "part": reverse("study:part_detail", args=[self.part.slug]),
            "task": reverse("study:task_detail", args=args),
            "browse": reverse("study:task_browse", args=args),
            "task_stats": reverse("study:task_stats", args=args),
            "part_stats": reverse("study:part_stats", args=[self.part.slug]),
            "stats": reverse("study:stats"),
            "response": reverse("study:response_detail", args=[
                *args, self.themes[0].prompts.order_by("pk").first().pk,
            ]),
            "revisit": reverse("study:task_revisit_list", args=args),
        }

    def test_absolute_query_budgets(self):
        budgets = {
            "part": 22,
            "task": 20,
            "browse": 24,
            "task_stats": 22,
            "part_stats": 22,
            "stats": 22,
            "response": 22,
            "revisit": 12,
        }
        for key, url in self._pages().items():
            with self.subTest(page=key):
                self.assertLessEqual(self._query_count(url), budgets[key])

    def test_query_count_does_not_grow_with_more_themes(self):
        pages = self._pages()
        before = {key: self._query_count(url) for key, url in pages.items()}

        self._add_theme("theme-extra-1")
        self._add_theme("theme-extra-2")

        for key, url in pages.items():
            with self.subTest(page=key):
                self.assertEqual(self._query_count(url), before[key])

    def test_deduplicated_directory_query_count_does_not_grow_with_more_themes(self):
        url = self._pages()["browse"] + "?deduplicate=1"
        before = self._query_count(url)
        self._add_theme("deduplicated-extra-theme")
        self.assertEqual(self._query_count(url), before)

    def test_subject_lists_do_not_select_large_prompt_payloads(self):
        urls = (
            self._pages()["browse"],
            reverse(
                "study:task_search",
                args=[self.part.slug, self.task.slug],
            )
            + "?q=test",
        )
        for url in urls:
            with self.subTest(url=url):
                _response, queries = self._queries(url)
                selected_columns = "\n".join(
                    query["sql"].partition(" FROM ")[0]
                    for query in queries
                    if query["sql"].lstrip().upper().startswith("SELECT")
                )
                self.assertNotIn(
                    '"study_prompt"."model_content"',
                    selected_columns,
                )
                self.assertNotIn(
                    '"study_response"."body_html"',
                    selected_columns,
                )

    def test_query_count_does_not_grow_with_more_tasks(self):
        pages = self._pages()
        before = {key: self._query_count(url) for key, url in pages.items()}

        for slug in ("tache-4", "tache-5"):
            other = factories.make_task(self.part, slug)
            theme = factories.make_theme(f"{slug}-theme", task=other)
            factories.make_spine_card(theme=theme, user=self.user)

        for key, url in pages.items():
            with self.subTest(page=key):
                self.assertEqual(self._query_count(url), before[key])


class EePageBudgetTests(QueryBudgetTestCase):
    """Full EE pages stay flat against the complete bundled 2025 corpus."""

    @classmethod
    def setUpTestData(cls):
        command = Command()
        task_by_slug = command._import_sections(content_module.load_sections())
        months = content_module.load_ee_tache_three_months()
        theme_by_name = command._import_themes(
            [
                *content_module.ee_writing_themes(1),
                *content_module.ee_writing_themes(2),
                *content_module.ee_tache_three_themes(months),
            ],
            task_by_slug,
        )
        for tache in (1, 2):
            command._import_writing_sujets(
                content_module.load_ee_writing_categories(tache),
                task_by_slug,
                task_key=f"ee/tache-{tache}",
            )
        family_by_name = command._import_families(
            content_module.ee_tache_three_families(months)
        )
        responses = content_module.parse_ee_tache_three_responses(months)
        response_by_key = command._import_responses(
            responses,
            theme_by_name,
            family_by_name,
        )
        command._import_prompts(
            responses,
            response_by_key,
            theme_by_name,
            family_by_name,
        )
        cls.user = factories.make_user("ee-page-budgets")
        provision_user_study_data(cls.user)
        cls.tasks = {
            tache: task_by_slug[f"ee/tache-{tache}"]
            for tache in (1, 2, 3)
        }

    def setUp(self):
        self.client.force_login(self.user)

    def _pages(self):
        pages = {}
        for tache, task in self.tasks.items():
            args = [task.part.slug, task.slug]
            pages[f"t{tache}-overview"] = reverse(
                "study:task_detail",
                args=args,
            )
            pages[f"t{tache}-subjects"] = reverse(
                "study:task_browse",
                args=args,
            )
            names = FORMULATION_ROUTE_NAMES[tache]
            pages[f"t{tache}-formulations"] = reverse(names["directory"])
            pages[f"t{tache}-formulations-essentials"] = reverse(names["essentials"])
            first_theme = next(
                category
                for category in get_ee_formulations(tache).categories
                if category.kind == "theme"
            )
            pages[f"t{tache}-formulations-theme"] = reverse(
                names["theme"], args=[first_theme.slug],
            )
        return pages

    def test_full_corpus_pages_stay_within_query_budgets(self):
        budgets = {
            "t1-overview": 9,
            "t1-subjects": 9,  # Includes one request-batched bookmark lookup.
            "t1-formulations": 6,
            "t1-formulations-essentials": 6,
            "t1-formulations-theme": 6,
            "t2-overview": 9,
            "t2-subjects": 9,
            "t2-formulations": 6,
            "t2-formulations-essentials": 6,
            "t2-formulations-theme": 6,
            "t3-overview": 11,
            "t3-subjects": 6,
            "t3-formulations": 6,
            "t3-formulations-essentials": 6,
            "t3-formulations-theme": 6,
        }
        for name, url in self._pages().items():
            with self.subTest(page=name):
                self.assertLessEqual(self._query_count(url), budgets[name])

    def test_ee3_directory_and_detail_share_alias_progress_without_reading_review_cards(self):
        task = self.tasks[3]
        prompts = Prompt.objects.filter(theme__task=task).select_related("theme__task__part")
        alias = prompts.filter(is_canonical=False).first()
        canonical = prompts.get(response_id=alias.response_id, is_canonical=True)
        mark = Annotation.objects.create(
            user=self.user, task=task, kind=AnnotationKind.HIGHLIGHT, quote="Un passage.",
            source_path=prompt_detail_url(alias), source_key=f"response:{alias.content_key}:variant-0123456789abcdef",
        )
        completed = prompts.exclude(response_id=alias.response_id).first()
        WrittenResponseCompletion.objects.create(user=self.user, response_id=completed.response_id)
        expected = subject_progress_by_response(
            self.user, {canonical.response_id, completed.response_id}, summary_only=True,
        )
        directory, queries = self._queries(reverse("study:task_browse", args=["ee", task.slug]))
        self.assertLessEqual(len(queries), 7)
        for pk, progress in expected.items():
            self.assertEqual(directory.context["_progress_by_response"][pk], progress)
        for prompt in (canonical, alias, completed):
            with self.subTest(prompt=prompt.content_key):
                page, queries = self._queries(prompt_detail_url(prompt))
                self.assertEqual(page.context["subject_progress"], expected[prompt.response_id])
                self.assertLessEqual(len(queries), 11)
                self.assertFalse(any('"study_card"' in query["sql"] for query in queries))
        with CaptureQueriesContext(connection) as queries:
            restored = self.client.get(
                reverse("study:annotations_for_source"), {"source_path": prompt_detail_url(canonical)},
            )
        self.assertEqual([row["id"] for row in restored.json()["highlights"]], [mark.pk])
        self.assertLessEqual(len(queries), 5)

    def test_ee3_theme_boundary_uses_first_active_link_without_extra_queries(self):
        prompts = Prompt.objects.filter(theme__task=self.tasks[3]).select_related("theme__task__part")
        first, second = prompts.filter(number=1).order_by("theme__order", "theme__name")[:2]
        first.is_active = False
        first.save(update_fields=["is_active"])
        previous = prompts.filter(theme=first.theme, is_active=True).order_by("number").first()
        page, queries = self._queries(prompt_detail_url(second) + "?deduplicate=0")
        self.assertEqual(
            page.context["theme_navigation"]["previous"]["url"],
            prompt_detail_url(previous) + "?deduplicate=0",
        )
        self.assertLessEqual(len(queries), 10)

    def test_large_subject_directory_is_compressed_for_transfer(self):
        url = reverse(
            "study:task_browse",
            args=["ee", "tache-2"],
        )

        response = self.client.get(url, HTTP_ACCEPT_ENCODING="gzip")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        self.assertLess(len(response.content), 200_000)

    def test_subject_directories_do_not_select_full_content_payloads(self):
        for tache, task in self.tasks.items():
            with self.subTest(tache=tache):
                url = reverse(
                    "study:task_browse",
                    args=[task.part.slug, task.slug],
                )
                _response, queries = self._queries(url)
                selected_columns = "\n".join(
                    query["sql"].partition(" FROM ")[0]
                    for query in queries
                    if query["sql"].lstrip().upper().startswith("SELECT")
                )
                self.assertNotIn(
                    '"study_prompt"."model_content"',
                    selected_columns,
                )
                self.assertNotIn(
                    '"study_response"."body_html"',
                    selected_columns,
                )
                self.assertNotIn(
                    '"study_writingsujet"."versions"',
                    selected_columns,
                )

    def test_writing_progress_limits_highlights_to_the_current_task(self):
        url = reverse(
            "study:task_detail",
            args=["ee", "tache-1"],
        )

        _response, queries = self._queries(url)
        writing_annotation_queries = [
            query["sql"]
            for query in queries
            if '"study_annotation"' in query["sql"]
            and '"study_annotation"."task_id"' in query["sql"]
        ]

        self.assertEqual(len(writing_annotation_queries), 1)
        self.assertIn(
            '"study_annotation"."task_id" =',
            writing_annotation_queries[0],
        )
        self.assertIn(
            '"study_annotation"."task_id" IS NULL',
            writing_annotation_queries[0],
        )

    def test_bundled_page_content_is_parsed_once_per_process(self):
        from study.views.library import (
            _ee_subject_theme_data,
            _ee_tache_three_source_months,
            _load_task_memoires_by_key,
        )

        _ee_subject_theme_data.cache_clear()
        _ee_tache_three_source_months.cache_clear()
        _load_task_memoires_by_key.cache_clear()
        with (
            patch.object(
                content_module,
                "load_ee_subject_themes",
                wraps=content_module.load_ee_subject_themes,
            ) as load_themes,
            patch.object(
                content_module,
                "load_ee_tache_three_months",
                wraps=content_module.load_ee_tache_three_months,
            ) as load_months,
            patch.object(
                content_module,
                "load_question_banks",
                wraps=content_module.load_question_banks,
            ) as load_memories,
        ):
            for _ in range(2):
                _ee_subject_theme_data(3)
                _ee_tache_three_source_months()
                _load_task_memoires_by_key("ee", "tache-3")

        self.assertEqual(load_themes.call_count, 1)
        self.assertEqual(load_months.call_count, 1)
        self.assertEqual(load_memories.call_count, 1)


class ReviewHubEqualityTests(TestCase):
    """The batched theme rows must equal the per-theme queries they replaced."""

    def setUp(self):
        self.user = factories.make_user("review-hub")
        self.client.force_login(self.user)
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-2")
        self.now = timezone.now()
        self.themes = []
        for index in range(3):
            theme = factories.make_theme(f"hub-theme-{index}", task=self.task)
            self.themes.append(theme)
            for card_index in range(3):
                card = factories.make_spine_card(theme=theme, user=self.user)
                if card_index == 0:
                    Card.objects.filter(pk=card.pk).update(
                        state=CardState.REVIEW,
                        interval_days=40,
                        due=self.now - timezone.timedelta(days=1),
                        started_at=self.now,
                    )
                elif card_index == 1:
                    Card.objects.filter(pk=card.pk).update(
                        state=CardState.LEARNING,
                        due=self.now - timezone.timedelta(minutes=5),
                        started_at=self.now,
                    )
        # A theme with no cards at all must still be listed.
        self.empty_theme = factories.make_theme("hub-empty", task=self.task)
        self.themes.append(self.empty_theme)

    def test_theme_rows_match_the_per_theme_queries(self):
        url = reverse(
            "study:task_review_hub",
            args=[self.part.slug, self.task.slug],
        )
        response = self.client.get(url)
        rows = {
            item["theme"].pk: item for item in response.context["themes"]
        }

        self.assertEqual(
            [item["theme"].pk for item in response.context["themes"]],
            list(
                Theme.objects.filter(
                    task=self.task,
                    is_active=True,
                ).values_list("pk", flat=True)
            ),
        )
        for theme in self.themes:
            with self.subTest(theme=theme.slug):
                scope = {
                    "part": self.part.slug,
                    "task": self.task.slug,
                    "kind": "spine",
                    "theme": theme.slug,
                }
                cards = queue_module.scoped_cards(scope, user=self.user)
                expected_stats = deck_stats(cards, self.now)
                expected_counts = queue_module.queue_counts(
                    scope,
                    self.now,
                    user=self.user,
                )
                row = rows[theme.pk]
                self.assertEqual(
                    {
                        key: row["stats"][key]
                        for key in expected_stats
                        if key != "due"
                    },
                    {
                        key: value
                        for key, value in expected_stats.items()
                        if key != "due"
                    },
                )
                self.assertEqual(
                    row["counts"]["total_due"],
                    expected_counts["total_due"],
                )
                self.assertEqual(
                    row["review_url"],
                    reverse("study:task_review", args=[
                        self.part.slug,
                        self.task.slug,
                    ]) + "?kind=spine&theme=" + theme.slug,
                )

    def test_weak_and_revisit_counts_match_the_queue_summary(self):
        card = Card.objects.filter(
            user=self.user,
            card_type=CardType.SPINE,
        ).first()
        Card.objects.filter(pk=card.pk).update(
            needs_revisit=True,
            state=CardState.REVIEW,
            last_rating=Rating.AGAIN,
            revisit_added_at=self.now,
        )
        scope = {"part": self.part.slug, "task": self.task.slug}

        response = self.client.get(
            reverse(
                "study:task_review_hub",
                args=[self.part.slug, self.task.slug],
            )
        )

        self.assertEqual(
            response.context["weak_count"],
            queue_module.queue_counts(
                {**scope, "kind": "weak", "content": "spine"},
                self.now,
                user=self.user,
            )["weak_total"],
        )
        self.assertEqual(
            response.context["revisit_count"],
            queue_module.scoped_cards(
                {**scope, "kind": "revisit", "content": "spine"},
                user=self.user,
            ).count(),
        )

    def test_review_hub_keeps_one_batched_aggregate_per_scope(self):
        url = reverse(
            "study:task_review_hub",
            args=[self.part.slug, self.task.slug],
        )
        self.client.get(url)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(queries.captured_queries), 11)


class ComprehensionVocabularyDirectoryTests(TestCase):
    """The batched deck rows must equal the per-test queries they replaced."""

    def setUp(self):
        self.user = factories.make_user("comprehension-vocab")
        self.client.force_login(self.user)
        self.now = timezone.now()
        self.category = PhraseCategory.objects.create(
            slug="comprehension-mots",
            name="Compréhension · Mots",
            content_key="test-category:comprehension",
            order=1,
        )
        self.tests = [
            factories.make_comprehension_test(number=number, question_count=2)
            for number in (1, 2, 3)
        ]
        self.phrases = []
        for index, test in enumerate(self.tests):
            question = test.questions.first()
            for phrase_index in range(12):
                phrase = factories.make_phrase(
                    tier=PhraseTier.COMPREHENSION,
                    category=self.category,
                    lot_order=phrase_index,
                )
                phrase.source_questions.add(question)
                card = factories.make_phrase_card(
                    phrase=phrase,
                    user=self.user,
                )
                if phrase_index % 4 == 0:
                    Card.objects.filter(pk=card.pk).update(
                        state=CardState.REVIEW,
                        interval_days=40,
                        due=self.now - timezone.timedelta(days=1),
                        started_at=self.now,
                    )
                elif phrase_index % 4 == 1:
                    Card.objects.filter(pk=card.pk).update(
                        state=CardState.LEARNING,
                        due=self.now - timezone.timedelta(minutes=5),
                        started_at=self.now,
                        needs_revisit=True,
                    )
                self.phrases.append(phrase)
        # One entry shared by the first two tests must appear in both decks and
        # in neither of the others.
        self.shared = factories.make_phrase(
            tier=PhraseTier.COMPREHENSION,
            category=self.category,
            lot_order=99,
        )
        for test in self.tests[:2]:
            self.shared.source_questions.add(test.questions.first())
        factories.make_phrase_card(phrase=self.shared, user=self.user)
        # A shared-tier entry owns both a production and a recognition card,
        # and the revisit list counts cards rather than phrases.
        self.two_way = factories.make_phrase(
            tier=PhraseTier.SHARED,
            category=self.category,
            lot_order=98,
        )
        self.two_way.source_questions.add(self.tests[0].questions.first())
        for card_type in (
            CardType.PHRASE_PRODUCTION,
            CardType.PHRASE_RECOGNITION,
        ):
            card = factories.make_phrase_card(
                card_type=card_type,
                phrase=self.two_way,
                user=self.user,
            )
            Card.objects.filter(pk=card.pk).update(
                needs_revisit=True,
                state=CardState.REVIEW,
                due=self.now - timezone.timedelta(days=1),
            )

    def _decks(self):
        from study.views.library import _comprehension_vocabulary_decks

        tests = list(
            ComprehensionTest.objects.filter(is_active=True, is_published=True)
            .annotate(
                vocabulary_count=Count(
                    "questions__vocabulary",
                    filter=Q(
                        questions__vocabulary__is_active=True,
                        questions__vocabulary__tier=PhraseTier.COMPREHENSION,
                    ),
                    distinct=True,
                )
            )
            .filter(vocabulary_count__gt=0)
            .order_by("mode", "number")
        )
        return tests, _comprehension_vocabulary_decks(tests, self.user, self.now)

    def test_deck_rows_match_the_per_test_queries(self):
        tests, decks = self._decks()
        decks_by_test = {deck["test"].pk: deck for deck in decks}

        for test in tests:
            with self.subTest(test=test.slug):
                scope = {"kind": "vocab", "test": test.slug}
                cards = queue_module.scoped_cards(scope, user=self.user)
                expected_batches = _review_batches(scope, self.user)
                expected_counts = queue_module.queue_counts(
                    scope,
                    self.now,
                    user=self.user,
                )
                deck = decks_by_test[test.pk]
                self.assertEqual(deck["batch_count"], len(expected_batches))
                self.assertEqual(
                    deck["completed_batch_count"],
                    sum(
                        batch["status"] == "complete"
                        for batch in expected_batches
                    ),
                )
                self.assertEqual(
                    deck["progress"],
                    card_unit_progress_from_rows(
                        cards.values(
                            "id",
                            "phrase_id",
                            "state",
                            "started_at",
                            "suspended",
                        )
                    ),
                )
                self.assertEqual(deck["stats"], deck_stats(cards, self.now))
                for key, value in deck["counts"].items():
                    self.assertEqual(value, expected_counts[key], key)

    def test_shared_entries_do_not_leak_between_tests(self):
        _tests, decks = self._decks()
        decks_by_slug = {deck["test"].slug: deck for deck in decks}

        for slug in ("test-1", "test-2"):
            self.assertEqual(decks_by_slug[slug]["counts"]["scoped_total"], 13)
        self.assertEqual(decks_by_slug["test-3"]["counts"]["scoped_total"], 12)

    def test_directory_query_count_does_not_grow_with_more_tests(self):
        url = reverse("study:comprehension_vocabulary")
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        before = len(ctx.captured_queries)

        extra = factories.make_comprehension_test(number=9, question_count=2)
        question = extra.questions.first()
        for phrase_index in range(12):
            phrase = factories.make_phrase(
                tier=PhraseTier.COMPREHENSION,
                category=self.category,
                lot_order=phrase_index,
            )
            phrase.source_questions.add(question)
            factories.make_phrase_card(phrase=phrase, user=self.user)

        self.client.get(url)  # re-warm the slug -> mode cache
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(len(ctx.captured_queries), before)

    def test_directory_and_test_pages_stay_within_budget(self):
        oral = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        self.shared.source_questions.add(oral.questions.first())
        pages = {
            "directory": reverse("study:comprehension_vocabulary"),
            "test": reverse(
                "study:comprehension_test_vocabulary",
                args=["test-1"],
            ),
            "test_detail": reverse("study:comprehension_test", args=["test-1"]),
            "oral_directory": reverse("study:comprehension_oral_vocabulary"),
            "oral_test": reverse("study:comprehension_oral_test_vocabulary", args=[oral.slug]),
        }
        budgets = {"directory": 12, "test": 20, "test_detail": 12, "oral_directory": 6, "oral_test": 7}
        for key, url in pages.items():
            with self.subTest(page=key):
                self.client.get(url)
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(self.client.get(url).status_code, 200)
                self.assertLessEqual(len(ctx.captured_queries), budgets[key])


@override_settings(**{**AUDIO_SETTINGS, "FRENCH_AUDIO_GENERATION_ENABLED": True, "FRENCH_AUDIO_CHARACTER_BUDGET": 10000})
class ListeningPageBudgetTests(QueryBudgetTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = factories.make_user("listening-budget")
        short, full = [test for test in content_module.load_comprehension_tests() if test.mode == "orale"][:2]
        Command()._import_comprehension_tests([
            replace(short, questions=short.questions[:2], expected_question_count=2), full,
        ])
        cls.short = ComprehensionTest.objects.get(slug=short.slug)
        cls.full = ComprehensionTest.objects.get(slug=full.slug)

    def setUp(self):
        self.client.force_login(self.user)

    def test_overview_counts_questions_without_joining_learners_histories(self):
        other = factories.make_user("other-listening-budget")
        ComprehensionTestCompletion.objects.create(user=other, test=self.full)
        for learner in (self.user, other):
            factories.make_comprehension_attempt(user=learner, test=self.full, answered_questions=2)
            factories.make_comprehension_attempt(
                user=learner, test=self.full, status=ComprehensionAttemptStatus.COMPLETED,
            )

        response, queries = self._queries(reverse("study:comprehension_oral_overview"))
        self.assertEqual(response.status_code, 200)
        test = next(item for item in response.context["groups"][0]["tests"] if item == self.full)
        self.assertEqual(test.active_question_count, 39)
        self.assertEqual(test.active_answered_count, 2)
        self.assertFalse(test.explicitly_completed)
        self.assertLessEqual(len(queries), 6)
        for query in queries:
            self.assertNotIn('JOIN "study_comprehensionattempt"', query["sql"])
            self.assertNotIn('JOIN "study_comprehensiontestcompletion"', query["sql"])
            self.assertNotIn('"content_snapshot"', query["sql"])

    def test_unstarted_test_skips_empty_attempts_and_does_not_reload_unchanged_scripts(self):
        url = reverse("study:comprehension_oral_test", args=[self.full.slug])
        response, queries = self._queries(url)
        self.assertContains(response, 'data-co-series="download"')
        self.assertEqual(len(response.context["questions"]), 39)
        self.assertEqual(response.context["saved_sessions"], [])
        self.assertLessEqual(len(queries), 5 if connection.vendor == "postgresql" else 7)
        if connection.vendor == "postgresql":
            for row in response.context["questions"]:
                self.assertTrue({"passage_fr", "prompt_fr", "listening"} <= row["question"].get_deferred_fields())

        with self.settings(FRENCH_AUDIO_GENERATION_ENABLED=False):
            response, queries = self._queries(url)
            self.assertNotContains(response, "data-co-series")
            self.assertNotContains(response, "data-co-audio-ready")
            self.assertFalse(any("narration" in query["sql"] for query in queries))

    def test_listening_highlights_only_read_the_current_learners_visible_source(self):
        detail = reverse("study:comprehension_oral_test", args=[self.full.slug])
        source = detail + "?seances=2"
        for user, path, hidden in (
            (factories.make_user("other-listener"), source, False),
            (self.user, detail, False),
            (self.user, source, True),
        ):
            Annotation.objects.create(
                user=user, kind=AnnotationKind.HIGHLIGHT, source_path=path, hidden_on_source=hidden,
                quote="Test", start_offset=0, end_offset=4,
            )
        self.assertContains(self.client.get(source), f'data-empty-highlight-source="{source}"')
        mark = Annotation.objects.get(user=self.user, source_path=source)
        mark.hidden_on_source = False
        mark.save(update_fields=["hidden_on_source"])
        self.assertNotContains(self.client.get(source), "data-empty-highlight-source")
        response, queries = self._queries(reverse("study:annotations_for_source", query={"source_path": source}))
        self.assertEqual([item["id"] for item in response.json()["highlights"]], [mark.pk])
        self.assertLessEqual(len(queries), 3)

    def test_notebook_reads_stay_flat_from_two_to_39_questions(self):
        detail = 6 if connection.vendor == "postgresql" else 8
        budgets = {"detail": detail, "review": 5, "free": 8, "results": 11, "playlist": 6}
        counts = {}
        for test in (self.short, self.full):
            attempt = factories.make_comprehension_attempt(
                user=self.user, test=test, status=ComprehensionAttemptStatus.COMPLETED,
                answered_questions=test.expected_question_count,
            )
            pages = {
                "detail": reverse("study:comprehension_oral_test", args=[test.slug]),
                "review": reverse("study:listening_quick_review", args=[test.slug]),
                "free": reverse("study:comprehension_oral_question_study", args=[test.slug, 1]),
                "results": reverse("study:comprehension_oral_results", args=[test.slug, attempt.pk]),
                "playlist": reverse("study:co_audio_playlist", args=[test.slug]),
            }
            for name, url in pages.items():
                with self.subTest(page=name, test=test.slug):
                    count = self._query_count(url)
                    self.assertLessEqual(count, budgets[name])
                    self.assertEqual(count, counts.setdefault(name, count))

    def test_answer_reads_one_snapshot_without_rebuilding_the_player(self):
        start = self.client.post(reverse("study:comprehension_oral_start", args=[self.full.slug]))
        question = self.client.get(start.url)
        choice = question.context["choices"][0]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(start.url, {"choice": choice["id"]}, headers={"X-Requested-With": "fetch"})
        self.assertContains(response, 'class="co-feedback"')
        self.assertLessEqual(len(queries), 10)
        reads = [query["sql"] for query in queries if query["sql"].startswith("SELECT")]
        self.assertEqual(sum('"content_snapshot"' in sql for sql in reads), 1)
        self.assertFalse(any("narration" in sql for sql in reads))
        if connection.vendor == "postgresql":
            attempt = response.context["attempt"]
            self.assertIn("content_snapshot", attempt.get_deferred_fields())
            self.assertEqual([q["number"] for q in attempt.question_page if "choices" in q], [1])

    def test_history_pages_are_bounded_and_do_not_determine_the_active_or_latest_attempt(self):
        self.client.post(reverse("study:comprehension_oral_start", args=[self.full.slug]))
        active = self.full.attempts.get()
        now = timezone.now()
        history = ComprehensionAttempt.objects.bulk_create([
            ComprehensionAttempt(
                user=self.user, test=self.full, status=ComprehensionAttemptStatus.COMPLETED,
                started_at=now, completed_at=now, score=38 if i == 0 else 10, total_questions=39,
                is_simulation=simulation, counts_for_progress=not simulation,
            )
            for simulation in (False, True) for i in range(17)
        ])
        short = self.full.attempts.create(
            user=self.user, status=ComprehensionAttemptStatus.COMPLETED, score=1, total_questions=1,
        )
        detail = reverse("study:comprehension_oral_test", args=[self.full.slug], query={"seances": 2})
        setup = reverse("study:listening_simulation", query={"test": self.full.slug, "seances": 2})
        for url, sessions in ((detail, [active, *history[:17], short]), (setup, history[17:])):
            with self.subTest(url=url):
                response, queries = self._queries(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["saved_sessions_page"].paginator.count, len(sessions))
                self.assertEqual(
                    [row["id"] for row in response.context["saved_sessions"]],
                    [attempt.pk for attempt in sessions[::-1][8:16]],
                )
                self.assertTrue(any("LIMIT 8 OFFSET 8" in query["sql"] for query in queries))
                test = response.context["test"]
                if url == detail:
                    self.assertEqual(test.active_attempt, active)
                    self.assertEqual(test.latest_attempt, short)
                    self.assertNotIn(history[0], test.user_attempts)
                    if connection.vendor == "postgresql":
                        self.assertIn("content_snapshot", test.active_attempt.get_deferred_fields())
                self.assertLessEqual(len(test.user_attempts), 2)


class ComprehensionTestDetailScopeTests(TestCase):
    """The detail page loads only the test it renders."""

    def setUp(self):
        self.user = factories.make_user("test-detail")
        self.client.force_login(self.user)
        self.tests = [
            factories.make_comprehension_test(number=number, question_count=2)
            for number in (1, 2, 3)
        ]
        self.archived = factories.make_comprehension_test(
            number=4,
            question_count=2,
        )
        factories.make_comprehension_attempt(
            user=self.user,
            test=self.archived,
        )
        ComprehensionTest.objects.filter(pk=self.archived.pk).update(
            is_active=False,
        )

    def test_detail_query_count_does_not_grow_with_more_tests(self):
        url = reverse("study:comprehension_test", args=["test-1"])
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        before = len(ctx.captured_queries)

        for number in (5, 6, 7, 8):
            factories.make_comprehension_test(
                number=number,
                question_count=2,
            )

        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(len(ctx.captured_queries), before)

    def test_archived_test_with_activity_is_still_reachable(self):
        response = self.client.get(
            reverse("study:comprehension_test", args=[self.archived.slug])
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["test"].has_activity)
        self.assertEqual(response.context["questions"], [])

    def test_marker_counts_match_the_unscoped_pass(self):
        from study.views.comprehension import _comprehension_test_cards

        question = self.tests[0].questions.first()
        self.client.post(
            reverse(
                "study:comprehension_question_study_toggle",
                args=[self.tests[0].slug, question.number],
            ),
            {"marked": "1"},
        )

        scoped = _comprehension_test_cards(
            self.user,
            mode=ComprehensionMode.ECRITE,
            slug=self.tests[0].slug,
        )
        unscoped = [
            test
            for test in _comprehension_test_cards(
                self.user,
                mode=ComprehensionMode.ECRITE,
            )
            if test.slug == self.tests[0].slug
        ]

        self.assertEqual(len(scoped), 1)
        self.assertEqual(
            scoped[0].study_marked_count,
            unscoped[0].study_marked_count,
        )
        self.assertEqual(
            scoped[0].active_question_count,
            unscoped[0].active_question_count,
        )
        self.assertEqual(
            scoped[0].explicitly_completed,
            unscoped[0].explicitly_completed,
        )
        self.assertEqual(scoped[0].is_accessible, unscoped[0].is_accessible)


class StatsAggregateEqualityTests(TestCase):
    """Stats replaced several loops with aggregates; the numbers must match."""

    def setUp(self):
        self.user = factories.make_user("stats-equality")
        self.client.force_login(self.user)
        self.now = timezone.now()
        self.today = timezone.localtime(self.now).date()
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-3")
        self.themes = []
        for index in range(3):
            theme = factories.make_theme(f"stats-theme-{index}", task=self.task)
            self.themes.append(theme)
            for card_index in range(4):
                card = factories.make_spine_card(theme=theme, user=self.user)
                Card.objects.filter(pk=card.pk).update(
                    state=CardState.REVIEW,
                    interval_days=40 if card_index else 3,
                    due=self.now + timezone.timedelta(days=card_index - 1),
                    started_at=self.now,
                    last_rating=Rating.GOOD,
                )
                ReviewLog.objects.create(
                    user=self.user,
                    card_id=card.pk,
                    rating=Rating.GOOD if card_index else Rating.AGAIN,
                    state_before=CardState.REVIEW,
                    state_after=CardState.REVIEW,
                    interval_before=40,
                    interval_after=41,
                    ease_before=2.5,
                    ease_after=2.5,
                    reviewed_at=self.now - timezone.timedelta(days=card_index),
                    elapsed_ms=4200,
                )
        Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            body="note",
            created_at=self.now - timezone.timedelta(days=2),
        )
        PersonalResponse.objects.create(
            user=self.user,
            response=Response.objects.first(),
            reformulation="Ma reformulation.",
        )
        MemoryQuestionProgress.objects.create(
            user=self.user,
            memory_number=1,
            question_key="memoire-1:q1",
        )

    def test_forecast_matches_the_per_day_counts(self):
        response = self.client.get(reverse("study:stats"))

        expected = legacy_forecast(
            Card.objects.current_content().filter(
                user=self.user,
                suspended=False,
            ),
            self.today,
        )
        self.assertEqual(response.context["forecast"], expected)
        self.assertEqual(
            response.context["forecast_total"],
            sum(item["count"] for item in expected),
        )

    def test_theme_rows_match_the_per_theme_deck_stats(self):
        response = self.client.get(reverse("study:stats"))
        rows = {item["theme"].pk: item["stats"] for item in response.context["themes"]}

        for theme in self.themes:
            with self.subTest(theme=theme.slug):
                self.assertEqual(
                    rows[theme.pk],
                    deck_stats(
                        Card.objects.active().filter(
                            user=self.user,
                            card_type=CardType.SPINE,
                            response__theme=theme,
                        ),
                        self.now,
                    ),
                )

    def test_weak_counts_match_the_queue_summary(self):
        response = self.client.get(reverse("study:stats"))

        for key, content in (
            ("expression_weak_count", "spine"),
            ("vocabulary_weak_count", "vocabulary"),
        ):
            with self.subTest(key=key):
                self.assertEqual(
                    response.context[key],
                    queue_module.queue_counts(
                        {"kind": "weak", "content": content},
                        self.now,
                        user=self.user,
                    )["weak_total"],
                )

    def test_activity_breakdown_matches_the_per_source_counts(self):
        response = self.client.get(reverse("study:stats"))
        breakdown = {
            item["key"]: item["count"] for item in response.context["breakdown"]
        }

        self.assertEqual(
            breakdown["reviews"],
            ReviewLog.objects.filter(user=self.user).count(),
        )
        self.assertEqual(
            breakdown["notes"],
            Annotation.objects.filter(user=self.user).count(),
        )
        self.assertEqual(
            breakdown["responses"],
            PersonalResponse.objects.filter(user=self.user).count(),
        )
        self.assertEqual(
            breakdown["memories"],
            MemoryQuestionProgress.objects.filter(user=self.user).count(),
        )
        self.assertEqual(
            response.context["total_reviews"],
            ReviewLog.objects.filter(user=self.user).count(),
        )
        self.assertEqual(
            response.context["activity_today"],
            response.context["daily"][-1]["count"],
        )
        self.assertEqual(
            response.context["activity_30_days"],
            sum(item["count"] for item in response.context["daily"]),
        )

    def test_scope_filter_counts_match_the_per_task_counts(self):
        other = factories.make_task(self.part, "tache-2")
        theme = factories.make_theme("stats-other-theme", task=other)
        factories.make_spine_card(theme=theme, user=self.user)
        active = Card.objects.active().filter(
            user=self.user,
            card_type=CardType.SPINE,
        )

        response = self.client.get(
            reverse("study:part_stats", args=[self.part.slug])
        )

        counts = {
            item["slug"]: item["count"]
            for item in response.context["filter_parts"]
        }
        self.assertEqual(
            counts[self.part.slug],
            active.filter(response__theme__task__part=self.part).count(),
        )
        task_counts = {
            item["slug"]: item["count"]
            for item in response.context["active_part_tasks"]
        }
        for task in Task.objects.filter(part=self.part, is_active=True):
            with self.subTest(task=task.slug):
                self.assertEqual(
                    task_counts[task.slug],
                    active.filter(response__theme__task=task).count(),
                )


class DashboardBudgetTests(QueryBudgetTestCase):
    """The home page must stay flat as content grows."""

    def setUp(self):
        self.user = factories.make_user("dashboard-budget")
        self.client.force_login(self.user)
        self.part = factories.make_part("eo")
        for slug in ("tache-2", "tache-3"):
            task = factories.make_task(self.part, slug)
            theme = factories.make_theme(f"{slug}-dash", task=task)
            factories.make_spine_card(theme=theme, user=self.user)

    def test_dashboard_and_hub_budgets(self):
        self.assertLessEqual(
            self._query_count(reverse("study:dashboard")),
            26,
        )
        self.assertLessEqual(
            self._query_count(reverse("study:expression")),
            20,
        )

    def test_dashboard_query_count_does_not_grow_with_more_tasks(self):
        pages = [reverse("study:dashboard"), reverse("study:expression")]
        before = {url: self._query_count(url) for url in pages}

        other = factories.make_part("ee")
        for slug in ("tache-4", "tache-5"):
            task = factories.make_task(other, slug)
            theme = factories.make_theme(f"{slug}-extra", task=task)
            factories.make_spine_card(theme=theme, user=self.user)

        for url in pages:
            with self.subTest(url=url):
                self.assertEqual(self._query_count(url), before[url])

    def test_summary_progress_matches_full_subject_statuses(self):
        response = Response.objects.filter(
            theme__task__part=self.part,
        ).first()
        phrase = factories.make_phrase(tier=PhraseTier.SUBJECT)
        phrase.source_prompts.add(response.prompts.first())
        factories.make_phrase_card(
            phrase=phrase,
            user=self.user,
            started_at=timezone.now(),
        )
        response_ids = set(
            Response.objects.filter(
                theme__task__part=self.part,
            ).values_list("pk", flat=True)
        )

        detailed = subject_progress_by_response(self.user, response_ids)
        lightweight = subject_progress_by_response(
            self.user,
            response_ids,
            summary_only=True,
        )

        self.assertEqual(
            {
                response_id: (
                    progress.status,
                    progress.explicitly_completed,
                )
                for response_id, progress in lightweight.items()
            },
            {
                response_id: (
                    progress.status,
                    progress.explicitly_completed,
                )
                for response_id, progress in detailed.items()
            },
        )
        self.assertTrue(
            lightweight[response.pk].vocabulary_activity_started
        )

        with CaptureQueriesContext(connection) as queries:
            subject_progress_by_response(
                self.user,
                response_ids,
                summary_only=True,
            )
        activity_queries = [
            query["sql"]
            for query in queries.captured_queries
            if '"study_phrase_source_prompts"' in query["sql"]
            and 'AS "phrase__source_prompts__response_id"' in query["sql"]
        ]
        self.assertEqual(len(activity_queries), 1)
        self.assertNotIn("COUNT(DISTINCT", activity_queries[0])
        self.assertNotIn("GROUP BY", activity_queries[0])

    def test_summary_progress_excludes_retired_vocabulary_activity(self):
        ee = factories.make_part("ee")
        task = factories.make_task(ee, "tache-1")
        theme = factories.make_theme("retired-vocabulary", task=task)
        response = factories.make_response(theme=theme)
        phrase = factories.make_phrase(tier=PhraseTier.SUBJECT)
        phrase.source_prompts.add(response.prompts.first())
        factories.make_phrase_card(
            phrase=phrase,
            user=self.user,
            started_at=timezone.now(),
        )

        detailed = subject_progress_by_response(self.user, {response.pk})
        lightweight = subject_progress_by_response(
            self.user,
            {response.pk},
            summary_only=True,
        )

        self.assertFalse(
            detailed[response.pk].vocabulary_activity_started
        )
        self.assertEqual(
            lightweight[response.pk].status,
            detailed[response.pk].status,
        )


class BoundedResultTests(TestCase):
    """Small searches avoid a second exact-count query."""

    def test_exact_count_runs_only_after_the_page_overflows(self):
        task = factories.make_task(
            factories.make_part("eo"),
            "bounded-search",
        )
        theme = factories.make_theme("bounded-search-theme", task=task)
        for _ in range(3):
            factories.make_response(theme=theme)

        queryset = Response.objects.filter(theme=theme).order_by("pk")
        with self.assertNumQueries(1):
            rows, total = _limited_results(queryset, 12)
        self.assertEqual(len(rows), 3)
        self.assertEqual(total, 3)

        for _ in range(12):
            factories.make_response(theme=theme)

        with self.assertNumQueries(2):
            rows, total = _limited_results(queryset, 12)
        self.assertEqual(len(rows), 12)
        self.assertEqual(total, 15)


class ComprehensionHistoryVolumeTests(QueryBudgetTestCase):
    """History summaries never transfer every attempt's pinned JSON."""

    def setUp(self):
        self.user = factories.make_user("history-volume")
        self.client.force_login(self.user)
        self.test = factories.make_comprehension_test(
            number=1,
            question_count=2,
        )
        for index in range(20):
            attempt = factories.make_comprehension_attempt(
                user=self.user,
                test=self.test,
                status=ComprehensionAttemptStatus.COMPLETED,
                answered_questions=(index % 2) + 1,
            )
            attempt.content_snapshot = {
                "questions": [],
                "padding": "x" * 20_000,
            }
            attempt.save(update_fields=["content_snapshot"])

    def _assert_attempt_snapshots_not_selected(self, url):
        self.client.get(url)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        attempt_selects = [
            query["sql"]
            for query in queries.captured_queries
            if 'FROM "study_comprehensionattempt"' in query["sql"]
            and query["sql"].lstrip().upper().startswith("SELECT")
        ]
        self.assertTrue(attempt_selects)
        self.assertTrue(
            all('"content_snapshot"' not in sql for sql in attempt_selects)
        )

    def test_hub_only_checks_test_availability_without_loading_history(self):
        response, queries = self._queries(reverse("study:comprehension_hub"))
        self.assertEqual(response.status_code, 200)
        for query in queries:
            for table in ("attempt", "answer", "question", "testcompletion"):
                self.assertNotIn(f'"study_comprehension{table}"', query["sql"])

    def test_test_detail_defers_attempt_snapshots(self):
        self._assert_attempt_snapshots_not_selected(
            reverse("study:comprehension_test", args=[self.test.slug])
        )


class ProvisioningPayloadTests(TestCase):
    """Login provisioning reads catalogue identifiers, not full content."""

    def test_catalogue_scans_select_only_identifiers(self):
        user = factories.make_user("provisioning-payload")
        factories.make_response()
        factories.make_phrase()

        with CaptureQueriesContext(connection) as queries:
            provision_user_study_data(user)

        response_selects = [
            query["sql"]
            for query in queries.captured_queries
            if 'FROM "study_response"' in query["sql"]
            and query["sql"].lstrip().upper().startswith("SELECT")
        ]
        phrase_selects = [
            query["sql"]
            for query in queries.captured_queries
            if 'FROM "study_phrase"' in query["sql"]
            and query["sql"].lstrip().upper().startswith("SELECT")
        ]
        self.assertTrue(response_selects)
        self.assertTrue(phrase_selects)
        self.assertTrue(
            all('"body"' not in sql for sql in response_selects)
        )
        self.assertTrue(
            all('"expression"' not in sql for sql in phrase_selects)
        )

    def test_matching_content_revision_skips_catalogue_rescan(self):
        ContentImportState.objects.create(
            key="bundled",
            fingerprint="revision-a",
        )
        user = factories.make_user("revision-provisioning")
        response = factories.make_response()
        provision_user_study_data(user)

        with CaptureQueriesContext(connection) as queries:
            provision_user_study_data(user)

        sql = "\n".join(
            query["sql"] for query in queries.captured_queries
        )
        self.assertNotIn('FROM "study_response"', sql)
        self.assertNotIn('FROM "study_phrase"', sql)
        self.assertNotIn('FROM "study_card"', sql)

        added_response = factories.make_response(theme=response.theme)
        ContentImportState.objects.filter(pk="bundled").update(
            fingerprint="revision-b",
        )
        provision_user_study_data(user)

        self.assertTrue(
            Card.objects.filter(
                user=user,
                card_type=CardType.SPINE,
                response=added_response,
            ).exists()
        )

        forced_response = factories.make_response(theme=response.theme)
        provision_user_study_data(user, force=True)
        self.assertTrue(
            Card.objects.filter(
                user=user,
                card_type=CardType.SPINE,
                response=forced_response,
            ).exists()
        )


class DistinctCountTests(TestCase):
    """The cheap distinct count must equal the wide DISTINCT it replaced."""

    def setUp(self):
        self.user = factories.make_user("distinct-count")
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-3")
        theme = factories.make_theme("distinct-theme", task=self.task)
        self.phrase = factories.make_phrase(tier=PhraseTier.SHARED)
        for _ in range(3):
            response = factories.make_response(theme=theme)
            self.phrase.source_prompts.add(response.prompts.first())

    def test_matches_distinct_count(self):
        qs = Phrase.objects.filter(
            is_active=True,
            source_prompts__theme__task=self.task,
        )

        self.assertEqual(_distinct_count(qs), qs.distinct().count())
        self.assertEqual(_distinct_count(qs), 1)


class CategoryPhraseCountTests(TestCase):
    """Grouped category counts must equal the per-category counts."""

    def setUp(self):
        self.user = factories.make_user("category-counts")
        self.client.force_login(self.user)
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-1")
        theme = factories.make_theme("category-theme", task=self.task)
        self.categories = [
            PhraseCategory.objects.create(
                slug=slug,
                name=name,
                content_key=f"test-category:{slug}",
                order=index,
            )
            for index, (slug, name) in enumerate(
                (
                    ("cat-structurer", "Structurer et prendre position"),
                    ("cat-nuancer", "Nuancer et comparer"),
                    ("cat-autre", "Autre catégorie"),
                )
            )
        ]
        for index, category in enumerate(self.categories):
            for _ in range(index + 2):
                response = factories.make_response(theme=theme)
                phrase = factories.make_phrase(
                    tier=PhraseTier.SHARED,
                    category=category,
                )
                phrase.source_prompts.add(response.prompts.first())
                factories.make_phrase_card(phrase=phrase, user=self.user)

    def test_category_counts_match_the_per_category_counts(self):
        response = self.client.get(
            reverse(
                "study:task_phrases",
                args=[self.part.slug, self.task.slug],
            )
        )

        all_phrases = Phrase.objects.filter(
            is_active=True,
            tier=PhraseTier.SHARED,
            source_prompts__theme__task=self.task,
        ).distinct()
        for category in response.context["categories"]:
            with self.subTest(category=category.slug):
                self.assertEqual(
                    category.phrase_count,
                    all_phrases.filter(category=category).count(),
                )

    def test_category_page_lots_match_the_scoped_lots(self):
        category = self.categories[1]
        url = reverse(
            "study:task_vocabulary_category",
            args=[self.part.slug, self.task.slug, category.slug],
        )

        response = self.client.get(url)

        expected = _review_batches(
            {
                "kind": "phrase",
                "part": self.part.slug,
                "task": self.task.slug,
                "category": category.slug,
            },
            self.user,
        )
        self.assertEqual(
            [batch["review_url"] for batch in response.context["review_batches"]],
            [batch["review_url"] for batch in expected],
        )
        self.assertEqual(
            [batch["status"] for batch in response.context["review_batches"]],
            [batch["status"] for batch in expected],
        )

    def test_category_pages_do_not_grow_with_more_categories(self):
        url = reverse(
            "study:task_phrases",
            args=[self.part.slug, self.task.slug],
        )
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        before = len(ctx.captured_queries)

        theme = Theme.objects.get(slug="category-theme")
        for index in range(3):
            category = PhraseCategory.objects.create(
                slug=f"extra-{index}",
                name=f"Extra {index}",
                content_key=f"test-category:extra-{index}",
                order=10 + index,
            )
            response = factories.make_response(theme=theme)
            phrase = factories.make_phrase(
                tier=PhraseTier.SHARED,
                category=category,
            )
            phrase.source_prompts.add(response.prompts.first())

        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(len(ctx.captured_queries), before)

    def test_category_page_does_not_query_each_phrase_source(self):
        category = self.categories[1]
        url = reverse(
            "study:task_vocabulary_category",
            args=[self.part.slug, self.task.slug, category.slug],
        )
        questions = list(
            factories.make_comprehension_test(
                number=41,
                question_count=12,
            ).questions.all()
        )
        phrases = list(
            Phrase.objects.filter(category=category).order_by("pk")
        )
        for phrase, question in zip(
            phrases,
            questions[: len(phrases)],
            strict=True,
        ):
            phrase.source_questions.add(question)

        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        before = len(ctx.captured_queries)

        theme = Theme.objects.get(slug="category-theme")
        for question in questions[len(phrases) :]:
            response = factories.make_response(theme=theme)
            phrase = factories.make_phrase(
                tier=PhraseTier.SHARED,
                category=category,
            )
            phrase.source_prompts.add(response.prompts.first())
            phrase.source_questions.add(question)
            factories.make_phrase_card(phrase=phrase, user=self.user)

        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(len(ctx.captured_queries), before)
        self.assertLessEqual(before, 18)


class RevisitListBudgetTests(QueryBudgetTestCase):
    """The revisit list resolves every row's link in a fixed query set."""

    def setUp(self):
        self.user = factories.make_user("revisit-budget")
        self.client.force_login(self.user)
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-3")
        self.theme = factories.make_theme("revisit-theme", task=self.task)
        self._mark(3)

    def _mark(self, count):
        for _ in range(count):
            card = factories.make_spine_card(theme=self.theme, user=self.user)
            Card.objects.filter(pk=card.pk).update(
                needs_revisit=True,
                revisit_added_at=timezone.now(),
            )

    def test_query_count_does_not_grow_with_more_rows(self):
        url = reverse("study:revisit_list")
        before = self._query_count(url)

        self._mark(5)

        self.assertEqual(self._query_count(url), before)
        self.assertLessEqual(before, 12)

    def test_rows_keep_their_titles_and_links(self):
        response = self.client.get(reverse("study:revisit_list"))
        rows = [
            item
            for group in response.context["revisit_groups"]
            for item in group["items"]
        ]

        self.assertEqual(len(rows), 3)
        for item in rows:
            canonical = item["card"].response.canonical_prompt
            self.assertEqual(item["title"], canonical.text)
            self.assertEqual(
                item["url"],
                reverse(
                    "study:response_detail",
                    args=[self.part.slug, self.task.slug, canonical.pk],
                ),
            )


class ResponseDetailLotTests(TestCase):
    """A sujet with no related phrases must not scan the phrase deck."""

    def setUp(self):
        self.user = factories.make_user("response-detail")
        self.client.force_login(self.user)
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-3")
        self.theme = factories.make_theme("detail-theme", task=self.task)
        self.card = factories.make_spine_card(theme=self.theme, user=self.user)
        self.prompt = self.card.response.prompts.first()

    def _url(self):
        return reverse(
            "study:response_detail",
            args=[self.part.slug, self.task.slug, self.prompt.pk],
        )

    def test_empty_related_phrases_produce_no_lots(self):
        response = self.client.get(self._url())

        self.assertEqual(response.context["phrase_batches"], [])
        self.assertEqual(list(response.context["related_phrases"]), [])
        self.assertEqual(
            response.context["phrase_batches"],
            _review_batches(
                {
                    "part": self.part.slug,
                    "task": self.task.slug,
                    "kind": "phrase",
                    "response": str(self.card.response_id),
                },
                self.user,
            ),
        )

    def test_related_phrases_still_produce_the_same_lots(self):
        phrase = factories.make_phrase(tier=PhraseTier.SHARED)
        phrase.source_prompts.add(self.prompt)
        factories.make_phrase_card(phrase=phrase, user=self.user)

        response = self.client.get(self._url())

        expected = _review_batches(
            {
                "part": self.part.slug,
                "task": self.task.slug,
                "kind": "phrase",
                "response": str(self.card.response_id),
            },
            self.user,
        )
        self.assertEqual(len(response.context["phrase_batches"]), len(expected))
        self.assertEqual(
            [batch["status"] for batch in response.context["phrase_batches"]],
            [batch["status"] for batch in expected],
        )

    def test_page_stays_within_budget(self):
        url = self._url()
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertLessEqual(len(ctx.captured_queries), 22)


class SubjectProgressHighlightTests(TestCase):
    """Highlight resolution keeps its result and skips work when it can't match."""

    def setUp(self):
        self.user = factories.make_user("subject-progress")
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-3")
        self.theme = factories.make_theme("highlight-theme", task=self.task)
        self.card = factories.make_spine_card(theme=self.theme, user=self.user)
        self.response = self.card.response

    def test_no_highlights_skips_the_resolution_queries(self):
        with CaptureQueriesContext(connection) as ctx:
            progress = subject_progress_by_response(
                self.user,
                {self.response.pk},
            )

        self.assertFalse(progress[self.response.pk].has_highlight)
        self.assertEqual(len(ctx.captured_queries), 3)

    def test_a_highlight_still_marks_the_subject_as_started(self):
        Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.HIGHLIGHT,
            quote="extrait",
            source_key=f"response:{self.response.content_key}",
            source_path="/expression/orale/tache-3/sujets/1/",
            start_offset=0,
            end_offset=7,
        )

        progress = subject_progress_by_response(self.user, {self.response.pk})

        self.assertTrue(progress[self.response.pk].has_highlight)
        self.assertEqual(progress[self.response.pk].status, "active")
