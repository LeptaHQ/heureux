"""View tests: review flow, undo, revisit, health, PWA, smoke."""

from __future__ import annotations

import json
import re
import threading
from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.test import (
    Client,
    RequestFactory,
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
    tag,
)
from django.urls import NoReverseMatch, Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.html import escape

from config import urls as config_urls
from study.catalogue import loader as content_module
from study.review import queue as queue_module
from study.review import scheduling as srs
from study import views as study_views
from study.accounts.services import provision_user_study_data
from study.catalogue.loader import load_sections
from study.management.commands.import_content import Command
from study.middleware import HealthCheckMiddleware
from study.expression.eo.history import variant_annotation_key
from study.models import (
    Annotation,
    AnnotationKind,
    Card,
    CardState,
    CardType,
    ComprehensionAttemptStatus,
    ComprehensionMode,
    MemoryQuestionProgress,
    PersonalResponse,
    PhraseCategory,
    PhraseTier,
    Prompt,
    Rating,
    Response,
    ReviewLog,
    ReviewSession,
    Settings,
    SubjectRetry,
    WrittenResponseCompletion,
)
from study.expression.personalization import effective_response
from study.navigation.routing import (
    prompt_detail_url,
    response_detail_url,
    subject_group_url,
    subject_selection_url,
    theme_detail_url,
)
from study.notes.anchors import ee_tache_three_position_blocks

from . import factories
from .vocabulary_assertions import assert_vocabulary_lot_tables

review_views = import_module("study.views.review")

# Structural hooks every flashcard deck template shares with the Notes deck.
FLASHCARD_DECK_HOOKS = (
    "data-flashcard-deck",
    "data-flashcard-card",
    "data-flashcard-front",
    "data-flashcard-back",
    "data-flashcard-controls",
    "data-flashcard-flip",
    "data-flashcard-progress",
    "data-flashcard-progress-bar",
    "data-flashcard-face-label",
    'data-flashcard-order="front"',
    'data-flashcard-order="back"',
    "flashcard-deck__toolbar",
    "flashcard-deck__progress-track",
    "flashcard-deck__card-meta",
    "flashcard-deck__face",
    "flashcard-deck__controls",
    "flashcard-deck__control--previous",
    "flashcard-deck__control--flip",
    "flashcard-deck__control--next",
    "flashcard-deck__keyboard-hint",
    'aria-keyshortcuts="ArrowLeft"',
    'aria-keyshortcuts="Space Enter"',
    'aria-live="polite"',
)


class HealthTests(TestCase):
    def test_healthz_ok(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    @override_settings(ALLOWED_HOSTS=["heureux.onrender.com"])
    def test_healthz_survives_unknown_host(self):
        # Render's internal probe hits the service with an unpredictable Host
        # (often a private IP) over plain HTTP. The health check must still be
        # 200 rather than a DisallowedHost 400, or the deploy never goes live.
        r = self.client.get("/healthz", HTTP_HOST="10.222.26.203")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    @override_settings(ALLOWED_HOSTS=["heureux.onrender.com"])
    def test_healthz_never_opens_a_database_connection(self):
        # The probe runs continuously; a serverless Postgres (Neon) counts any
        # connection as activity, so touching the DB here would keep the compute
        # endpoint awake forever. Patch the real connection entry point rather
        # than counting SQL — opening a connection logs no queries at all.
        with patch.object(
            BaseDatabaseWrapper,
            "ensure_connection",
            autospec=True,
        ) as ensure_connection:
            r = self.client.get("/healthz", HTTP_HOST="10.222.26.203")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")
        ensure_connection.assert_not_called()

    def test_healthz_url_view_never_opens_a_database_connection(self):
        # The URLconf fallback (used when HealthCheckMiddleware is absent) must
        # be just as DB-free as the middleware.
        request = RequestFactory().get("/healthz")
        with patch.object(
            BaseDatabaseWrapper,
            "ensure_connection",
            autospec=True,
        ) as ensure_connection:
            response = config_urls.healthz(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["status"], "ok")
        ensure_connection.assert_not_called()

    def test_healthz_is_answered_before_any_other_middleware(self):
        middleware = HealthCheckMiddleware(
            lambda request: self.fail("downstream middleware must not run")
        )
        response = middleware(RequestFactory().get("/healthz"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["status"], "ok")

    @override_settings(ALLOWED_HOSTS=["heureux.onrender.com"])
    def test_other_paths_still_validate_host(self):
        # Host validation must stay active for real traffic — only /healthz is
        # exempt, so an unknown Host on any other path is still rejected.
        r = self.client.get("/", HTTP_HOST="attacker.example")
        self.assertEqual(r.status_code, 400)


class PWATests(TestCase):
    def test_manifest(self):
        r = self.client.get("/manifest.webmanifest")
        self.assertEqual(r.status_code, 200)
        manifest = r.json()
        self.assertEqual(manifest["name"], "Heureux")
        self.assertEqual(manifest["start_url"], "/")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["orientation"], "any")

    def test_service_worker(self):
        r = self.client.get("/sw.js")
        self.assertEqual(r.status_code, 200)
        body = r.content.decode()
        self.assertRegex(body, r'var CACHE = "heureux-v\d+"')
        for asset in (
            "study/css/app.css",
            "study/js/expression/memory-progress.js",
            "study/js/theme-init.js",
            "study/js/app.js",
            "study/js/notes/selection-toolbar.js",
            "study/js/notes/annotations.js",
            "study/js/expression/subject-progress.js",
            "study/js/expression/subject-retry.js",
            "study/js/comprehension/comprehension-progress.js",
            "study/icons/ui-icons.svg",
        ):
            self.assertRegex(body, re.escape(asset) + r"\?v=\d+")
        self.assertIn("SKIP_WAITING", body)
        self.assertIn("no-store", r["Cache-Control"])
        self.assertEqual(r["Service-Worker-Allowed"], "/")

    def test_service_worker_precache_matches_the_page_asset_versions(self):
        """The offline shell must never pin stale ?v= numbers."""

        def versions(path):
            return dict(
                re.findall(r"static '([^']+)' %\}\?v=(\d+)", path.read_text())
            )

        templates = settings.BASE_DIR / "templates"
        study_templates = settings.BASE_DIR / "study" / "templates" / "study"
        page = versions(templates / "base.html")
        page.update(versions(study_templates / "shared/partials/app_stylesheet.html"))
        page.update(versions(study_templates / "expression/question_bank.html"))
        shell = versions(templates / "sw.js")
        for path in (templates / "offline.html", study_templates / "offline/library.html"):
            self.assertLessEqual(versions(path).items(), shell.items())
        mismatched = {
            asset: (version, page[asset])
            for asset, version in shell.items()
            if asset in page and version != page[asset]
        }
        self.assertEqual(mismatched, {})
        stylesheet = "study/css/app.css?v=" + shell["study/css/app.css"]
        theme_init = "study/js/theme-init.js?v=" + shell["study/js/theme-init.js"]
        pages = [self.client.get(reverse("study:login")), self.client.get(reverse("offline"))]
        self.client.force_login(factories.make_user("shell-assets"))
        pages.append(self.client.get(reverse("study:dashboard")))
        for response in pages:
            html = response.content.decode()
            self.assertLess(html.index(theme_init), html.index(stylesheet))

    def test_progress_scripts_are_loaded_only_by_relevant_pages(self):
        template_root = settings.BASE_DIR / "study" / "templates" / "study"
        base = (settings.BASE_DIR / "templates" / "base.html").read_text()
        self.assertNotIn("subject-progress.js", base)
        self.assertNotIn("comprehension-progress.js", base)

        subject_pages = (
            "expression/browse.html",
            "expression/task_subjects.html",
            "expression/family_detail.html",
            "expression/response_detail.html",
            "search/search.html",
            "expression/eo/tache_2/tache_two_subject_batch.html",
            "expression/eo/tache_2/tache_two_subject_detail.html",
            "expression/theme_detail.html",
            "expression/ee/writing_sujet_detail.html",
        )
        for path in subject_pages:
            with self.subTest(path=path):
                self.assertIn(
                    "partials/subject_progress_script.html",
                    (template_root / path).read_text(),
                )

        comprehension_pages = (
            "comprehension/comprehension_group.html",
            "comprehension/co/base.html",
            "comprehension/comprehension_results.html",
            "comprehension/comprehension_study_list.html",
        )
        for path in comprehension_pages:
            with self.subTest(path=path):
                self.assertIn(
                    "partials/comprehension_progress_script.html",
                    (template_root / path).read_text(),
                )

    def test_security_headers_block_inline_scripts_and_sensitive_capabilities(self):
        response = self.client.get(reverse("study:login"))

        policy = response["Content-Security-Policy"]
        self.assertIn("script-src 'self'", policy)
        self.assertNotIn("'unsafe-inline'", policy.split("script-src", 1)[1].split(";", 1)[0])
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertIn("camera=()", response["Permissions-Policy"])
        self.assertIn("clipboard-read=(self)", response["Permissions-Policy"])

    def test_offline_page(self):
        self.assertEqual(self.client.get("/offline/").status_code, 200)

    def test_offline_downloads_are_private_and_only_the_neutral_shell_is_public(self):
        sujet = factories.make_writing_sujet()
        library = reverse("study:offline_library")
        device = reverse("study:offline_device")
        theme = reverse("study:offline_theme", args=["ee", "tache-1", sujet.category])
        test = reverse("study:offline_test", args=[factories.make_comprehension_test().slug])
        for url in (library, device, theme, test):
            self.assertRedirects(self.client.get(url), reverse("study:login") + "?next=" + url)

        self.client.force_login(factories.make_user("offline-reader"))
        for url in (library, device, theme, test):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn("private", response["Cache-Control"])
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(self.client.post(url).status_code, 405)
        self.assertContains(self.client.get(library), theme)
        self.assertContains(self.client.get(library), test)
        self.assertNotContains(self.client.get(reverse("offline")), test)
        device_input = self.client.get(device).json()["input"]
        self.assertNotContains(self.client.get(library), device_input)
        self.assertNotContains(self.client.get(reverse("offline")), device_input)
        self.client.force_login(factories.make_user("another-reader"))
        self.assertNotEqual(self.client.get(device).json()["input"], device_input)
        self.assertNotContains(self.client.get(reverse("offline")), "data-reader-account")
        for directive in ("media-src 'self' blob:", "img-src 'self' blob:"):
            for url in (library, reverse("offline")):
                self.assertIn(directive, self.client.get(url)["Content-Security-Policy"])
            self.assertNotIn(directive, self.client.get("/")["Content-Security-Policy"])
        sujet.is_active = False
        sujet.save(update_fields=["is_active"])
        self.assertEqual(self.client.get(theme).status_code, 404)

    def test_offline_tests_exclude_drafts_retired_questions_and_the_learners_live_exam(self):
        self.client.force_login(factories.make_user("offline-listener"))
        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        draft = factories.make_comprehension_test(is_published=False)
        test.questions.filter(number=2).update(is_active=False)
        library = reverse("study:offline_library")
        url = reverse("study:offline_test", args=[test.slug])
        unpublished = reverse("study:offline_test", args=[draft.slug])
        self.assertNotContains(self.client.get(library), unpublished)
        self.assertEqual(self.client.get(unpublished).status_code, 404)
        pack = self.client.get(url, {"audio": "1"}).json()
        self.assertEqual([item["number"] for item in pack["items"]], [1, 3])
        self.assertEqual(pack["tracks"], [])
        self.assertFalse(test.attempts.exists())

        self.client.post(reverse("study:comprehension_oral_start", args=[test.slug]), {"action": "simulation"})
        self.assertNotContains(self.client.get(library), url)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(factories.make_user("other-listener"))
        self.assertContains(self.client.get(library), url)
        self.assertEqual(self.client.get(url).status_code, 200)


class SmokeTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("smoke")
        self.client.force_login(self.user)
        factories.make_content()

    def test_core_pages_render(self):
        names = [
            "study:dashboard",
            "study:comprehension_hub",
            "study:comprehension_overview",
            "study:comprehension_oral_overview",
            "study:expression",
            "study:notes_overview",
            "study:stats",
            "study:review",
            "study:search",
            "study:settings",
            "study:revisit_list",
        ]
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)

    def test_content_icons_render_from_the_svg_sprite(self):
        prompt = Prompt.objects.select_related("theme__task__part").first()
        part = prompt.theme.task.part
        task = prompt.theme.task

        response = self.client.get(
            reverse("study:part_detail", args=[part.slug])
        )

        for icon in (part.icon, task.icon):
            self.assertRegex(response.content.decode(), rf"ui-icons\.svg\?v=\d+#icon-{re.escape(icon)}\"")
        self.assertNotContains(response, "emoji")

    def test_legacy_vocabulary_hubs_redirect_to_local_owners(self):
        prompt = Prompt.objects.select_related("theme__task__part").first()
        phrase = factories.make_phrase(tier="shared")
        phrase.source_prompts.add(prompt)

        self.assertRedirects(
            self.client.get(reverse("study:vocabulary")),
            reverse("study:dashboard"),
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get(
                reverse(
                    "study:part_vocabulary",
                    args=[prompt.theme.task.part.slug],
                )
            ),
            reverse(
                "study:part_detail",
                args=[prompt.theme.task.part.slug],
            ),
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get(
                reverse(
                    "study:vocabulary_category",
                    args=[phrase.category.slug],
                )
            ),
            reverse("study:dashboard"),
            fetch_redirect_response=False,
        )

    def test_expression_vocabulary_is_owned_by_the_task_overview(self):
        prompt = Prompt.objects.select_related("theme__task__part").first()
        subject_phrase = factories.make_phrase(tier="subject")
        subject_phrase.source_prompts.add(prompt)
        factories.make_phrase_card(phrase=subject_phrase, user=self.user)

        directory_url = reverse(
            "study:part_vocabulary",
            args=[prompt.theme.task.part.slug],
        )
        task_vocabulary_url = reverse(
            "study:task_phrases",
            args=[prompt.theme.task.part.slug, prompt.theme.task.slug],
        )
        task_detail_url = reverse(
            "study:task_detail",
            args=[prompt.theme.task.part.slug, prompt.theme.task.slug],
        )

        directory = self.client.get(directory_url)
        task_detail = self.client.get(task_detail_url)

        self.assertRedirects(
            directory,
            reverse(
                "study:part_detail",
                args=[prompt.theme.task.part.slug],
            ),
            fetch_redirect_response=False,
        )
        self.assertNotContains(
            task_detail,
            f'href="{task_vocabulary_url}"',
        )
        self.assertNotContains(task_detail, "Vocabulaire")

        task_vocabulary = self.client.get(task_vocabulary_url)
        self.assertEqual(task_vocabulary.status_code, 404)
        theme_vocabulary_url = reverse(
            "study:task_vocabulary_theme",
            args=[
                prompt.theme.task.part.slug,
                prompt.theme.task.slug,
                prompt.theme.slug,
            ],
        )
        theme_vocabulary = self.client.get(theme_vocabulary_url)
        self.assertEqual(theme_vocabulary.status_code, 404)
        subject = self.client.get(prompt_detail_url(prompt))
        self.assertContains(subject, prompt.text)
        self.assertNotContains(subject, subject_phrase.expression)

    def test_written_comprehension_card_opens_only_test_decks(self):
        test = factories.make_comprehension_test(
            number=1,
            question_count=1,
        )
        phrase = factories.make_phrase(tier="comprehension")
        phrase.source_questions.add(test.questions.get(number=1))
        factories.make_phrase_card(phrase=phrase, user=self.user)

        written_overview = self.client.get(
            reverse("study:comprehension_overview")
        )
        oral_overview = self.client.get(
            reverse("study:comprehension_oral_overview")
        )
        self.assertContains(
            written_overview,
            reverse("study:comprehension_vocabulary"),
        )
        self.assertNotContains(
            oral_overview,
            reverse("study:comprehension_oral_vocabulary"),
        )

        response = self.client.get(
            reverse("study:comprehension_vocabulary"),
        )
        self.assertTrue(response.context["comprehension_directory"])
        self.assertContains(response, "Vocabulaire des tests")
        self.assertContains(response, test.title)
        self.assertNotContains(response, 'id="expression-vocabulary"')

        detail = self.client.get(
            reverse(
                "study:comprehension_test_vocabulary",
                args=[test.slug],
            )
        )
        self.assertContains(
            detail,
            'data-recall-controls="vocabulary-recall-catalog"',
            count=1,
        )
        self.assertContains(detail, 'data-recall-cell="french"', count=1)
        self.assertContains(detail, 'data-recall-cell="meaning"', count=1)

    def test_comprehension_vocabulary_details_use_the_flashcard_standard(self):
        cases = (
            (
                "study:comprehension_test_vocabulary",
                "study:comprehension_vocabulary",
                ComprehensionMode.ECRITE,
                1,
            ),
            (
                "study:comprehension_oral_test_vocabulary",
                "study:comprehension_oral_vocabulary",
                ComprehensionMode.ORALE,
                2,
            ),
        )
        for detail_name, directory_name, mode, number in cases:
            with self.subTest(mode=mode):
                test = factories.make_comprehension_test(
                    number=number,
                    question_count=2,
                    mode=mode,
                )
                questions = list(test.questions.order_by("number"))
                phrases = []
                for index in range(12):
                    phrase = factories.make_phrase(
                        tier="comprehension",
                        lot_order=index + 1,
                    )
                    phrase.source_questions.add(questions[index % len(questions)])
                    factories.make_phrase_card(
                        phrase=phrase,
                        user=self.user,
                    )
                    phrases.append(phrase)

                detail = self.client.get(reverse(detail_name, args=[test.slug]))
                assert_vocabulary_lot_tables(
                    self, reverse(detail_name, args=[test.slug]),
                    {"kind": "vocab", "test": test.slug}, "grouped",
                )

                self.assertTemplateUsed(detail, "study/review/partials/review_batches.html")
                self.assertContains(detail, "batch-card--compact", count=2)
                for hook in FLASHCARD_DECK_HOOKS:
                    with self.subTest(hook=hook):
                        self.assertContains(detail, hook)
                self.assertContains(detail, "data-comprehension-vocabulary-deck")
                self.assertContains(
                    detail,
                    "data-comprehension-vocabulary-phrase",
                    count=len(phrases),
                )
                self.assertContains(
                    detail,
                    "comprehension-vocabulary-flashcard__front",
                    count=len(phrases),
                )
                self.assertContains(
                    detail,
                    "comprehension-vocabulary-flashcard__back",
                    count=len(phrases),
                )
                self.assertContains(
                    detail,
                    "comprehension-vocabulary-flashcard-controls",
                )
                self.assertContains(
                    detail,
                    "comprehension-vocabulary-flashcard-hint",
                )
                self.assertContains(
                    detail,
                    "js/vocabulary/comprehension-vocabulary-deck.js",
                )
                # Every entry stays in the page exactly once, and the table
                # view keeps its columns and contextual links.
                for phrase in phrases:
                    self.assertContains(
                        detail,
                        f'id="phrase-{phrase.phrase_id}"',
                        count=1,
                    )
                    self.assertContains(
                        detail,
                        f'lang="fr">{phrase.expression}</span>',
                        count=1,
                    )
                    self.assertContains(detail, phrase.english_cue, count=1)
                    self.assertContains(
                        detail,
                        phrase.example_html,
                        count=1,
                    )
                self.assertContains(
                    detail,
                    'data-collection-view="adaptive"',
                )
                self.assertContains(detail, "collection-table--phrases")
                self.assertContains(detail, "Exemple en contexte")
                self.assertContains(
                    detail,
                    'data-recall-controls="vocabulary-recall-catalog"',
                    count=1,
                )
                self.assertContains(
                    detail,
                    'data-recall-cell="french"',
                    count=len(phrases),
                )
                self.assertContains(
                    detail,
                    'data-recall-cell="meaning"',
                    count=len(phrases),
                )
                # Review lots and the mixed review action stay available.
                self.assertContains(detail, "Pratiquer le lot")
                self.assertContains(detail, "Mélanger les 50 cartes")
                self.assertContains(detail, "review-batches")
                for question in questions:
                    self.assertContains(
                        detail,
                        f"Q{question.number}",
                    )

                directory = self.client.get(reverse(directory_name))

                self.assertNotContains(
                    directory,
                    "data-comprehension-vocabulary-deck",
                )
                self.assertNotContains(directory, "data-flashcard-deck")
                self.assertNotContains(
                    directory,
                    "js/vocabulary/comprehension-vocabulary-deck.js",
                )
                self.assertContains(directory, test.title)

    def test_removed_legacy_paths_return_404(self):
        legacy_paths = (
            "/browse/",
            "/phrases/",
            "/search/",
            "/stats/",
            "/review/",
            "/revisit/",
            "/response/1/",
            "/theme/culture/",
            "/family/opinion/",
            "/eo/",
            "/ee/",
            "/ce/",
            "/co/",
            "/expression/eo/",
            "/expression/ee/",
            "/comprehension/ce/",
            "/comprehension/co/",
            "/comprehension/ecrite/groupes/1/",
            "/comprehension/orale/groupes/1/",
            "/login/",
        )
        for path in legacy_paths:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_legacy_query_scopes_are_rejected(self):
        legacy_urls = (
            reverse("study:vocabulary") + "?part=eo&task=tache-3",
            reverse("study:notes_overview") + "?part=eo&task=tache-3",
            reverse("study:search") + "?part=eo&task=tache-3",
            reverse("study:stats") + "?part=eo&task=tache-3",
            reverse("study:review") + "?part=eo&task=tache-3",
            (
                reverse("study:vocabulary")
                + "?domain=comprehension&mode=ce"
            ),
        )
        for url in legacy_urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_authenticated_pages_include_selection_translation_controls(self):
        response = self.client.get(reverse("study:dashboard"))

        self.assertContains(response, "Translate to English")
        self.assertContains(response, "data-copy-selection")
        self.assertContains(response, "data-read-selection")
        self.assertContains(response, "data-translate-note-only-selection")
        self.assertContains(response, 'aria-label="Translate and add to Notes without highlighting"')
        self.assertContains(response, ">Translate + save</span>")
        self.assertContains(response, "data-translate-note-selection")
        self.assertContains(response, 'aria-label="Translate, add to Notes and highlight"')
        self.assertContains(response, ">Translate + save + highlight</span>")
        self.assertNotContains(response, "DeepL + note")
        self.assertContains(response, "data-note-selection")
        self.assertContains(response, "data-highlight-selection")
        self.assertContains(response, 'aria-keyshortcuts="C"')
        self.assertContains(response, 'aria-keyshortcuts="R"')
        self.assertContains(response, 'aria-keyshortcuts="S"')
        self.assertContains(response, 'aria-keyshortcuts="T"')
        self.assertContains(response, 'aria-keyshortcuts="D"')
        self.assertContains(response, "S: translate and add to Notes without highlighting.")
        self.assertContains(response, 'aria-keyshortcuts="N"')
        self.assertContains(response, 'aria-keyshortcuts="H"')
        self.assertContains(
            response,
            'class="selection-translate__shortcut"',
            count=7,
        )
        rendered = response.content.decode()
        self.assertLess(
            rendered.index("data-read-selection"),
            rendered.index("data-translate-note-only-selection"),
        )
        self.assertLess(
            rendered.index("data-translate-note-only-selection"),
            rendered.index("data-translate-selection"),
        )
        self.assertLess(
            rendered.index("data-translate-selection"),
            rendered.index("data-translate-note-selection"),
        )
        self.assertLess(
            rendered.index("data-translate-note-selection"),
            rendered.index("data-note-selection"),
        )
        self.assertContains(response, "panel-action--save")
        self.assertContains(response, 'data-icon="note-highlight"', count=2)
        self.assertContains(response, "data-note-save-close")
        self.assertContains(response, "data-note-save-only")
        self.assertContains(response, "Enregistrer sans surligner")
        self.assertContains(response, "Enregistrer et surligner")
        self.assertContains(response, "data-note-paste-close")
        self.assertContains(response, "Coller et fermer")
        self.assertLess(
            response.content.decode().index("data-note-save-close"),
            response.content.decode().index("data-note-paste-close"),
        )
        self.assertContains(response, "data-translation-note")
        self.assertContains(response, "data-translation-note-only")
        self.assertContains(response, "Add to note and highlight")
        self.assertContains(response, "Add to note without highlighting")
        self.assertNotContains(response, "data-note-save>")
        self.assertNotContains(response, "data-note-undo")
        self.assertNotContains(response, "data-note-view")
        self.assertContains(response, "data-translation-close", count=2)
        self.assertContains(response, 'id="translation-panel"')
        self.assertContains(response, 'id="selection-note-panel"')
        self.assertContains(response, "study/js/notes/selection-toolbar.js")
        self.assertContains(response, "study/js/notes/annotations.js")
        self.assertContains(response, 'rel="noopener noreferrer"')

    def test_primary_navigation_marks_each_personal_area_current(self):
        destinations = (
            ("study:dashboard", "study:dashboard"),
            ("study:comprehension_hub", "study:comprehension_hub"),
            ("study:expression", "study:expression"),
            ("study:simulation", "study:simulation"),
            ("study:notes_overview", "study:notes_overview"),
        )

        for page_name, navigation_name in destinations:
            with self.subTest(page=page_name):
                response = self.client.get(reverse(page_name))
                self.assertContains(
                    response,
                    f'href="{reverse(navigation_name)}" '
                    'class="nav__primary-link is-active" '
                    'aria-current="page"',
                )
                self.assertEqual(
                    response.content.decode().count(
                        'class="nav__primary-link is-active"'
                    ),
                    1,
                )

        stats = self.client.get(reverse("study:stats"))
        self.assertContains(stats, 'class="nav__more is-active"')
        self.assertContains(stats, f'href="{reverse("study:stats")}" class="is-active" aria-current="page"')
        self.assertNotContains(stats, 'class="nav__primary-link is-active"')

    def test_simulation_tracks_link_to_available_studios_or_subjects(self):
        oral, written = (reverse("study:simulation_track", args=[part]) for part in ("eo", "ee"))
        hub = self.client.get(reverse("study:simulation"))
        for track in (oral, written):
            self.assertContains(hub, f'href="{track}"')
        hub_markup = hub.content.decode()
        self.assertLess(hub_markup.index('id="sim-title-ee"'), hub_markup.index('id="sim-title-eo"'))

        for number in (1, 2, 3):
            factories.make_task(factories.make_part("eo"), f"tache-{number}")
        writing = factories.make_task(factories.make_part("ee"), "tache-1")
        factories.make_task(writing.part, "tache-2", available=False)
        factories.make_task(writing.part, "tache-3")
        page = self.client.get(oral)
        self.assertContains(page, f'href="{reverse("study:eo2_topic_picker")}"')
        self.assertContains(page, f'href="{reverse("study:eo3_topic_picker")}"')
        for old in ("study:eo_tache_one_interview", "study:eo_tache_two_interaction"):
            self.assertNotContains(page, f'href="{reverse(old)}"')
        overview = self.client.get(reverse("study:task_detail", args=["eo", "tache-2"]))
        self.assertNotContains(overview, f'href="{reverse("study:eo_tache_two_interaction")}"')
        self.assertNotContains(overview, ">Interaction</a>")
        with self.settings(GEMINI_API_KEY="test-only", ADMIN_PIN="test-pin"):
            for name, topic in (("study:eo_tache_two_live", "Choisir un atelier photo"),
                                ("study:eo_tache_three_live", "Découvrir une ville")):
                studio = self.client.get(reverse(name))
                self.assertEqual(studio.context["active_nav_area"], "simulation")
                self.assertContains(studio, f'<title>Simulation · {studio.context["task"].short_label} · {topic} · Heureux</title>')
        page = self.client.get(written)
        self.assertEqual(page.context["active_nav_area"], "simulation")
        self.assertContains(page, "60–120 mots")
        self.assertContains(page, f'href="{reverse("study:ee1_subject_picker")}"')
        self.assertNotContains(page, f'href="{reverse("study:ee2_subject_picker")}"')
        self.assertContains(page, f'href="{reverse("study:ee3_subject_picker")}"')

    def test_hierarchy_pages_render(self):
        self.assertEqual(
            self.client.get(reverse("study:part_detail", args=["eo"])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                reverse("study:task_detail", args=["eo", "tache-3"])
            ).status_code,
            200,
        )
        nested_names = [
            "study:task_browse",
            "study:task_revisit_list",
        ]
        for name in nested_names:
            with self.subTest(name=name):
                response = self.client.get(
                    reverse(name, args=["eo", "tache-3"])
                )
                self.assertEqual(response.status_code, 200)

        scoped_pages = (
            "study:task_stats",
            "study:task_search",
            "study:task_notes",
        )
        for name in scoped_pages:
            with self.subTest(name=name):
                response = self.client.get(
                    reverse(name, args=["eo", "tache-3"])
                )
                self.assertEqual(response.status_code, 200)

        self.assertEqual(self.client.get(reverse(
            "study:task_phrases", args=["eo", "tache-3"],
        )).status_code, 404)
        family = self.user.study_cards.filter(
            response__isnull=False
        ).first().response.family
        response = self.client.get(
            f"/expression/orale/tache-3/familles/{family.slug}/"
        )
        self.assertEqual(response.status_code, 404)

    def test_expression_hub_groups_content_by_part_and_task(self):
        written = factories.make_part("ee", available=False)
        written.name = "Expression écrite"
        written.save(update_fields=["name"])
        factories.make_task(written, "ecrit", available=False)
        response = self.client.get(reverse("study:expression"))

        self.assertContains(response, "<strong>Orale</strong>", html=True)
        self.assertContains(response, "<strong>Écrite</strong>", html=True)
        self.assertNotContains(response, "<strong>Expression orale</strong>")
        self.assertNotContains(response, "<strong>Expression écrite</strong>")
        self.assertContains(response, "À venir")
        self.assertContains(
            response,
            reverse("study:part_detail", args=["eo"]),
        )
        self.assertIsNone(response.context["content_task"])

    def test_written_expression_opens_three_task_section_cards(self):
        task_map = Command()._import_sections(load_sections())

        hub = self.client.get(reverse("study:expression"))
        written = self.client.get(reverse("study:part_detail", args=["ee"]))

        self.assertEqual(task_map["eo/tache-3"].part.slug, "eo")
        self.assertEqual(task_map["ee/tache-3"].part.slug, "ee")
        self.assertContains(
            hub,
            reverse("study:part_detail", args=["ee"]),
        )
        self.assertEqual(written.status_code, 200)
        self.assertContains(written, "Tâche 1")
        self.assertContains(written, "Tâche 2")
        self.assertContains(written, "Tâche 3")
        for subtitle in (
            "Rédiger un message clair",
            "Raconter et expliquer une expérience",
            "Comparer des points de vue et argumenter",
        ):
            self.assertContains(
                written,
                f"<span>{subtitle}</span>",
                html=True,
            )
        self.assertNotContains(written, "À venir")
        self.assertNotContains(written, "Contenu en préparation")
        self.assertContains(written, "home-destination__arrow", count=3)

    def test_part_page_marks_unavailable_tasks_as_in_preparation(self):
        part = factories.make_part("ee")
        factories.make_task(part, "tache-1")
        soon = factories.make_task(part, "tache-2", available=False)
        soon.subtitle = "Exprimer un avis"
        soon.save(update_fields=["subtitle"])

        response = self.client.get(
            reverse("study:part_detail", args=[part.slug])
        )

        self.assertContains(response, "home-destination--soon", count=1)
        self.assertContains(
            response,
            "<span>Exprimer un avis</span>",
            html=True,
        )
        self.assertContains(response, '<span class="badge-soon">À venir</span>', count=1, html=True)
        self.assertContains(response, "home-destination__arrow", count=1)

    def test_review_deck_uses_the_shared_flashcard_standard(self):
        response = self.client.get(reverse("study:review"))

        for hook in FLASHCARD_DECK_HOOKS:
            with self.subTest(hook=hook):
                self.assertContains(response, hook)
        # Review keeps its own semantics inside the shared hierarchy.
        self.assertContains(response, 'id="previous-card"')
        self.assertContains(response, 'id="current-card"')
        self.assertContains(response, 'id="forward-locked"')
        self.assertContains(response, 'data-action="revisit"')
        self.assertContains(response, 'data-action="correct"')
        self.assertContains(response, 'id="grades"')
        self.assertContains(response, 'id="done-zone"')
        self.assertContains(response, "Carte pr\u00e9c\u00e9dente \u00b7 consultation uniquement")
        self.assertContains(response, 'class="review__top flashcard-deck__toolbar"')
        self.assertContains(response, ">Session<")

    def test_dashboard_presents_five_direct_area_cards(self):
        response = self.client.get(reverse("study:dashboard"))

        self.assertContains(response, '<h1>Que veux', count=1)
        self.assertContains(response, 'class="home-destination ', count=5)
        destinations = (
            ("learn", "Apprendre", "study:learn"),
            ("comprehension", "Compr\u00e9hension", "study:comprehension_hub"),
            ("expression", "Expression", "study:expression"),
            ("notes", "Notes", "study:notes_overview"),
            ("simulation", "Simulation", "study:simulation"),
        )
        for key, label, route in destinations:
            with self.subTest(destination=key):
                self.assertContains(
                    response,
                    f'data-home-destination="{key}" '
                    f'href="{reverse(route)}"',
                )
                self.assertContains(response, f"<strong>{label}</strong>", html=True)
        for removed_surface in (
            "home-today",
            "home-queue",
            "home-skills",
            "home-spotlight",
            "data-home-skill",
        ):
            self.assertNotContains(response, removed_surface)

    def test_comprehension_hub_is_the_parent_of_written_and_oral_paths(self):
        written = factories.make_comprehension_test()
        factories.make_comprehension_attempt(user=self.user, test=written, answered_questions=1)
        factories.make_comprehension_test(
            mode="orale",
            question_count=2,
        )

        response = self.client.get(reverse("study:comprehension_hub"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1>Compréhension</h1>", html=True)
        self.assertNotContains(response, 'aria-label="Fil d’Ariane"')
        self.assertContains(response, "Choisir un parcours")
        self.assertTemplateUsed(response, "study/shared/partials/destination_link.html", count=2)
        self.assertContains(response, "home-destination__arrow", count=2)
        self.assertContains(response, ">Écrite</strong>")
        self.assertContains(response, ">Orale</strong>")
        self.assertContains(
            response,
            reverse("study:comprehension_overview"),
        )
        self.assertContains(
            response,
            reverse("study:comprehension_oral_overview"),
        )
        self.assertNotContains(response, "area-hero__metrics")
        self.assertNotContains(response, "progress-status")
        self.assertNotContains(response, "1/3 répondues")
        self.assertNotContains(response, "Parcours en préparation")
        self.assertContains(
            response,
            f'href="{reverse("study:comprehension_hub")}" '
            'class="nav__primary-link is-active"',
        )

    def test_primary_navigation_opens_canonical_areas(self):
        response = self.client.get(
            reverse("study:task_detail", args=["eo", "tache-3"])
        )

        for name in (
            "study:dashboard",
            "study:learn",
            "study:comprehension_hub",
            "study:expression",
            "study:simulation",
            "study:notes_overview",
            "study:stats",
        ):
            self.assertContains(response, f'href="{reverse(name)}"')

    def test_task_hub_uses_navigation_without_duplicate_modules(self):
        response = self.client.get(
            reverse("study:task_detail", args=["eo", "tache-3"])
        )
        subjects_url = reverse("study:task_browse", args=["eo", "tache-3"])
        vocabulary_url = reverse(
            "study:task_phrases",
            args=["eo", "tache-3"],
        )
        self.assertContains(response, f'href="{subjects_url}">Sujets</a>')
        self.assertNotContains(
            response,
            f'href="{vocabulary_url}">Vocabulaire</a>',
        )
        self.assertNotContains(response, "Pratiquer les réponses")
        self.assertNotContains(response, 'class="task-modules"')
        self.assertNotContains(response, 'data-task-choice="vocabulary"')
        self.assertContains(response, 'data-task-choice="subjects"', count=1)
        self.assertNotContains(response, 'class="task-deep-links"')
        self.assertContains(
            response,
            'class="nav__primary-link',
            count=6,
        )
        for label in (
            "Accueil",
            "Apprendre",
            "Compréhension",
            "Expression",
            "Notes",
            "Simulation",
        ):
            self.assertContains(
                response,
                f'<span class="nav__item-label">{label}</span>',
            )
        self.assertContains(
            response,
            'class="nav__group nav__group--learn" role="group" '
            'aria-label="Parcours d’apprentissage"',
        )
        self.assertContains(
            response,
            'class="nav__group nav__group--tools" role="group" '
            'aria-label="Outils personnels"',
        )
        self.assertContains(response, 'class="nav__item-icon"', count=6)
        self.assertNotContains(response, 'class="footer__inner"')

    def test_global_pages_do_not_false_highlight_task_navigation(self):
        response = self.client.get(reverse("study:expression"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(
            response,
            'class="nav__task is-active"',
        )

    def test_hierarchy_uses_expression_paths(self):
        url = reverse("study:task_detail", args=["eo", "tache-3"])
        self.assertEqual(url, "/expression/orale/tache-3/")

    def test_all_skill_routes_use_readable_paths(self):
        self.assertEqual(
            reverse("study:comprehension_overview"),
            "/comprehension/ecrite/",
        )
        self.assertEqual(
            reverse(
                "study:comprehension_question_study",
                args=["test-1", 2],
            ),
            "/comprehension/ecrite/tests/test-1/questions/2/",
        )
        self.assertEqual(
            reverse("study:comprehension_oral_overview"),
            "/comprehension/orale/",
        )
        self.assertEqual(
            reverse(
                "study:comprehension_oral_question_study",
                args=["co-test-1", 2],
            ),
            "/comprehension/orale/tests/co-test-1/questions/2/",
        )
        self.assertEqual(
            reverse("study:part_detail", args=["ee"]),
            "/expression/ecrite/",
        )
        self.assertEqual(
            reverse("study:task_detail", args=["eo", "tache-3"]),
            "/expression/orale/tache-3/",
        )

    def test_public_tools_use_the_exact_canonical_hierarchy(self):
        routes = {
            reverse("study:vocabulary"): "/vocabulaire/",
            reverse("study:notes_overview"): "/notes/",
            reverse("study:general_notes"): "/notes/generales/",
            reverse("study:search"): "/recherche/",
            reverse("study:stats"): "/progression/",
            reverse("study:review"): "/revision/",
            reverse(
                "study:task_browse",
                args=["eo", "tache-3"],
            ): "/expression/orale/tache-3/sujets/",
            reverse(
                "study:task_phrases",
                args=["eo", "tache-3"],
            ): "/expression/orale/tache-3/vocabulaire/",
            reverse(
                "study:task_vocabulary_theme",
                args=["eo", "tache-3", "culture"],
            ): "/expression/orale/tache-3/vocabulaire/themes/culture/",
            reverse(
                "study:task_notes",
                args=["eo", "tache-3"],
            ): "/expression/orale/tache-3/notes/",
            reverse(
                "study:task_search",
                args=["eo", "tache-3"],
            ): "/expression/orale/tache-3/recherche/",
            reverse(
                "study:task_stats",
                args=["eo", "tache-3"],
            ): "/expression/orale/tache-3/progression/",
            reverse(
                "study:task_review",
                args=["eo", "tache-3"],
            ): "/expression/orale/tache-3/revision/cartes/",
            reverse("study:login"): "/compte/connexion/",
            reverse("study:settings"): "/compte/parametres/",
        }
        for actual, expected in routes.items():
            with self.subTest(route=expected):
                self.assertEqual(actual, expected)

    def test_noncanonical_skill_paths_are_not_available(self):
        for path in (
            "/comprehension-ecrite/",
            "/comprehension-orale/",
            "/expression/ecrit/",
            "/eo/",
            "/ee/",
            "/ce/",
            "/co/",
            "/expression/eo/",
            "/expression/ee/",
            "/comprehension/ce/",
            "/comprehension/co/",
            "/notes/orale/tache-3/",
            "/epreuve/orale/tache-3/",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)


class EeTacheThreePageTests(TestCase):
    def test_position_outline_preserves_connectors_and_full_answer_text(self):
        text = (
            "Pour ma part, je suis favorable à cette mesure. "
            "Tout d’abord, elle répond à un besoin concret. "
            "Par exemple, un élève pressé peut gagner du temps. "
            "De plus, elle peut soutenir les projets scolaires. "
            "Par exemple, les recettes peuvent financer des livres. "
            "En conclusion, cette mesure est utile si elle reste encadrée."
        )

        blocks = ee_tache_three_position_blocks(text)

        self.assertEqual(
            [block["label"] for block in blocks],
            [
                "Position",
                "Argument 1",
                "Argument 2",
                "Conclusion",
            ],
        )
        self.assertEqual(" ".join(block["text"] for block in blocks), text)
        self.assertEqual(
            [block["text"].split(",", 1)[0] for block in blocks],
            ["Pour ma part", "Tout d’abord", "De plus", "En conclusion"],
        )
        self.assertEqual(
            sum(block["text"].count("Par exemple,") for block in blocks),
            2,
        )

    def test_position_outline_accepts_one_example_for_two_developed_arguments(self):
        text = (
            "Pour ma part, voici mon avis. "
            "Tout d’abord, voici un argument. "
            "Par exemple, voici un cas concret. "
            "De plus, voici un second argument développé par sa conséquence. "
            "En conclusion, voici mon bilan."
        )
        blocks = ee_tache_three_position_blocks(text)
        self.assertEqual(len(blocks), 4)
        self.assertEqual(" ".join(block["text"] for block in blocks), text)
        self.assertEqual(
            sum(block["text"].count("Par exemple,") for block in blocks),
            1,
        )

    @classmethod
    def setUpTestData(cls):
        command = Command()
        cls.months = content_module.load_ee_tache_three_months()
        task_by_slug = command._import_sections(load_sections())
        theme_by_name = command._import_themes(
            content_module.ee_tache_three_themes(cls.months),
            task_by_slug,
        )
        family_by_name = command._import_families(
            content_module.ee_tache_three_families(cls.months)
        )
        responses = content_module.parse_ee_tache_three_responses(cls.months)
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
        cls.task = task_by_slug["ee/tache-3"]
        cls.user = factories.make_user("ee-tache-three-pages")
        provision_user_study_data(cls.user)

    def setUp(self):
        self.client.force_login(self.user)

    def _task_url(self, name):
        return reverse(name, args=[self.task.part.slug, self.task.slug])

    def _first_prompt(self):
        return Prompt.objects.select_related(
            "theme",
            "family",
        ).get(content_key=self.months[0].combinaisons[0].content_key)

    def test_written_response_navigation_deduplicates_within_the_month(self):
        first = self._first_prompt()
        prompts = list(
            Prompt.objects.filter(theme=first.theme, is_active=True).order_by("number", "pk")
        )
        alias = prompts[-1]
        self.assertNotEqual(alias.pk, first.pk)
        alias.response = first.response
        alias.save(update_fields=["response"])
        representatives = {}
        for prompt in prompts:
            representatives.setdefault(prompt.response_id, prompt)
        selected = list(representatives.values())
        index = list(representatives).index(first.response_id)
        page = self.client.get(prompt_detail_url(alias))
        self.assertEqual(page.context["selected_prompt"], alias)
        self.assertEqual(page.context["prompt_position"], index + 1)
        self.assertEqual(page.context["prompt_total"], len(selected))
        self.assertEqual(
            page.context["next_prompt"],
            selected[index + 1] if index + 1 < len(selected) else None,
        )
        all_page = self.client.get(prompt_detail_url(alias), {"deduplicate": "0"})
        self.assertEqual(all_page.context["prompt_position"], len(prompts))
        self.assertEqual(all_page.context["prompt_total"], len(prompts))
        self.assertEqual(all_page.context["previous_prompt"], prompts[-2])
        self.assertIsNone(all_page.context["next_prompt"])
        self.assertContains(
            all_page, f'href="{prompt_detail_url(prompts[-2])}?deduplicate=0"', count=2,
        )

    def test_copy_packet_contains_only_the_effective_written_response(self):
        prompt = self._first_prompt()
        for personal in (False, True):
            with self.subTest(personal=personal):
                if personal:
                    PersonalResponse.objects.create(
                        user=self.user,
                        response=prompt.response,
                        reformulation="Mon titre",
                        position="Ma synthèse.\nDeuxième ligne.",
                        position_claire="Mon avis <personnel>.",
                    )
                page = self.client.get(prompt_detail_url(prompt))
                self.assertEqual(page.status_code, 200)
                effective = page.context["response_content"]
                expected = "\n\n".join(
                    (effective.reformulation, effective.position, effective.position_claire)
                )
                self.assertEqual(page.context["ee_response_copy_text"], expected)
                payload = re.search(
                    r'<script id="ee-tache-three-response-content" type="application/json">(.*?)</script>',
                    page.content.decode(),
                    re.DOTALL,
                )
                self.assertIsNotNone(payload)
                self.assertEqual(json.loads(payload.group(1)), expected)
                self.assertContains(
                    page,
                    'data-prompt-copy-source="ee-tache-three-response-content"',
                    count=1,
                )
                self.assertNotIn("Document 1", expected)
                self.assertNotIn("Copier la réponse", expected)

    def test_saving_the_unchanged_ee3_answer_keeps_the_model_online_and_offline(self):
        prompt = self._first_prompt()
        url = reverse("study:edit_response", args=["ee", self.task.slug, prompt.pk])
        saved = self.client.post(url, {
            name: getattr(prompt.response, name).replace("\n", "\r\n")
            for name in ("reformulation", "position", "position_claire")
        })
        detail_url = prompt_detail_url(prompt)
        self.assertRedirects(saved, detail_url)
        self.assertFalse(PersonalResponse.objects.filter(user=self.user).exists())
        self.assertContains(self.client.get(detail_url), "Réponse modèle")
        pack = self.client.get(reverse("study:offline_theme", args=["ee", self.task.slug, prompt.theme.slug])).json()
        item = next(item for item in pack["items"] if item["url"] == detail_url)
        self.assertIn("Réponse modèle", item["html"])

    def test_written_response_can_be_personalized_from_its_edit_button(self):
        prompt = self._first_prompt()
        detail_url = prompt_detail_url(prompt)
        edit_url = reverse(
            "study:edit_response",
            args=[self.task.part.slug, self.task.slug, prompt.pk],
        )
        detail = self.client.get(detail_url)
        model_annotation_key = variant_annotation_key(
            prompt,
            detail.context["response_content"],
        )

        self.assertContains(detail, f'href="{edit_url}"', count=1)
        self.assertContains(detail, "data-response-edit", count=1)
        self.assertContains(
            detail,
            f'data-annotation-source-key="{model_annotation_key}"',
            count=1,
        )
        self.assertContains(
            detail,
            f'data-annotation-legacy-source-keys="[&quot;response:{prompt.response.content_key}&quot;]"',
            count=1,
        )

        editor = self.client.get(edit_url)
        self.assertEqual(editor.status_code, 200)
        self.assertTrue(editor.context["is_writing_tache_three"])
        self.assertEqual(
            editor.context["form"].fields["reformulation"].label,
            "Titre",
        )
        self.assertEqual(
            editor.context["form"].fields["position"].label,
            "Partie 1 — Synthèse",
        )
        self.assertEqual(
            editor.context["form"].fields["position_claire"].label,
            "Partie 2 — Point de vue personnel",
        )
        self.assertContains(editor, prompt.text)
        self.assertNotContains(editor, "Arguments développés")
        self.assertNotContains(editor, "Nuance et conclusion")
        self.assertNotContains(editor, "Version personnelle")
        self.assertNotContains(editor, "Revenir à la réponse d'origine")
        self.assertNotContains(editor, 'value="reset"')
        self.assertContains(editor, "data-writing-word-input", count=2)
        self.assertContains(
            editor,
            "data-writing-word-total-input",
            count=3,
        )
        self.assertContains(editor, "data-writing-word-total-status", count=1)
        self.assertContains(editor, "writing-word-count.js?v=2", count=1)

        payload = {
            "reformulation": "Mon titre personnel",
            "position": "Ma synthèse personnelle.",
            "position_claire": "Mon point de vue personnel.",
            "action": "save",
        }
        saved = self.client.post(edit_url, payload)
        self.assertRedirects(
            saved,
            f"{detail_url}?saved=1",
            fetch_redirect_response=False,
        )
        personal = PersonalResponse.objects.get(
            user=self.user,
            response=prompt.response,
        )
        self.assertEqual(personal.reformulation, payload["reformulation"])
        self.assertEqual(personal.position, payload["position"])
        self.assertEqual(personal.position_claire, payload["position_claire"])
        self.assertEqual(personal.arguments, [])
        self.assertEqual(personal.nuance, "")
        self.assertEqual(personal.conclusion, "")

        personalized = self.client.get(detail_url)
        personal_annotation_key = variant_annotation_key(
            prompt,
            personalized.context["response_content"],
        )
        self.assertNotEqual(personal_annotation_key, model_annotation_key)
        self.assertNotContains(personalized, "Version personnelle")
        self.assertContains(personalized, "Modifier la réponse")
        self.assertContains(personalized, payload["reformulation"])
        self.assertContains(personalized, payload["position"])
        self.assertContains(personalized, payload["position_claire"])
        self.assertContains(
            personalized,
            f'data-annotation-source-key="{personal_annotation_key}"',
            count=1,
        )
        self.assertNotContains(
            personalized,
            "data-annotation-legacy-source-keys",
        )
        self.assertNotIn("response_review_url", personalized.context)
        alias = prompt.response.prompts.filter(is_canonical=False).first()
        self.assertIsNotNone(alias)
        alias_detail = self.client.get(prompt_detail_url(alias))
        alias_annotation_key = variant_annotation_key(
            alias,
            alias_detail.context["response_content"],
        )
        self.assertContains(
            alias_detail,
            f'data-annotation-source-key="{alias_annotation_key}"',
            count=1,
        )
        self.assertNotIn("response_review_url", alias_detail.context)
        from .test_ee_tache_three_memory_translations import AnnotationRootText

        parser = AnnotationRootText()
        parser.feed(personalized.content.decode())
        annotation_text = parser.roots[personal_annotation_key]
        quote = "Documents sources"
        start = annotation_text.index(quote)
        hidden_legacy = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            source_path=detail_url,
            source_key=f"response:{prompt.response.content_key}",
            quote=quote,
            start_offset=start,
            end_offset=start + len(quote),
            prefix=annotation_text[max(0, start - 160):start],
            suffix=annotation_text[
                start + len(quote):start + len(quote) + 160
            ],
        )
        edited_payload = {
            **payload,
            "reformulation": "Une version personnelle révisée",
        }
        self.assertRedirects(
            self.client.post(edit_url, edited_payload),
            detail_url + "?saved=1",
        )
        hidden_legacy.refresh_from_db()
        self.assertEqual(
            hidden_legacy.source_key,
            f"response:{prompt.response.content_key}",
        )
        rejected_reset = self.client.post(edit_url, {"action": "reset"})
        self.assertEqual(rejected_reset.status_code, 400)
        personal.refresh_from_db()
        self.assertTrue(personal.is_active)

    def test_written_response_trims_parts_and_total_to_official_maxima(self):
        prompt = self._first_prompt()
        edit_url = reverse(
            "study:edit_response",
            args=[self.task.part.slug, self.task.slug, prompt.pk],
        )

        result = self.client.post(
            edit_url,
            {
                "reformulation": " ".join(
                    f"Titre{index}" for index in range(1, 11)
                ),
                "position": " ".join(
                    f"Synthèse{index}" for index in range(1, 71)
                ),
                "position_claire": " ".join(
                    f"Avis{index}" for index in range(1, 131)
                ),
                "action": "save",
            },
        )

        self.assertEqual(result.status_code, 302)
        personal = PersonalResponse.objects.get(
            user=self.user,
            response=prompt.response,
        )
        self.assertEqual(content_module._ee_word_count(personal.position), 60)
        self.assertEqual(
            content_module._ee_word_count(personal.position_claire),
            110,
        )
        self.assertEqual(
            content_module._ee_word_count(
                content_module.ee_tache_three_answer_text(
                    personal.reformulation,
                    personal.position,
                    personal.position_claire,
                )
            ),
            180,
        )

    def test_ee3_opinion_edit_recovers_shifted_highlights_only_with_unique_context(self):
        from study.notes.anchors import _render_ee_tache_three_root

        prompt = self._first_prompt()
        personal = PersonalResponse.objects.create(
            user=self.user, response=prompt.response, source_prompt=prompt,
            position="Le premier recommande de lire un livre. Le second préfère lire un livre.",
            position_claire="À mon avis, il faut toujours emporter un roman.",
        )
        content = effective_response(prompt.response, self.user, prompt=prompt)
        key = variant_annotation_key(prompt, content)
        old = _render_ee_tache_three_root(prompt, content)

        def highlight(quote, prefix, suffix):
            start = old.text.index(quote.encode("utf-16-le")) // 2
            # The old layout included extra text before the answer.
            return Annotation.objects.create(
                user=self.user, task=self.task, kind=AnnotationKind.HIGHLIGHT,
                source_path=prompt_detail_url(prompt), source_key=key,
                quote=quote, prefix=prefix, suffix=suffix,
                start_offset=start + 93, end_offset=start + 93 + len(quote),
            )

        kept = highlight("recommande", "Ancienne mise en page. Le premier ", " de lire un livre. Le second")
        ambiguous = highlight("un livre", "lire ", ".")
        removed = highlight("emporter un roman", "À mon avis, il faut toujours ", ".")
        result = self.client.post(
            reverse("study:edit_response", args=["ee", "tache-3", prompt.pk]),
            {"position": personal.position, "position_claire": prompt.response.position_claire},
        )
        self.assertEqual(result.status_code, 302)
        revised = effective_response(prompt.response, self.user, prompt=prompt)
        new = _render_ee_tache_three_root(prompt, revised)
        kept.refresh_from_db()
        self.assertEqual(kept.source_key, variant_annotation_key(prompt, revised))
        self.assertEqual(new.slice(kept.start_offset, kept.end_offset), kept.quote)
        for untouched in (ambiguous, removed):
            untouched.refresh_from_db()
            self.assertEqual(untouched.source_key, key)

    def test_alias_edit_preserves_a_matching_legacy_document_highlight(self):
        from study.notes.anchors import _render_ee_tache_three_root

        prompt = Prompt.objects.filter(
            theme__task=self.task,
            is_canonical=False,
            response__prompts__is_canonical=True,
        ).select_related(
            "response",
            "theme__task__part",
        ).first()
        self.assertIsNotNone(prompt)
        detail_url = prompt_detail_url(prompt)
        detail = self.client.get(detail_url)
        content = detail.context["response_content"]
        rendered = _render_ee_tache_three_root(prompt, content)
        quote = "Documents sources"
        start = rendered.slice(0, len(rendered.units)).index(quote)
        legacy = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            source_path=detail_url,
            source_key=f"response:{prompt.response.content_key}",
            quote=quote,
            start_offset=start,
            end_offset=start + len(quote),
            prefix=rendered.slice(max(0, start - 160), start),
            suffix=rendered.slice(
                start + len(quote),
                start + len(quote) + 160,
            ),
        )
        edit_url = reverse(
            "study:edit_response",
            args=[self.task.part.slug, self.task.slug, prompt.pk],
        )

        self.client.post(
            edit_url,
            {
                "reformulation": "Titre personnel pour le sujet équivalent",
                "position": content.position,
                "position_claire": content.position_claire,
                "action": "save",
            },
        )

        personalized = self.client.get(detail_url)
        expected_key = variant_annotation_key(
            prompt,
            personalized.context["response_content"],
        )
        legacy.refresh_from_db()
        self.assertEqual(legacy.source_key, expected_key)
        self.assertContains(
            personalized,
            f'data-annotation-source-key="{expected_key}"',
            count=1,
        )

    def test_edit_does_not_claim_another_alias_legacy_highlight(self):
        from study.notes.anchors import _render_ee_tache_three_root

        response = Response.objects.filter(
            theme__task=self.task,
            prompts__is_canonical=True,
        ).filter(
            prompts__is_canonical=False,
        ).distinct().first()
        selected = response.prompts.get(is_canonical=True)
        alias = response.prompts.filter(is_canonical=False).first()
        content = effective_response(response, self.user, prompt=alias)
        rendered = _render_ee_tache_three_root(alias, content)
        quote = "Documents sources"
        start = rendered.slice(0, len(rendered.units)).index(quote)
        legacy = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            source_path=prompt_detail_url(alias),
            source_key=f"response:{response.content_key}",
            quote=quote,
            start_offset=start,
            end_offset=start + len(quote),
            prefix=rendered.slice(max(0, start - 160), start),
            suffix=rendered.slice(
                start + len(quote),
                start + len(quote) + 160,
            ),
        )

        self.client.post(
            reverse(
                "study:edit_response",
                args=[self.task.part.slug, self.task.slug, selected.pk],
            ),
            {
                "reformulation": "Titre personnel depuis le sujet canonique",
                "position": content.position,
                "position_claire": content.position_claire,
                "action": "save",
            },
        )

        current = effective_response(response, self.user, prompt=alias)
        legacy.refresh_from_db()
        self.assertEqual(
            legacy.source_key,
            variant_annotation_key(alias, current),
        )
        self.assertNotEqual(
            legacy.source_key,
            variant_annotation_key(selected, current),
        )

    def test_review_highlights_follow_an_ee3_response_edit(self):
        from study.notes.anchors import _render_response_review_root
        from study.review.progress import subject_progress_by_response

        response = Response.objects.filter(
            theme__task=self.task,
            prompts__is_canonical=True,
        ).first()
        prompt = response.prompts.get(is_canonical=True)
        content = effective_response(response, self.user, prompt=prompt)
        progress = subject_progress_by_response(
            self.user,
            {response.pk},
        )[response.pk]
        prompts = list(response.prompts.filter(is_active=True).select_related(
            "theme__task__part",
            "family",
            "response",
        ))
        review_path = reverse("study:part_review", args=["ee"]) + (
            f"?part=ee&task=tache-3&kind=spine"
            f"&response={response.pk}&prompt={prompt.pk}"
        )
        old_key = variant_annotation_key(prompt, content)
        front = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            source_path=review_path,
            source_key=f"{old_key}:front",
            quote=prompt.text,
            start_offset=0,
            end_offset=len(prompt.text),
        )
        rendered = _render_response_review_root(
            prompt,
            content,
            "back",
            prompts,
            progress,
        )
        quote = content.position[:20]
        encoded_quote = quote.encode("utf-16-le")
        start = rendered.text.index(encoded_quote) // 2
        back = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            source_path=review_path,
            source_key=f"{old_key}:back",
            quote=quote,
            start_offset=start,
            end_offset=start + len(encoded_quote) // 2,
            prefix=rendered.slice(max(0, start - 160), start),
            suffix=rendered.slice(
                start + len(encoded_quote) // 2,
                start + len(encoded_quote) // 2 + 160,
            ),
        )
        legacy_quote = content.position[21:41]
        encoded_legacy_quote = legacy_quote.encode("utf-16-le")
        legacy_start = rendered.text.index(encoded_legacy_quote) // 2
        legacy_back = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            source_path=review_path,
            source_key=f"response:{response.content_key}:back",
            quote=legacy_quote,
            start_offset=legacy_start,
            end_offset=legacy_start + len(encoded_legacy_quote) // 2,
            prefix=rendered.slice(max(0, legacy_start - 160), legacy_start),
            suffix=rendered.slice(
                legacy_start + len(encoded_legacy_quote) // 2,
                legacy_start + len(encoded_legacy_quote) // 2 + 160,
            ),
        )

        self.client.post(
            reverse(
                "study:edit_response",
                args=[self.task.part.slug, self.task.slug, prompt.pk],
            ),
            {
                "reformulation": "Titre personnel pour la révision",
                "position": content.position,
                "position_claire": content.position_claire,
                "action": "save",
            },
        )

        current = effective_response(response, self.user, prompt=prompt)
        new_key = variant_annotation_key(prompt, current)
        front.refresh_from_db()
        back.refresh_from_db()
        legacy_back.refresh_from_db()
        self.assertEqual(front.source_key, f"{new_key}:front")
        self.assertEqual(back.source_key, f"{new_key}:back")
        self.assertEqual(legacy_back.source_key, f"{new_key}:back")

    def test_queryless_legacy_review_highlight_keeps_its_alias(self):
        from study.notes.anchors import _render_response_review_root
        from study.review.progress import subject_progress_by_response

        response = Response.objects.filter(
            theme__task=self.task,
            prompts__is_canonical=True,
        ).filter(
            prompts__is_canonical=False,
        ).distinct().first()
        canonical = response.prompts.get(is_canonical=True)
        alias = response.prompts.filter(is_canonical=False).first()
        content = effective_response(response, self.user, prompt=alias)
        progress = subject_progress_by_response(
            self.user,
            {response.pk},
        )[response.pk]
        prompts = list(response.prompts.filter(is_active=True).select_related(
            "theme__task__part",
            "family",
            "response",
        ))
        rendered = _render_response_review_root(
            alias,
            content,
            "front",
            prompts,
            progress,
        )
        quote = alias.text
        encoded_quote = quote.encode("utf-16-le")
        start = rendered.text.index(encoded_quote) // 2
        legacy = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            source_path=reverse("study:review"),
            source_key=f"response:{response.content_key}:front",
            quote=quote,
            start_offset=start,
            end_offset=start + len(encoded_quote) // 2,
            prefix=rendered.slice(max(0, start - 160), start),
            suffix=rendered.slice(
                start + len(encoded_quote) // 2,
                start + len(encoded_quote) // 2 + 160,
            ),
        )

        self.client.post(
            reverse(
                "study:edit_response",
                args=[self.task.part.slug, self.task.slug, canonical.pk],
            ),
            {
                "reformulation": "Titre personnel depuis le sujet canonique",
                "position": content.position,
                "position_claire": content.position_claire,
                "action": "save",
            },
        )

        current = effective_response(response, self.user, prompt=alias)
        legacy.refresh_from_db()
        self.assertEqual(
            legacy.source_key,
            f"{variant_annotation_key(alias, current)}:front",
        )

    def test_audited_paraphrases_share_links_response_and_progress(self):
        payload = json.loads(
            (
                content_module.EE_TACHE_THREE_DIR / "equivalent_groups.json"
            ).read_text(encoding="utf-8")
        )
        for group in payload["groups"]:
            if "audit" not in group:
                continue
            prompts = {
                prompt.content_key: prompt
                for prompt in Prompt.objects.filter(
                    content_key__in=group["members"]
                ).select_related("response", "theme__task__part")
            }
            canonical = prompts[group["canonical"]].response
            WrittenResponseCompletion.objects.create(user=self.user, response=canonical)
            for member in group["members"]:
                with self.subTest(member=member):
                    prompt = prompts[member]
                    page = self.client.get(prompt_detail_url(prompt))
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(page.context["response"], canonical)
                    self.assertNotIn("card", page.context)
                    self.assertEqual(page.context["subject_progress"].status, "done")
                    self.assertEqual(
                        {
                            row["prompt"].content_key
                            for row in page.context["ee_equivalent_subjects"]
                        },
                        set(group["members"]) - {member},
                    )
                    self.assertContains(page, "Sujets équivalents")

    def test_overview_presents_subjects_and_curated_formulations(self):
        response = self.client.get(self._task_url("study:task_detail"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "study/expression/ee/ee_writing_overview.html")
        self.assertEqual(response.context["theme_count"], 11)
        self.assertEqual(response.context["month_count"], 11)
        self.assertEqual(response.context["subject_count"], 138)
        self.assertEqual(response.context["distinct_count"], 78)
        from study.expression.ee.formulations.catalogue import get_ee_formulations
        self.assertEqual(response.context["formulation_count"], len(get_ee_formulations().entries))
        self.assertContains(response, "data-task-choice", count=2)
        self.assertNotContains(response, "data-collection-view-toggle")
        self.assertContains(
            response,
            self._task_url("study:task_browse"),
        )
        self.assertContains(
            response,
            reverse("study:ee_formulations"),
        )
        self.assertNotContains(
            response,
            self._task_url("study:task_phrases"),
        )
        self.assertNotContains(response, "AI Practice Prompt")
        self.assertNotContains(response, "memory-overview-hero__metrics")
        self.assertTemplateUsed(response, "study/shared/partials/destination_link.html")
        self.assertNotContains(response, "task-choice-card")
        self.assertNotContains(response, "progress-summary")
        self.assertNotContains(response, 'data-writing-methodology="3"')
        self.assertNotContains(response, "formation-tcfcanada")
        self.assertNotContains(
            response,
            "data-ee-tache-three-subject-row",
        )
        self.assertContains(response, "par fonction et par thème")

    def test_ee3_subject_reset_keeps_highlights_and_only_counts_new_activity(self):
        prompt = Prompt.objects.filter(theme__task=self.task, is_canonical=True).select_related(
            "response", "theme__task__part",
        ).first()
        subject = prompt.response
        url = reverse("study:subject_completion", args=["ee", self.task.slug, subject.pk])
        detail_url = prompt_detail_url(prompt)
        overview_url = self._task_url("study:task_detail")
        WrittenResponseCompletion.objects.create(user=self.user, response=subject)
        key = f"response:{subject.content_key}"
        old = Annotation.objects.create(
            user=self.user, task=self.task, kind=AnnotationKind.HIGHLIGHT,
            source_key=key, source_path=detail_url, quote="Mon premier passage.",
            created_at=timezone.now() - timedelta(days=1),
        )
        self.assertContains(
            self.client.get(detail_url), f'data-subject-reset-form data-subject-response-id="{subject.pk}"',
        )
        self.assertGreater(self.client.get(overview_url).context["subject_summary"]["progress"].started, 0)
        reset = self.client.post(url, {"completed": "0", "action": "reset"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(reset.json()["subject"], {"status": "new", "label": "À commencer"})
        self.assertFalse(reset.json()["highlights_reset"])
        self.assertFalse(WrittenResponseCompletion.objects.filter(user=self.user, response=subject).exists())
        old.refresh_from_db()
        self.assertFalse(old.hidden_on_source)
        self.assertIsNone(self.client.get(detail_url).context["subject_progress"].started_at)
        self.assertEqual(self.client.get(overview_url).context["subject_summary"]["progress"].started, 0)
        directory = self.client.get(self._task_url("study:task_browse"))
        self.assertContains(directory, f'action="{url}"')
        self.assertContains(directory, "Remettre à commencer")

        at = timezone.now()
        for quote, when in (("Un nouveau passage.", at), ("Un autre passage.", at + timedelta(seconds=1))):
            Annotation.objects.create(
                user=self.user, task=self.task, kind=AnnotationKind.HIGHLIGHT,
                source_key=key, source_path=detail_url, quote=quote, created_at=when,
            )
        progress = self.client.get(detail_url).context["subject_progress"]
        self.assertEqual(progress.status, "active")
        self.assertEqual(progress.started_at, at)
        self.assertGreater(self.client.get(overview_url).context["subject_summary"]["progress"].started, 0)

    def test_removed_vocabulary_directory_and_theme_urls_return_404(self):
        from study.models import Phrase, Theme

        response = self.client.get(self._task_url("study:task_phrases"))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(Phrase.objects.filter(
            source_prompts__theme__task=self.task, tier=PhraseTier.SUBJECT,
        ).distinct().count(), 0)
        for theme in Theme.objects.filter(task=self.task, is_active=True):
            response = self.client.get(reverse(
                "study:task_vocabulary_theme", args=["ee", "tache-3", theme.slug],
            ))
            self.assertEqual(response.status_code, 404)

    def test_old_vocabulary_activity_does_not_complete_formulations(self):
        Card.objects.filter(
            user=self.user, phrase__source_prompts__theme__task=self.task,
        ).update(started_at=timezone.now())
        page = self.client.get(reverse("study:ee_formulations"))
        self.assertEqual(page.context["progress"].status, "new")
        self.assertEqual(page.context["progress"].completed, 0)

    def test_formulation_examples_all_resolve_to_known_active_subjects(self):
        from study.expression.ee.formulations.catalogue import get_ee_formulations

        page = self.client.get(reverse("study:ee_formulation_search"))
        rows = page.context["rows"]
        self.assertEqual(len(rows), len(get_ee_formulations().entries))
        self.assertTrue(all(row["source_url"] for row in rows))
        self.assertEqual(
            len({row["entry"].source_key for row in rows}),
            get_ee_formulations().source_response_count,
        )
        self.assertNotContains(page, "Pratiquer les vocabs")

    def test_subject_page_groups_all_combinations_in_collapsible_themes(self):
        response = self.client.get(self._task_url("study:task_browse"), {"deduplicate": "0"})
        expected_themes = [
            theme.name
            for theme in content_module.load_ee_subject_themes(3)[0]
        ]

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "study/expression/task_subjects.html")
        self.assertEqual(
            [theme["name"] for theme in response.context["subject_themes"]],
            expected_themes,
        )
        self.assertEqual(len(response.context["subject_themes"]), 11)
        self.assertContains(
            response,
            "data-t1-table-theme",
            count=11,
        )
        self.assertContains(
            response,
            "data-ee-tache-three-subject-row",
            count=138,
        )
        self.assertContains(response, "data-nested-sort-table", count=11)
        self.assertContains(
            response,
            'data-nested-table-sort="subject"',
            count=11,
        )
        self.assertContains(
            response,
            'data-nested-table-sort="progress"',
            count=11,
        )
        self.assertContains(response, "data-nested-sort-row", count=138)
        self.assertContains(response, "data-subject-collection-row", count=138)
        self.assertContains(response, "data-subject-progress-row=", count=138)
        self.assertContains(response, "data-subject-completion-form", count=138)
        self.assertContains(response, "data-subject-retry-key=", count=138)
        self.assertNotContains(response, "data-collection-view-panel")
        self.assertContains(response, "data-collection-view-toggle")
        theme_groups = re.findall(
            r"<details\b[^>]*\bdata-t1-table-theme\b[^>]*>(.*?)</details>",
            response.content.decode(),
            flags=re.S,
        )
        self.assertEqual(len(theme_groups), 11)
        for group in theme_groups:
            self.assertIn("<summary", group)
            self.assertIn("data-nested-sort-table", group)
            self.assertIn("data-subject-collection-row", group)
        self.assertNotContains(response, "publications liées")
        self.assertContains(response, "data-subject-directory-search")

    def test_deduplicated_subject_and_theme_directories_keep_first_publications(self):
        url = self._task_url("study:task_browse")
        original = self.client.get(url, {"deduplicate": "0"})
        expected = {}
        for theme in original.context["subject_themes"]:
            for row in theme["subjects"]:
                expected.setdefault(row["prompt"].response_id, row["prompt"].pk)
        page = self.client.get(url)
        self.assertTrue(page.context["deduplicate_subjects"])
        self.assertContains(page, 'aria-pressed="true"')
        self.assertContains(original, 'name="deduplicate" value="0"')
        self.assertEqual(
            self.client.get(url, {"deduplicate": "1"}).context["subject_count"],
            page.context["subject_count"],
        )
        rows = [
            row for theme in page.context["subject_themes"]
            for row in theme["subjects"]
        ]
        self.assertEqual([row["prompt"].pk for row in rows], list(expected.values()))
        self.assertLess(len(rows), 138)
        self.assertEqual(page.context["subject_count"], len(expected))
        self.assertContains(page, "data-subject-collection-row", count=len(expected))
        for theme in page.context["subject_themes"]:
            self.assertGreater(theme["subject_count"], 0)
            self.assertEqual(theme["subject_count"], len(theme["subjects"]))
            self.assertEqual(theme["total"], len(theme["subjects"]))

        theme_url = theme_detail_url(rows[0]["prompt"].theme)
        all_theme = self.client.get(f"{theme_url}&deduplicate=0")
        expected_theme = {}
        for row in all_theme.context["directory_selection"]["rows"]:
            expected_theme.setdefault(row["prompt"].response_id, row["prompt"].pk)
        focused = self.client.get(theme_url)
        self.assertTrue(focused.context["deduplicate_subjects"])
        self.assertEqual(
            [row["prompt"].pk for row in focused.context["directory_selection"]["rows"]],
            list(expected_theme.values()),
        )
        self.assertContains(focused, "data-subject-deduplication-toggle")
        self.assertContains(focused, f'name="theme" value="{rows[0]["prompt"].theme.slug.removeprefix("ee-tache-3-")}"')
        self.assertContains(all_theme, f'href="{url}?deduplicate=0"')

    def test_deduplicated_subject_search_counts_groups_before_limiting(self):
        query = "de"
        expected = {}
        for prompt in Prompt.objects.filter(
            theme__task=self.task, is_active=True, text__icontains=query,
        ).order_by("theme__order", "number", "pk"):
            expected.setdefault(prompt.response_id, prompt.pk)
        self.assertGreater(len(expected), 12)
        page = self.client.get(self._task_url("study:task_search"), {
            "q": query, "scope": "subjects",
        })
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["subject_result_count"], len(expected))
        self.assertEqual(
            [prompt.pk for prompt in page.context["prompt_results"]],
            list(expected.values())[:12],
        )
        self.assertTrue(page.context["results_truncated"])

    def test_legacy_theme_redirect_reuses_the_filtered_subject_directory(self):
        prompt = self._first_prompt()
        legacy = reverse("study:theme_detail", args=["ee", self.task.slug, prompt.theme.slug])
        response = self.client.get(legacy, {"tri": "az", "deduplicate": "0"}, follow=True)
        expected = Prompt.objects.filter(theme=prompt.theme)

        self.assertRedirects(
            response, f"{theme_detail_url(prompt.theme)}&tri=az&deduplicate=0",
        )
        self.assertTemplateUsed(response, "study/expression/task_subjects.html")
        selection = response.context["directory_selection"]
        self.assertEqual(selection["order"], "az")
        self.assertEqual(
            {row["prompt"].pk for row in selection["rows"]},
            set(expected.values_list("pk", flat=True)),
        )
        self.assertContains(
            response,
            "data-ee-tache-three-subject-row",
            count=expected.count(),
        )
        self.assertNotContains(response, "Pratiquer ce thème")
        self.assertNotContains(response, "publications liées")
        self.assertContains(response, "data-collection-view-toggle")

    def test_ee3_retry_uses_the_canonical_response_and_simulation_keeps_its_eligibility_filter(self):
        prompt = self._first_prompt()
        publications = Prompt.objects.filter(response_id=prompt.response_id)
        alias = publications.get(is_canonical=False)
        directory = self._task_url("study:task_browse")
        endpoint = reverse("study:subject_retry", args=["ee", "tache-3", "response", alias.response_id])
        result = self.client.post(endpoint, {"retry": "1"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(result.json(), {"key": f"response:{prompt.response_id}", "retry": True})
        self.assertEqual(SubjectRetry.objects.get(user=self.user).response_id, prompt.response_id)
        page = self.client.get(directory, {"etat": "retry", "deduplicate": "0"})
        rows = page.context["directory_selection"]["rows"]
        self.assertEqual({row["prompt"].pk for row in rows}, set(publications.values_list("pk", flat=True)))
        self.assertEqual({row["progress"].status for row in rows}, {"new"})

        unusable = next(
            source for month in self.months for source in month.combinaisons
            if not source.has_usable_documents
        )
        unusable_prompt = Prompt.objects.get(content_key=unusable.content_key)
        result = self.client.post(
            reverse("study:subject_retry", args=["ee", "tache-3", "response", unusable_prompt.response_id]),
            {"retry": "1"}, HTTP_X_REQUESTED_WITH="fetch",
        )
        self.assertEqual(result.status_code, 200)
        self.assertContains(
            self.client.get(directory, {"etat": "retry"}),
            f'data-subject-retry-key="response:{unusable_prompt.response_id}"',
        )
        self.assertNotContains(
            self.client.get(reverse("study:ee3_subject_picker"), {"etat": "retry"}),
            f'data-subject-retry-key="response:{unusable_prompt.response_id}"',
        )

    def test_response_breadcrumb_uses_theme_and_month(self):
        prompt = self._first_prompt()
        response = self.client.get(prompt_detail_url(prompt))
        family_url = reverse(
            "study:task_family_detail",
            args=[
                self.task.part.slug,
                self.task.slug,
                prompt.family.slug,
            ],
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, theme_detail_url(prompt.theme))
        self.assertContains(
            response,
            prompt.theme.display_name.replace("&", "&amp;"),
        )
        self.assertContains(response, "Janvier 2025")
        self.assertNotContains(response, "Combinaison")
        self.assertContains(response, "Documents sources")
        self.assertFalse(response.context["response_content"].is_personal)
        self.assertNotContains(response, "Version de l’auteur")
        self.assertNotContains(response, "Pratiquer ce thème")
        self.assertNotIn("theme_review_url", response.context)
        self.assertNotContains(response, 'aria-label="Pratiquer cette réponse"')
        self.assertContains(response, "tache-two-consigne")
        self.assertContains(response, "Copier le sujet")
        self.assertContains(
            response,
            'data-prompt-copy-source="ee-tache-three-subject-content"',
        )
        self.assertNotContains(response, "AI Examiner Prompt")
        self.assertIn(
            self.months[0].combinaisons[0].document2,
            response.context["ee_subject_copy_text"],
        )
        self.assertEqual(
            response.context["ee_subject_copy_text"],
            content_module.ee_exam_subject_packet(
                3,
                prompt.text,
                document1=self.months[0].combinaisons[0].document1,
                document2=self.months[0].combinaisons[0].document2,
            ),
        )
        self.assertEqual(
            response.context["ee_subject_copy_text"].count("Sujet :"),
            1,
        )
        self.assertNotContains(response, family_url)

    def test_source_combination_numbers_stay_internal(self):
        july = next(month for month in self.months if month.slug == "juillet")
        source = july.combinaisons[15]
        prompt = Prompt.objects.select_related("theme").get(
            content_key=source.content_key
        )
        month_page = self.client.get(f"{theme_detail_url(prompt.theme)}&deduplicate=0")
        detail = self.client.get(prompt_detail_url(prompt))
        source_row = next(
            row
            for row in month_page.context["directory_selection"]["rows"]
            if row["prompt"].content_key == source.content_key
        )

        self.assertEqual(source.combinaison, "Combinaison 41")
        self.assertEqual(
            source_row["combination_label"],
            "Combinaison 41",
        )
        self.assertNotContains(month_page, "Combinaison")
        self.assertNotContains(detail, "Combinaison")

    def test_subject_copy_preserves_every_published_source_defect(self):
        sources = [
            source
            for month in self.months
            for source in month.combinaisons
        ]
        unusable = [
            source
            for source in sources
            if (
                source.document1_invalid
                or source.document2_missing
                or source.documents_identical
            )
        ]
        self.assertEqual(len(unusable), 4)

        for source in unusable:
            prompt = Prompt.objects.get(content_key=source.content_key)
            with self.subTest(content_key=source.content_key):
                response = self.client.get(prompt_detail_url(prompt))

                self.assertEqual(response.status_code, 200)
                self.assertNotContains(
                    response,
                    "AI Examiner Prompt",
                )
                self.assertIn(
                    "Source note :",
                    response.context["ee_subject_copy_text"],
                )

        title_only = next(
            source
            for source in sources
            if (
                source.title_missing
                and not source.document1_invalid
                and not source.document2_missing
                and not source.documents_identical
            )
        )
        prompt = Prompt.objects.get(content_key=title_only.content_key)
        response = self.client.get(prompt_detail_url(prompt))
        self.assertNotIn(
            "Source note :",
            response.context["ee_subject_copy_text"],
        )

    def test_family_page_redirects_to_its_theme(self):
        prompt = self._first_prompt()
        response = self.client.get(
            reverse(
                "study:task_family_detail",
                args=[
                    self.task.part.slug,
                    self.task.slug,
                    prompt.family.slug,
                ],
            )
        )

        self.assertRedirects(
            response,
            theme_detail_url(prompt.theme),
            fetch_redirect_response=False,
        )

    def test_legacy_month_theme_url_redirects_to_the_themed_directory(self):
        response = self.client.get(
            reverse(
                "study:theme_detail",
                args=[
                    self.task.part.slug,
                    self.task.slug,
                    "ee-tache-3-janvier",
                ],
            )
        )

        self.assertRedirects(
            response,
            self._task_url("study:task_browse"),
            fetch_redirect_response=False,
        )

    def test_legacy_month_family_url_redirects_to_the_themed_directory(self):
        response = self.client.get(
            reverse(
                "study:task_family_detail",
                args=[
                    self.task.part.slug,
                    self.task.slug,
                    "ee-tache-3-janvier",
                ],
            )
        )

        self.assertRedirects(
            response,
            self._task_url("study:task_browse"),
            fetch_redirect_response=False,
        )

    def test_source_defect_warning_is_visible_on_the_subject(self):
        prompt = Prompt.objects.get(
            content_key="ee-tache3:decembre:combinaison-10"
        )
        response = self.client.get(prompt_detail_url(prompt))

        self.assertContains(
            response,
            "premier document est invalide dans la source et a été retiré",
        )
        self.assertNotContains(
            response,
            "Vous avez étudié dans une université à l'étranger pendant six mois",
        )
        self.assertNotIn("Document 1", response.context["source_documents_html"])
        self.assertIn("Document 2", response.context["source_documents_html"])
        self.assertIn(
            "(document retiré : contenu invalide dans la source publiée)",
            response.context["ee_subject_copy_text"],
        )

    def test_removed_practice_and_legacy_memory_routes(self):
        overview = self.client.get(
            self._task_url("study:task_detail")
        )
        practice = self.client.get(
            self._task_url("study:task_review_hub")
        )
        memories = self.client.get(
            self._task_url("study:task_memories")
        )

        self.assertEqual(overview.status_code, 200)
        self.assertContains(overview, "Formulations")
        self.assertNotContains(overview, "4</b> collections")
        self.assertNotContains(overview, ">Mémoires<", html=False)
        self.assertEqual(practice.status_code, 404)
        self.assertRedirects(memories, reverse("study:ee_formulations"), fetch_redirect_response=False)
        for number in range(1, 5):
            response = self.client.get(reverse(
                "study:task_memory_detail", args=["ee", "tache-3", number],
            ))
            self.assertRedirects(response, reverse("study:ee_formulations"), fetch_redirect_response=False)


class TaskOrganizationTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("organizer")
        self.client.force_login(self.user)
        Settings.load(self.user)
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-3")
        self.theme = factories.make_theme("culture", task=self.task)
        self.response_card = factories.make_spine_card(theme=self.theme)
        self.phrase = factories.make_phrase()
        self.phrase.english_cue = "oral-task-only"
        self.phrase.save(update_fields=["english_cue"])
        self.phrase.source_prompts.add(
            self.response_card.response.prompts.first()
        )
        self.phrase_card = factories.make_phrase_card(phrase=self.phrase)

        other_part = factories.make_part("ee")
        other_task = factories.make_task(other_part, "tache-1")
        other_theme = factories.make_theme("economie", task=other_task)
        other_response = factories.make_spine_card(theme=other_theme).response
        self.other_phrase = factories.make_phrase()
        self.other_phrase.english_cue = "other-task-only"
        self.other_phrase.save(update_fields=["english_cue"])
        self.other_phrase.source_prompts.add(other_response.prompts.first())
        self.other_phrase_card = factories.make_phrase_card(
            phrase=self.other_phrase
        )

    def _task_url(self, name):
        return reverse(name, args=[self.part.slug, self.task.slug])

    def _make_theme_vocabulary(self):
        prompt = self.response_card.response.prompts.get(is_canonical=True)
        phrases = []
        lot_order = 0
        for category_order, category_name in enumerate(
            content_module.EO_TACHE_THREE_THEME_VOCABULARY_CATEGORIES.values(),
            start=1,
        ):
            category = PhraseCategory.objects.create(
                slug=f"t3-theme-section-{category_order}",
                name=category_name,
                content_key=f"test-category:t3-theme-{category_order}",
                order=category_order,
            )
            for _ in range(15):
                lot_order += 1
                phrase = factories.make_phrase(
                    category=category,
                    tier="theme",
                    lot_order=lot_order,
                )
                phrase.source_prompts.add(prompt)
                factories.make_phrase_card(phrase=phrase, user=self.user)
                phrases.append(phrase)
        return phrases

    def test_expression_page_is_limited_to_its_task(self):
        response = self.client.get(
            reverse(
                "study:task_vocabulary_category",
                args=[
                    self.part.slug,
                    self.task.slug,
                    self.phrase.category.slug,
                ],
            ),
        )
        self.assertEqual(response.status_code, 404)

    def test_expression_directory_and_theme_vocabulary_are_removed(self):
        prompt = self.response_card.response.prompts.get(is_canonical=True)
        self._make_theme_vocabulary()
        subject_phrase = factories.make_phrase(tier="subject")
        subject_phrase.source_prompts.add(prompt)

        response = self.client.get(
            self._task_url("study:task_phrases"),
        )

        self.assertEqual(response.status_code, 404)
        theme_url = reverse(
            "study:task_vocabulary_theme",
            args=[self.part.slug, self.task.slug, self.theme.slug],
        )
        theme_response = self.client.get(theme_url)
        self.assertEqual(theme_response.status_code, 404)

    def test_vocabulary_theme_route_rejects_another_tasks_theme(self):
        response = self.client.get(
            reverse(
                "study:task_vocabulary_theme",
                args=[
                    self.part.slug,
                    self.task.slug,
                    self.other_phrase.source_prompts.first().theme.slug,
                ],
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_theme_vocabulary_review_is_removed(self):
        self._make_theme_vocabulary()
        review = self.client.get(
            self._task_url("study:task_review"),
            {"kind": "theme_vocab", "theme": self.theme.slug},
        )

        self.assertEqual(review.status_code, 404)

    def test_task_search_is_limited_to_its_task(self):
        own = self.client.get(
            self._task_url("study:task_search"),
            {"q": "oral-task-only"},
        )
        other = self.client.get(
            self._task_url("study:task_search"),
            {"q": "other-task-only"},
        )
        self.assertEqual(own.context["result_count"], 0)
        self.assertEqual(other.context["result_count"], 0)
        self.assertNotContains(
            own,
            'data-recall-controls="search-vocabulary-recall-catalog"',
        )
        self.assertNotContains(own, 'data-recall-cell="french"')
        self.assertNotContains(own, 'data-recall-cell="meaning"')

    def test_removed_oral_overview_urls_do_not_resolve_or_reverse(self):
        prompt = self.response_card.response.prompts.get(is_canonical=True)
        directory = self._task_url("study:task_browse")
        for route, args, path in (
            ("study:theme_detail", ["eo", "tache-3", self.theme.slug],
             f"/expression/orale/tache-3/themes/{self.theme.slug}/"),
            ("study:task_family_detail", ["eo", "tache-3", prompt.family.slug],
             f"/expression/orale/tache-3/familles/{prompt.family.slug}/"),
            ("study:task_review_hub", ["eo", "tache-3"],
             "/expression/orale/tache-3/revision/"),
        ):
            with self.subTest(route=route):
                with self.assertRaises(Resolver404):
                    resolve(path)
                with self.assertRaises(NoReverseMatch):
                    reverse(route, args=args)
                for client in (self.client, Client()):
                    for removed_path in (path, path.rstrip("/"), path + "?deduplicate=1"):
                        removed = client.get(removed_path)
                        self.assertEqual(removed.status_code, 404)
                        self.assertNotIn("Location", removed.headers)
                self.assertEqual(self.client.post(path).status_code, 404)
        detail = self.client.get(prompt_detail_url(prompt))
        self.assertContains(
            detail, f'{directory}#theme-{self.theme.slug}-family-{prompt.family.slug}'
        )
        self.assertNotContains(
            detail,
            f"/expression/orale/tache-3/familles/{prompt.family.slug}/",
        )
        overview = self.client.get(self._task_url("study:task_detail"))
        self.assertContains(overview, directory)
        self.assertNotContains(
            overview, f"/expression/orale/tache-3/themes/{self.theme.slug}/"
        )

    def test_overview_route_constraints_leave_other_tasks_and_active_oral_routes(self):
        for part, task in (("ee", "tache-3"), ("eo", "tache-2"), ("eo", "tache-30")):
            for route, tail in (
                ("study:theme_detail", ["culture"]),
                ("study:task_family_detail", ["family"]),
                ("study:task_review_hub", []),
            ):
                with self.subTest(part=part, task=task, route=route):
                    url = reverse(route, args=[part, task, *tail])
                    match = resolve(url)
                    self.assertEqual(match.view_name, route)
                    self.assertEqual(match.kwargs["part_slug"], part)
                    self.assertEqual(match.kwargs["task_slug"], task)
        for route in ("study:task_browse", "study:task_review", "study:task_revisit_list"):
            self.assertEqual(
                resolve(reverse(route, args=["eo", "tache-3"])).view_name, route
            )

    def test_oral_deduplication_keeps_first_displayed_occurrences_and_scoped_progress(self):
        canonical = self.response_card.response.prompts.get(is_canonical=True)
        first_family = factories.make_family("first-displayed-family")
        first_family.order = 0
        first_family.save(update_fields=["order"])
        representative = Prompt.objects.create(
            content_key="test:oral-dedup-first",
            response=canonical.response,
            theme=self.theme,
            family=first_family,
            number=canonical.number + 100,
            text="Une formulation identique ne suffit pas.",
        )
        separate = factories.make_response(theme=self.theme, family=canonical.family)
        separate_prompt = separate.prompts.get()
        separate_prompt.text = representative.text
        separate_prompt.save(update_fields=["text"])
        alias_theme = factories.make_theme("only-an-alias", task=self.task)
        Prompt.objects.create(
            content_key="test:oral-dedup-other-theme",
            response=canonical.response,
            theme=alias_theme,
            family=canonical.family,
            number=1,
            text="Autre thème, même réponse.",
        )
        self.client.post(
            reverse("study:subject_completion", args=["eo", "tache-3", canonical.response_id]),
            {"completed": "1"},
        )
        url = self._task_url("study:task_browse")
        original = self.client.get(url, {"deduplicate": "0"})
        self.assertFalse(original.context["deduplicate_subjects"])
        self.assertEqual(original.context["prompt_count"], 4)
        self.assertContains(original, "data-collection-progress-value>1/2</span>")
        self.assertContains(original, "data-subject-deduplication-toggle", count=1)
        deduplicated = self.client.get(url)
        self.assertTrue(deduplicated.context["deduplicate_subjects"])
        self.assertContains(deduplicated, 'aria-pressed="true"')
        self.assertContains(original, 'name="deduplicate" value="0"')
        self.assertEqual(deduplicated.context["prompt_count"], 2)
        self.assertEqual(deduplicated.context["response_count"], 2)
        self.assertEqual(deduplicated.context["theme_count"], 1)
        self.assertContains(deduplicated, "data-collection-progress-value>1/2</span>")
        self.assertContains(deduplicated, 'name="deduplicate" value="1"')
        groups = deduplicated.context["subject_themes"]
        self.assertEqual((groups[0]["completed"], groups[0]["total"]), (1, 2))
        rows = [
            row for group in groups for family in group["families"] for row in family["subjects"]
        ]
        self.assertEqual([row["prompt"].pk for row in rows], [representative.pk, separate_prompt.pk])
        self.assertEqual([row["progress"].status for row in rows], ["done", "new"])
        self.assertEqual(self.client.get(url, {"deduplicate": "0"}).context["prompt_count"], 4)
        self.assertEqual(self.client.get(url, {"deduplicate": "1"}).context["prompt_count"], 2)
        selected = {"theme": alias_theme.slug, "etat": "done"}
        empty = self.client.get(url, selected)
        self.assertContains(empty, "Aucun sujet ne correspond à ces filtres")
        self.assertNotContains(empty, "data-subject-collection-row")
        restored = self.client.get(url, {**selected, "deduplicate": "0"})
        self.assertContains(restored, "data-subject-collection-row", count=1)
        self.assertContains(restored, "Autre thème, même réponse.")
        self.client.force_login(factories.make_user("other-oral-dedup"))
        other = self.client.get(url, {"deduplicate": "1"})
        self.assertContains(other, "data-collection-progress-value>0/2</span>")
        self.assertTrue(all(
            row["progress"].status == "new"
            for group in other.context["subject_themes"]
            for row in group["subjects"]
        ))

    def test_oral_directory_sorts_across_subthemes_and_filters_by_progress(self):
        done = self.response_card.response.prompts.get()
        active = factories.make_spine_card(
            theme=self.theme, family=factories.make_family("deuxieme"),
            user=self.user, response_practice_started_at=timezone.now(),
        ).response.prompts.get()
        new = factories.make_response(theme=self.theme, family=done.family).prompts.get()
        for prompt, title in ((done, "École"), (active, "Zulu"), (new, "Famille")):
            prompt.text = title
            prompt.save(update_fields=["text"])
        self.client.post(
            reverse("study:subject_completion", args=["eo", "tache-3", done.response_id]),
            {"completed": "1"},
        )
        url = self._task_url("study:task_browse")
        for sort, expected in (
            ("az", [done, new, active]), ("za", [active, new, done]),
            ("reprendre", [active, new, done]),
        ):
            with self.subTest(sort=sort):
                page = self.client.get(url, {"tri": sort})
                self.assertEqual(
                    [row["prompt"] for row in page.context["directory_selection"]["rows"]],
                    expected,
                )
                self.assertContains(page, "data-subject-collection-row", count=3)
                self.assertNotContains(page, 'scope="rowgroup"')

        selected = self.client.get(url, {"theme": self.theme.slug, "etat": "active"})
        self.assertContains(selected, 'scope="rowgroup"', count=1)
        self.assertContains(selected, 'data-nested-table-sort="subject"')
        self.assertContains(selected, prompt_detail_url(active))
        self.assertNotContains(selected, prompt_detail_url(done))
        self.assertNotContains(selected, prompt_detail_url(new))

    def test_oral_directory_expands_themes_with_shared_subject_progress(self):
        canonical = self.response_card.response.prompts.get(is_canonical=True)
        linked_theme = factories.make_theme("linked-culture", task=self.task)
        empty_theme = factories.make_theme("empty-culture", task=self.task)
        for index, theme in enumerate((self.theme, linked_theme), 1):
            Prompt.objects.create(
                content_key=f"test-prompt:directory-alias-{index}",
                response=canonical.response,
                theme=theme,
                family=canonical.family,
                number=canonical.number + index,
                text=f"Formulation liée {index}",
                is_canonical=False,
            )
        inactive = factories.make_response(theme=self.theme)
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        inactive_prompt = factories.make_response(theme=self.theme).prompts.get()
        inactive_prompt.is_active = False
        inactive_prompt.save(update_fields=["is_active"])

        url = self._task_url("study:task_browse")
        page = self.client.get(url, {"deduplicate": "0"})
        self.assertTemplateUsed(page, "study/expression/partials/subject_collection.html")
        self.assertContains(page, "data-t1-table-theme", count=3)
        self.assertContains(page, "data-subject-family-group", count=2)
        self.assertContains(page, "data-subject-collection-row", count=3)
        self.assertNotContains(page, "Par famille de sujets")
        self.assertContains(
            page, f'data-subject-progress-row="{canonical.response_id}"', count=3
        )
        groups = {group["slug"]: group for group in page.context["subject_themes"]}
        self.assertEqual(groups[self.theme.slug]["subject_count"], 2)
        self.assertEqual(groups[self.theme.slug]["total"], 1)
        self.assertEqual(groups[self.theme.slug]["families"][0]["subject_count"], 2)
        self.assertEqual(groups[self.theme.slug]["families"][0]["total"], 1)
        self.assertEqual(groups[linked_theme.slug]["subject_count"], 1)
        self.assertEqual(groups[empty_theme.slug]["total"], 0)
        self.assertEqual(groups[empty_theme.slug]["families"], [])
        self.assertNotContains(page, inactive.prompt)
        self.assertNotContains(page, inactive_prompt.text)
        self.assertNotContains(page, "Voir le thème et ses révisions")
        self.assertNotContains(page, theme_detail_url(self.theme))
        self.assertNotContains(
            page,
            f"/expression/orale/tache-3/familles/{canonical.family.slug}/",
        )
        self.assertNotContains(page, "Voir cette famille dans tous les thèmes")
        for group in groups.values():
            for row in group["subjects"]:
                self.assertContains(page, prompt_detail_url(row["prompt"]))
                self.assertEqual(row["progress"].status, "new")

        self.client.post(
            reverse(
                "study:subject_completion",
                args=["eo", "tache-3", canonical.response_id],
            ),
            {"completed": "1"},
        )
        completed = self.client.get(url, {"deduplicate": "0"})
        for group in completed.context["subject_themes"]:
            if group["subjects"]:
                self.assertEqual(group["completed"], 1)
            for row in group["subjects"]:
                self.assertEqual(row["progress"].status, "done")
            for family in group["families"]:
                self.assertEqual(family["completed"], 1)
        self.client.force_login(factories.make_user("other-oral-directory"))
        other_page = self.client.get(url, {"deduplicate": "0"})
        for group in other_page.context["subject_themes"]:
            for row in group["subjects"]:
                self.assertEqual(row["progress"].status, "new")
            for family in group["families"]:
                self.assertEqual(family["completed"], 0)

    def test_nested_families_use_prompt_membership_and_unique_response_progress(self):
        canonical = self.response_card.response.prompts.get(is_canonical=True)
        second_family = factories.make_family("another-subtheme")
        Prompt.objects.create(
            content_key="test-prompt:cross-family-alias",
            theme=self.theme,
            family=second_family,
            response=canonical.response,
            number=canonical.number + 1,
            text="Autre formulation, autre sous-thème.",
            is_canonical=False,
        )
        separate = factories.make_response(theme=self.theme, family=second_family)
        self.client.post(
            reverse(
                "study:subject_completion",
                args=["eo", "tache-3", canonical.response_id],
            ),
            {"completed": "1"},
        )
        page = self.client.get(self._task_url("study:task_browse"), {"deduplicate": "0"})
        group = page.context["subject_themes"][0]
        families = {family["slug"]: family for family in group["families"]}
        self.assertEqual(group["subject_count"], 3)
        self.assertEqual((group["completed"], group["total"]), (1, 2))
        self.assertEqual(
            (families[canonical.family.slug]["completed"], families[canonical.family.slug]["total"]),
            (1, 1),
        )
        self.assertEqual(
            (families[second_family.slug]["completed"], families[second_family.slug]["total"]),
            (1, 2),
        )
        self.assertEqual(
            {row["prompt"].response_id for row in families[second_family.slug]["subjects"]},
            {canonical.response_id, separate.pk},
        )
        for family in families.values():
            self.assertTrue(all(
                row["prompt"].family.slug == family["slug"]
                and row["prompt"].theme_id == self.theme.pk
                for row in family["subjects"]
            ))

    def test_nested_family_labels_are_scoped_without_renaming_shared_families(self):
        canonical = self.response_card.response.prompts.get(is_canonical=True)
        other_theme = factories.make_theme("other-family-theme", task=self.task)
        Prompt.objects.create(
            content_key="test-prompt:scoped-family-label",
            theme=other_theme,
            family=canonical.family,
            response=canonical.response,
            number=1,
            text="Sujet du second thème",
        )
        original_name = canonical.family.name
        with patch(
            "study.views.library.catalogue.eo_tache_three_family_labels",
            return_value={(self.theme.slug, canonical.family.content_key): "Culture locale"},
        ):
            page = self.client.get(self._task_url("study:task_browse"), {"deduplicate": "0"})
        groups = {group["slug"]: group for group in page.context["subject_themes"]}
        self.assertEqual(groups[self.theme.slug]["families"][0]["name"], "Culture locale")
        self.assertEqual(groups[other_theme.slug]["families"][0]["name"], original_name)
        canonical.family.refresh_from_db()
        self.assertEqual(canonical.family.name, original_name)

    def test_subject_directory_searches_prompt_text_only(self):
        prompt = self.response_card.response.prompts.get(is_canonical=True)
        prompt.text = "Faut-il protéger le patrimoine local ?"
        prompt.save(update_fields=["text"])

        directory = self.client.get(self._task_url("study:task_browse"))
        matches = self.client.get(
            self._task_url("study:task_search"),
            {"q": "patrimoine", "scope": "subjects"},
        )
        phrase_only = self.client.get(
            self._task_url("study:task_search"),
            {"q": "oral-task-only", "scope": "subjects"},
        )

        self.assertContains(directory, "data-subject-directory-search")
        self.assertContains(directory, 'name="scope" value="subjects"')
        self.assertEqual(matches.context["subject_result_count"], 1)
        self.assertContains(matches, prompt.text)
        self.assertContains(matches, 'name="scope" value="subjects"')
        self.assertEqual(phrase_only.context["result_count"], 0)
        self.assertNotContains(
            phrase_only,
            'data-recall-controls="search-vocabulary-recall-catalog"',
        )

    def test_deduplicated_search_matches_aliases_without_merging_unrelated_text(self):
        canonical = self.response_card.response.prompts.get(is_canonical=True)
        alias = Prompt.objects.create(
            theme=canonical.theme,
            family=canonical.family,
            response=canonical.response,
            number=canonical.number + 1,
            text="dedup-alias-only",
            is_canonical=False,
            content_key="test:dedup-alias",
        )
        unrelated = factories.make_spine_card(theme=self.theme).response
        separate = unrelated.prompts.get(is_canonical=True)
        separate.text = alias.text
        separate.save(update_fields=["text"])
        page = self.client.get(self._task_url("study:task_search"), {
            "q": alias.text, "scope": "subjects",
        })
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["subject_result_count"], 2)
        self.assertEqual(
            {prompt.pk for prompt in page.context["prompt_results"]},
            {alias.pk, separate.pk},
        )
        empty = self.client.get(self._task_url("study:task_search"), {
            "q": "no-matching-sujet", "scope": "subjects", "deduplicate": "1",
        })
        self.assertEqual(empty.context["result_count"], 0)
        self.assertContains(empty, "data-subject-deduplication-toggle")

    def test_search_excludes_broad_retired_vocabulary_matches(self):
        prompt = self.response_card.response.prompts.get(is_canonical=True)
        for index in range(15):
            phrase = factories.make_phrase()
            phrase.english_cue = f"broad-search-match-{index}"
            phrase.save(update_fields=["english_cue"])
            phrase.source_prompts.add(prompt)

        response = self.client.get(
            self._task_url("study:task_search"),
            {"q": "broad-search-match"},
        )

        self.assertEqual(response.context["result_count"], 0)
        self.assertEqual(len(response.context["phrase_results"]), 0)
        self.assertFalse(response.context["results_truncated"])
        self.assertNotContains(response, "Les 12 premiers sont affichés")

    def test_task_progress_and_revisit_exclude_retired_phrase_cards(self):
        local_phrase = factories.make_phrase(tier="response")
        local_phrase.source_prompts.add(
            self.response_card.response.prompts.first()
        )
        local_card = factories.make_phrase_card(
            phrase=local_phrase,
            user=self.user,
        )
        srs.review(self.phrase_card, Rating.GOOD)
        srs.review(self.other_phrase_card, Rating.GOOD)
        self.phrase_card.needs_revisit = True
        self.phrase_card.revisit_added_at = timezone.now()
        self.phrase_card.save(
            update_fields=["needs_revisit", "revisit_added_at"]
        )
        self.other_phrase_card.needs_revisit = True
        self.other_phrase_card.revisit_added_at = timezone.now()
        self.other_phrase_card.save(
            update_fields=["needs_revisit", "revisit_added_at"]
        )
        local_card.needs_revisit = True
        local_card.revisit_added_at = timezone.now()
        local_card.save(
            update_fields=["needs_revisit", "revisit_added_at"]
        )

        stats_response = self.client.get(
            self._task_url("study:task_stats"),
        )
        revisit_response = self.client.get(
            self._task_url("study:task_revisit_list")
        )
        self.assertEqual(stats_response.context["total_reviews"], 0)
        self.assertEqual(revisit_response.context["revisit_count"], 0)
        self.assertContains(revisit_response, "Ma liste à revoir")
        self.assertNotContains(revisit_response, self.phrase.expression)
        self.assertNotContains(revisit_response, local_phrase.expression)
        self.assertNotContains(
            revisit_response,
            self.other_phrase.expression,
        )

    def test_task_progress_includes_response_practice_not_linked_expressions(self):
        now = timezone.now()
        self.phrase_card.state = CardState.REVIEW
        self.phrase_card.interval_days = 30
        self.phrase_card.started_at = now
        self.phrase_card.save(
            update_fields=["state", "interval_days", "started_at"]
        )

        linked_expression_only = self.client.get(
            self._task_url("study:task_detail"),
        )
        self.assertEqual(
            linked_expression_only.context["response_stats"]["progress"].started,
            0,
        )
        self.assertContains(linked_expression_only, "À commencer")

        self.response_card.state = CardState.REVIEW
        self.response_card.interval_days = 30
        self.response_card.started_at = now
        self.response_card.due = now - timedelta(minutes=1)
        self.response_card.save(
            update_fields=["state", "interval_days", "started_at", "due"]
        )
        direct_practice = self.client.get(
            self._task_url("study:task_detail"),
        )
        self.assertEqual(
            direct_practice.context["response_stats"]["progress"].started,
            1,
        )
        self.assertContains(direct_practice, "En cours")
        expression_hub = self.client.get(reverse("study:expression"))
        self.assertNotIn("response_due", expression_hub.context)
        self.assertNotContains(expression_hub, "Réponses à revoir")

    def test_retired_subject_vocabulary_does_not_affect_response_progress(self):
        prompt = self.response_card.response.prompts.get(is_canonical=True)
        subject_phrase = factories.make_phrase(tier="subject")
        subject_phrase.source_prompts.add(prompt)
        subject_card = factories.make_phrase_card(
            phrase=subject_phrase,
            user=self.user,
        )
        now = timezone.now()
        self.response_card.state = CardState.REVIEW
        self.response_card.started_at = now
        self.response_card.save(update_fields=["state", "started_at"])

        subject_page = self.client.get(
            response_detail_url(self.response_card.response),
        )
        self.assertEqual(
            subject_page.context["subject_progress"].status,
            "active",
        )
        self.assertIsNone(subject_page.context.get("vocabulary_batches"))
        self.assertEqual(subject_page.context["subject_progress"].vocabulary_total, 0)
        task_vocabulary = self.client.get(
            self._task_url("study:task_phrases"),
        )
        self.assertEqual(task_vocabulary.status_code, 404)
        browse = self.client.get(self._task_url("study:task_browse"))
        group = next(
            item
            for item in browse.context["subject_themes"]
            if item["slug"] == prompt.theme.slug
        )
        self.assertEqual(group["progress"].status, "active")

        subject_card.state = CardState.REVIEW
        subject_card.started_at = now
        subject_card.interval_days = 21
        subject_card.save(
            update_fields=["state", "started_at", "interval_days"]
        )

        completed_subject_page = self.client.get(
            response_detail_url(self.response_card.response),
        )
        self.assertIsNone(completed_subject_page.context.get("vocabulary_batches"))
        self.assertEqual(
            completed_subject_page.context["subject_progress"].vocabulary_total, 0,
        )
        completed_browse = self.client.get(
            self._task_url("study:task_browse"),
        )
        incomplete_theme = next(
            item
            for item in completed_browse.context["subject_themes"]
            if item["slug"] == self.theme.slug
        )
        self.assertEqual(incomplete_theme["progress"].status, "active")
        self.assertEqual(incomplete_theme["completed"], 0)
        completed_task_vocabulary = self.client.get(
            self._task_url("study:task_phrases"),
        )
        self.assertEqual(completed_task_vocabulary.status_code, 404)

        self.client.post(
            reverse(
                "study:subject_completion",
                args=[
                    self.part.slug,
                    self.task.slug,
                    self.response_card.response_id,
                ],
            ),
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        explicitly_completed_browse = self.client.get(
            self._task_url("study:task_browse"),
        )
        completed_theme = next(
            item
            for item in explicitly_completed_browse.context["subject_themes"]
            if item["slug"] == self.theme.slug
        )
        self.assertEqual(completed_theme["completed"], 1)

    def test_subject_completion_is_explicit_and_reversible(self):
        response = self.response_card.response
        prompt = response.prompts.get(is_canonical=True)
        completion_url = reverse(
            "study:subject_completion",
            args=[self.part.slug, self.task.slug, response.pk],
        )

        initial = self.client.get(response_detail_url(response))

        self.assertEqual(initial.context["subject_progress"].status, "new")
        self.assertFalse(
            initial.context["subject_progress"].explicitly_completed
        )
        self.assertContains(initial, "J’ai terminé ce sujet")
        self.assertContains(initial, 'aria-checked="false"')

        completed = self.client.post(
            completion_url,
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )

        self.assertEqual(completed.status_code, 200)
        self.assertTrue(completed.json()["completed"])
        self.assertEqual(completed.json()["subject"]["status"], "done")
        self.response_card.refresh_from_db()
        self.assertIsNotNone(self.response_card.subject_completed_at)

        theme_page = self.client.get(theme_detail_url(self.theme))
        family_page = self.client.get(
            subject_group_url(
                self.part.slug, self.task.slug, self.theme.slug, prompt.family.slug
            )
        )
        self.assertEqual(theme_page.context["subject_themes"][0]["completed"], 1)
        self.assertEqual(
            family_page.context["subject_themes"][0]["families"][0]["progress"].status,
            "done",
        )
        self.assertContains(theme_page, 'aria-checked="true"')

        cleared = self.client.post(
            completion_url,
            {"completed": "0"},
            HTTP_X_REQUESTED_WITH="fetch",
        )

        self.assertEqual(cleared.json()["subject"]["status"], "new")
        self.response_card.refresh_from_db()
        self.assertIsNone(self.response_card.subject_completed_at)

        self.response_card.response_practice_started_at = timezone.now()
        self.response_card.save(
            update_fields=["response_practice_started_at"]
        )
        self.client.post(
            completion_url,
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        active = self.client.post(
            completion_url,
            {"completed": "0"},
            HTTP_X_REQUESTED_WITH="fetch",
        )

        self.assertEqual(active.json()["subject"]["status"], "active")

    def test_suspended_retired_vocabulary_does_not_keep_subject_active(self):
        response = self.response_card.response
        prompt = response.prompts.get(is_canonical=True)
        subject_phrase = factories.make_phrase(tier="subject")
        subject_phrase.source_prompts.add(prompt)
        factories.make_phrase_card(
            phrase=subject_phrase,
            user=self.user,
            state=CardState.REVIEW,
            started_at=timezone.now(),
            suspended=True,
        )
        completion_url = reverse(
            "study:subject_completion",
            args=[self.part.slug, self.task.slug, response.pk],
        )
        self.client.post(
            completion_url,
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )

        cleared = self.client.post(
            completion_url,
            {"completed": "0"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        detail = self.client.get(response_detail_url(response))
        progress = detail.context["subject_progress"]

        self.assertEqual(cleared.json()["subject"]["status"], "new")
        self.assertFalse(progress.vocabulary_activity_started)
        self.assertEqual(progress.vocabulary_total, 0)
        self.assertEqual(progress.status, "new")

    def test_subject_completion_rejects_invalid_state_and_task(self):
        response = self.response_card.response
        completion_url = reverse(
            "study:subject_completion",
            args=[self.part.slug, self.task.slug, response.pk],
        )

        invalid = self.client.post(
            completion_url,
            {"completed": "yes"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(
            invalid.json()["error"],
            "État de progression invalide.",
        )

        other_task = factories.make_task(self.part, "tache-1")
        mismatched = self.client.post(
            reverse(
                "study:subject_completion",
                args=[self.part.slug, other_task.slug, response.pk],
            ),
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        self.assertEqual(mismatched.status_code, 404)
        self.response_card.refresh_from_db()
        self.assertIsNone(self.response_card.subject_completed_at)

    def test_stats_mastery_excludes_retired_vocabulary_tiers(self):
        local_phrase = factories.make_phrase(tier="subject")
        local_phrase.source_prompts.add(
            self.response_card.response.prompts.first()
        )
        factories.make_phrase_card(phrase=local_phrase, user=self.user)

        global_response = self.client.get(reverse("study:stats"))
        task_response = self.client.get(
            self._task_url("study:task_stats"),
        )

        self.assertEqual(
            global_response.context["overall"]["total"],
            Card.objects.current_content().filter(user=self.user).count(),
        )
        self.assertEqual(task_response.context["overall"]["total"], 1)

    def test_same_task_slug_in_another_part_does_not_leak(self):
        written_task = factories.make_task(
            factories.make_part("ee"),
            "tache-3",
        )
        written_theme = factories.make_theme(
            "technologie",
            task=written_task,
        )
        factories.make_spine_card(theme=written_theme)

        browse_response = self.client.get(
            self._task_url("study:task_browse")
        )
        stats_response = self.client.get(
            self._task_url("study:task_stats"),
        )
        self.assertEqual(
            [
                item["slug"]
                for item in browse_response.context["subject_themes"]
            ],
            [self.theme.slug],
        )
        self.assertNotIn(
            written_theme,
            [
                item["theme"]
                for item in stats_response.context["themes"]
            ],
        )

    def test_nested_family_group_keeps_the_originating_task_scope(self):
        shared_family = factories.make_family("shared-family")
        own = factories.make_spine_card(
            theme=self.theme,
            family=shared_family,
        )
        other = factories.make_spine_card(
            theme=factories.make_theme(
                "technologie",
                task=factories.make_task(
                    factories.make_part("ee"),
                    "tache-3",
                ),
            ),
            family=shared_family,
        )

        response = self.client.get(
            subject_group_url(
                self.part.slug, self.task.slug, self.theme.slug, shared_family.slug
            )
        )
        prompt_ids = {
            row["prompt"].id
            for group in response.context["subject_themes"]
            for family in group["families"]
            if family["slug"] == shared_family.slug
            for row in family["subjects"]
        }
        self.assertIn(own.response.prompts.get().id, prompt_ids)
        self.assertNotIn(other.response.prompts.get().id, prompt_ids)

    def test_task_streak_excludes_retired_vocabulary_review_logs(self):
        srs.review(self.phrase_card, Rating.GOOD)
        ReviewLog.objects.filter(card=self.phrase_card).update(
            reviewed_at=timezone.now() - timedelta(days=1)
        )
        self.phrase_card.suspended = True
        self.phrase_card.save(update_fields=["suspended"])
        srs.review(self.other_phrase_card, Rating.GOOD)

        response = self.client.get(
            self._task_url("study:task_stats"),
        )
        self.assertEqual(response.context["streak"], 0)

    def test_removed_oral_review_hub_preserves_saved_session_and_direct_practice(self):
        session = ReviewSession.load(self.user)
        session.current_card = self.response_card
        session.scope = {
            "kind": "spine",
            "part": self.part.slug,
            "task": self.task.slug,
        }
        session.save(update_fields=["current_card", "scope"])

        response = self.client.get(
            "/expression/orale/tache-3/revision/"
        )
        self.assertEqual(response.status_code, 404)
        session.refresh_from_db()
        self.assertEqual(session.current_card_id, self.response_card.pk)
        self.assertEqual(
            session.scope,
            {"kind": "spine", "part": self.part.slug, "task": self.task.slug},
        )
        for url in (
            self._task_url("study:task_detail"),
            self._task_url("study:task_browse"),
            response_detail_url(self.response_card.response),
        ):
            page = self.client.get(url)
            self.assertNotContains(
                page, 'href="/expression/orale/tache-3/revision/"'
            )
            self.assertNotContains(page, ">Pratiquer</a>")
        practice = self.client.get(
            self._task_url("study:task_review"), {"kind": "spine"}
        )
        self.assertEqual(practice.status_code, 200)
        self.assertTemplateUsed(practice, "study/review/review.html")

    def test_primary_navigation_resolves_same_slug_task_by_part(self):
        written_task = factories.make_task(
            factories.make_part("ee"),
            "tache-3",
        )
        self.task.name = "Parcours oral"
        self.task.save(update_fields=["name"])
        written_task.name = "Parcours écrit"
        written_task.save(update_fields=["name"])

        response = self.client.get(
            reverse(
                "study:task_detail",
                args=[written_task.part.slug, written_task.slug],
            )
        )
        self.assertEqual(response.context["content_task"], written_task)
        self.assertContains(response, "Parcours écrit")
        practice = self.client.get(
            reverse(
                "study:task_review_hub",
                args=[written_task.part.slug, written_task.slug],
            )
        )
        self.assertEqual(practice.status_code, 404)


class CategoryBatchViewsTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("batcher")
        self.client.force_login(self.user)
        task = factories.make_task(factories.make_part("eo"), "tache-4")
        self.response = factories.make_response(
            theme=factories.make_theme("batch-vocabulary", task=task),
        )
        self.prompt = self.response.prompts.get(is_canonical=True)
        self.task = self.prompt.theme.task
        self.part = self.task.part
        first = factories.make_phrase_card(user=self.user)
        first.phrase.source_prompts.add(self.prompt)
        self.category = first.phrase.category
        first_recognition = factories.make_phrase_card(
            phrase=first.phrase,
            user=self.user,
            card_type=CardType.PHRASE_RECOGNITION,
        )
        self.phrase_pairs = [(first, first_recognition)]
        for _ in range(15):
            phrase = factories.make_phrase(category=self.category)
            phrase.source_prompts.add(self.prompt)
            self.phrase_pairs.append(
                (
                    factories.make_phrase_card(phrase=phrase, user=self.user),
                    factories.make_phrase_card(
                        phrase=phrase,
                        user=self.user,
                        card_type=CardType.PHRASE_RECOGNITION,
                    ),
                )
            )
        self.phrase_cards = [
            card for pair in self.phrase_pairs for card in pair
        ]

    def _category_url(self):
        return reverse(
            "study:task_vocabulary_category",
            args=[self.part.slug, self.task.slug, self.category.slug],
        )

    def test_expression_category_displays_ten_expression_lots(self):
        response = self.client.get(self._category_url())

        self.assertEqual(len(response.context["review_batches"]), 2)
        self.assertEqual(
            response.context["review_batches"][0]["phrase_count"],
            10,
        )
        self.assertEqual(
            response.context["review_batches"][1]["phrase_count"],
            6,
        )
        self.assertEqual(
            [batch["card_count"] for batch in response.context["review_batches"]],
            [20, 12],
        )
        self.assertTemplateUsed(response, "study/review/partials/review_batches.html")
        self.assertContains(response, "Lots guidés")
        self.assertContains(response, "Lot 02")
        self.assertContains(response, "batch=2")
        self.assertContains(
            response,
            'data-recall-controls="vocabulary-recall-catalog"',
            count=1,
        )
        self.assertContains(response, 'data-recall-cell="french"', count=16)
        self.assertContains(response, 'data-recall-cell="meaning"', count=16)

    def test_shared_category_does_not_mix_in_response_vocabulary(self):
        local_phrase = factories.make_phrase(
            category=self.category,
            tier="response",
        )
        local_phrase.english_cue = "response-only-vocabulary"
        local_phrase.save(update_fields=["english_cue"])
        factories.make_phrase_card(
            phrase=local_phrase,
            user=self.user,
        )

        response = self.client.get(self._category_url())

        self.assertEqual(response.context["phrase_count"], 16)
        self.assertEqual(
            [
                batch["phrase_count"]
                for batch in response.context["review_batches"]
            ],
            [10, 6],
        )
        self.assertNotContains(response, "response-only-vocabulary")

    def test_category_batch_review_selects_only_that_lot(self):
        params = {
            "kind": "phrase",
            "category": self.category.slug,
            "batch": "2",
        }
        page = self.client.get(reverse("study:review"), params)
        state = self.client.get(reverse("study:review_next"), params).json()

        self.assertContains(page, "Lot 2")
        self.assertEqual(state["card_id"], self.phrase_pairs[10][0].id)
        self.assertEqual(state["counts"]["new_available"], 12)

    def test_category_lots_open_tables_with_both_card_types_deduplicated(self):
        assert_vocabulary_lot_tables(
            self, self._category_url(),
            {
                "part": self.part.slug, "task": self.task.slug,
                "kind": "phrase", "category": self.category.slug,
            },
            "grouped",
        )
        for batch in ("0", "3", "", ["1", "2"]):
            self.assertEqual(self.client.get(self._category_url(), {"batch": batch}).status_code, 404)

    def test_batch_cards_show_in_progress_and_completed_states(self):
        future = timezone.now() + timedelta(days=5)
        first_batch = [
            card for pair in self.phrase_pairs[:10] for card in pair
        ]
        first_batch[0].state = CardState.LEARNING
        first_batch[0].due = future
        first_batch[0].save(update_fields=["state", "due"])

        in_progress = self.client.get(self._category_url())

        self.assertEqual(
            in_progress.context["review_batches"][0]["status"],
            "in-progress",
        )
        self.assertContains(in_progress, "En cours")

        Card.objects.filter(
            pk__in=[card.pk for card in first_batch]
        ).update(state=CardState.REVIEW, due=future)
        complete = self.client.get(self._category_url())

        completed_batch = complete.context["review_batches"][0]
        self.assertEqual(completed_batch["status"], "complete")
        self.assertEqual(completed_batch["seen_count"], 10)
        self.assertFalse(completed_batch["can_review"])
        self.assertContains(complete, "Terminé")

    def test_expression_lot_completion_stays_visible_on_its_category_page(self):
        self.category.name = "Nuancer et comparer"
        self.category.save(update_fields=["name"])
        for production, _recognition in self.phrase_pairs:
            production.phrase.source_prompts.add(self.prompt)
        future = timezone.now() + timedelta(days=5)
        first_batch_ids = [
            card.pk
            for pair in self.phrase_pairs[:10]
            for card in pair
        ]
        Card.objects.filter(pk__in=first_batch_ids).update(
            state=CardState.REVIEW,
            due=future,
        )
        in_progress = self.client.get(self._category_url())
        self.assertEqual(
            in_progress.context["collection_progress"].status,
            "active",
        )
        self.assertEqual(
            in_progress.context["collection_progress"].completed,
            1,
        )
        self.assertEqual(
            in_progress.context["collection_progress"].total,
            2,
        )

        Card.objects.filter(pk__in=[card.pk for card in self.phrase_cards]).update(
            state=CardState.REVIEW,
            due=future,
        )
        completed = self.client.get(self._category_url())
        self.assertEqual(
            completed.context["collection_progress"].status,
            "done",
        )
        self.assertEqual(
            completed.context["collection_progress"].completed,
            2,
        )

    def test_suspended_lot_is_browsable_without_practice(self):
        Card.objects.filter(
            pk__in=[
                card.pk for pair in self.phrase_pairs[:10] for card in pair
            ]
        ).update(suspended=True)

        response = self.client.get(self._category_url())

        first_batch = response.context["review_batches"][0]
        self.assertEqual(first_batch["status"], "unavailable")
        self.assertFalse(first_batch["can_review"])
        page = self.client.get(response.context["vocabulary_lots"][0]["table_url"])
        self.assertEqual(page.context["catalog_phrase_count"], 10)
        self.assertContains(page, 'disabled title=')
        self.assertContains(response, "Suspendu")

    def test_finished_batch_offers_the_next_available_lot(self):
        response = self.client.get(
            reverse("study:review"),
            {
                "kind": "phrase",
                "category": self.category.slug,
                "batch": "1",
            },
        )

        self.assertEqual(response.context["next_batch"]["number"], 2)
        self.assertContains(response, "Passer au lot 2")
        self.assertContains(response, "Voir tous les lots")
        self.assertContains(response, "batch=2")

    def test_response_theme_review_keeps_fifteen_card_lots(self):
        from study.views.helpers import _review_batches

        theme = factories.make_theme(
            "education",
            task=factories.make_task(),
        )
        for _ in range(16):
            factories.make_spine_card(theme=theme, user=self.user)

        batches = _review_batches(
            {"part": "eo", "task": "tache-3", "kind": "spine", "theme": theme.slug},
            self.user,
        )

        self.assertEqual(len(batches), 2)
        self.assertEqual(
            [batch["card_count"] for batch in batches],
            [15, 1],
        )

    def test_response_sheet_splits_local_vocabulary_into_expression_lots(self):
        response = factories.make_response(theme=self.response.theme)
        prompt = response.prompts.first()
        for _ in range(16):
            phrase = factories.make_phrase(tier="response")
            phrase.source_prompts.add(prompt)
            factories.make_phrase_card(
                phrase=phrase,
                user=self.user,
            )

        page = self.client.get(
            response_detail_url(response)
        )

        self.assertEqual(
            [
                batch["phrase_count"]
                for batch in page.context["phrase_batches"]
            ],
            [10, 6],
        )
        self.assertContains(page, "Lot 1 · 10 expressions")
        self.assertContains(page, "Lot 2 · 6 expressions")
        self.assertContains(
            page,
            'data-recall-controls="response-related-vocabulary-recall-catalog"',
            count=1,
        )
        self.assertContains(page, 'data-recall-cell="french"', count=16)
        self.assertContains(page, 'data-recall-cell="meaning"', count=16)

    def test_linked_expression_study_does_not_start_its_responses(self):
        response = factories.make_response(theme=self.response.theme)
        other_response = factories.make_response(theme=self.response.theme)
        response_card = Card.objects.create(
            user=self.user,
            card_type=CardType.SPINE,
            response=response,
        )
        other_response_card = Card.objects.create(
            user=self.user,
            card_type=CardType.SPINE,
            response=other_response,
        )
        phrase = factories.make_phrase(tier="response")
        phrase.source_prompts.add(
            response.prompts.get(is_canonical=True),
            other_response.prompts.get(is_canonical=True),
        )
        phrase_card = factories.make_phrase_card(
            phrase=phrase,
            user=self.user,
        )

        state = self.client.get(
            reverse("study:review_next"),
            {
                "kind": "phrase",
                "response": str(response.pk),
            },
        ).json()

        phrase_card.refresh_from_db()
        response_card.refresh_from_db()
        other_response_card.refresh_from_db()
        self.assertEqual(state["card_id"], phrase_card.pk)
        self.assertIsNotNone(phrase_card.started_at)
        self.assertIsNone(response_card.started_at)
        self.assertIsNone(other_response_card.started_at)
        detail = self.client.get(response_detail_url(response))
        self.assertEqual(detail.context["subject_progress"].status, "new")

    def test_response_sheet_offers_five_ten_card_subject_vocabulary_lots(self):
        response = factories.make_response(theme=self.response.theme)
        prompt = response.prompts.first()
        spine_card = Card.objects.create(
            user=self.user,
            card_type=CardType.SPINE,
            response=response,
        )
        lot_categories = [
            PhraseCategory.objects.create(
                slug=f"subject-lot-{index}",
                name=name,
                content_key=f"test-category:subject-lot-{index}",
                order=index,
            )
            for index, name in enumerate(
                (
                    "Mots clés du sujet",
                    "Collocations du sujet",
                    "Expressions du sujet",
                    "Tournures pour l'oral",
                    "Phrases modèles",
                ),
                start=1,
            )
        ]
        vocabulary_cards = []
        for index in range(50):
            phrase = factories.make_phrase(
                category=lot_categories[index // 10],
                tier="subject",
                lot_order=index + 1,
            )
            phrase.source_prompts.add(prompt)
            vocabulary_cards.append(
                factories.make_phrase_card(
                    phrase=phrase,
                    user=self.user,
                )
            )

        page = self.client.get(
            response_detail_url(response)
        )

        self.assertEqual(page.context["vocabulary_count"], 50)
        self.assertEqual(len(page.context["subject_vocabulary"]), 10)
        self.assertEqual(
            [
                batch["phrase_count"]
                for batch in page.context["vocabulary_batches"]
            ],
            [10, 10, 10, 10, 10],
        )
        self.assertNotContains(page, "Pratiquer les vocabs")
        self.assertNotIn("vocabulary_review_url", page.context)
        self.assertContains(
            page,
            'data-recall-controls="response-subject-vocabulary-recall-catalog"',
            count=1,
        )
        self.assertContains(page, 'data-recall-cell="french"', count=10)
        self.assertContains(page, 'data-recall-cell="meaning"', count=10)
        self.assertContains(
            page,
            f"kind=vocab&amp;response={response.pk}&amp;batch=1",
        )
        self.assertContains(
            page,
            'class="response-batches response-batches--vocabulary"',
        )
        self.assertContains(
            page,
            'class="response-batch response-batch--featured"',
            count=1,
        )
        self.assertContains(page, "Lot 5 · Phrases modèles · 10 vocabs")
        final_review = self.client.get(
            page.context["vocabulary_batches"][-1]["review_url"]
        )
        subject_url = response_detail_url(response)
        self.assertIsNone(final_review.context["next_batch"])
        self.assertEqual(
            final_review.context["subject_return_url"],
            subject_url,
        )
        self.assertEqual(
            final_review.context["vocabulary_lots_url"],
            f"{subject_url}#subject-vocabulary",
        )
        self.assertContains(final_review, "Retour au sujet")
        self.assertContains(final_review, "Voir les lots")
        self.assertContains(
            final_review,
            f'href="{subject_url}#subject-vocabulary"',
        )
        self.assertNotContains(final_review, "Retour à l'accueil")
        state = self.client.get(
            reverse("study:review_next"),
            {
                "kind": "vocab",
                "response": str(response.pk),
                "batch": "1",
            },
        ).json()
        self.assertIn("Vocabulaire du sujet", state["front_html"])
        self.assertIn("Produisez le mot", state["front_html"])
        self.assertIn("Réponse française", state["back_html"])
        spine_card.refresh_from_db()
        vocabulary_cards[0].refresh_from_db()
        self.assertIsNone(spine_card.started_at)
        self.assertIsNotNone(vocabulary_cards[0].started_at)

        in_progress = self.client.get(
            response_detail_url(response)
        )
        self.assertEqual(
            in_progress.context["subject_progress"].status,
            "active",
        )
        self.assertEqual(
            in_progress.context["vocabulary_batches"][0]["status"],
            "in-progress",
        )
        self.assertContains(in_progress, "En cours")

        directory = self.client.get(
            reverse(
                "study:task_phrases",
                args=[
                    response.theme.task.part.slug,
                    response.theme.task.slug,
                ],
            )
        )
        self.assertEqual(directory.context["phrase_count"], 0)
        self.assertNotContains(
            directory,
            vocabulary_cards[0].phrase.expression,
        )

        now = timezone.now()
        future = now + timedelta(days=5)
        for vocabulary_card in vocabulary_cards:
            vocabulary_card.state = CardState.REVIEW
            vocabulary_card.interval_days = 21
            vocabulary_card.started_at = now
            vocabulary_card.due = future
        Card.objects.bulk_update(
            vocabulary_cards,
            ["state", "interval_days", "started_at", "due"],
        )

        completed = self.client.get(response_detail_url(response))
        self.assertEqual(completed.context["subject_progress"].status, "active")
        self.assertEqual(completed.context["subject_progress"].label, "En cours")
        self.assertEqual(
            [batch["status"] for batch in completed.context["vocabulary_batches"]],
            ["complete"] * 5,
        )
        self.assertEqual(
            completed.context["vocabulary_batch_progress"].status,
            "done",
        )
        self.assertContains(
            completed,
            "response-batch--done response-batch--disabled",
            count=5,
        )


class SubjectSelectionRoutingTests(SimpleTestCase):
    def test_selection_preserves_other_parameters_and_fragments(self):
        url = "/sujets/1/?saved=1&tag=a&tag=b#answer"
        request = RequestFactory().get("/", {"deduplicate": "0"})
        selected = subject_selection_url(url, request)
        self.assertEqual(selected, "/sujets/1/?saved=1&tag=a&tag=b&deduplicate=0#answer")
        self.assertEqual(subject_selection_url(selected, request), selected)
        self.assertEqual(subject_selection_url(selected, RequestFactory().get("/")), url)


class ResponsePromptNavigationTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("prompt-navigator")
        self.client.force_login(self.user)
        self.part = factories.make_part()
        self.task = factories.make_task(part=self.part)
        self.first_theme = factories.make_theme(
            "navigation-premier",
            order=1,
            task=self.task,
        )
        self.second_theme = factories.make_theme(
            "navigation-second",
            order=2,
            task=self.task,
        )
        self.family = factories.make_family("navigation")
        self.first_response = factories.make_response(
            theme=self.first_theme,
            family=self.family,
        )
        self.middle_response = factories.make_response(
            theme=self.first_theme,
            family=self.family,
        )
        self.last_response = factories.make_response(
            theme=self.first_theme,
            family=self.family,
        )
        self.first_prompt = self._update_prompt(
            self.first_response,
            number=1,
            text="Premier sujet de navigation ?",
        )
        self.middle_prompt = self._update_prompt(
            self.middle_response,
            number=2,
            text="Sujet central de navigation ?",
        )
        self.last_prompt = self._update_prompt(
            self.last_response,
            number=3,
            text="Dernier sujet de navigation ?",
        )

    @staticmethod
    def _update_prompt(response, *, number, text):
        prompt = response.prompts.get(is_canonical=True)
        prompt.number = number
        prompt.text = text
        prompt.save(update_fields=["number", "text"])
        return prompt

    @staticmethod
    def _detail_url(prompt):
        return prompt_detail_url(prompt)

    def test_previous_and_next_follow_prompt_order_within_theme(self):
        page = self.client.get(self._detail_url(self.middle_prompt))

        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["selected_prompt"], self.middle_prompt)
        self.assertEqual(page.context["previous_prompt"], self.first_prompt)
        self.assertEqual(page.context["next_prompt"], self.last_prompt)
        self.assertEqual(page.context["prompt_position"], 2)
        self.assertEqual(page.context["prompt_total"], 3)
        self.assertContains(
            page,
            f'<h1 class="detail-prompt">{self.middle_prompt.text}</h1>',
            html=True,
        )
        self.assertContains(
            page, f'href="{self._detail_url(self.first_prompt)}" rel="prev"', count=2,
        )
        self.assertContains(
            page, f'href="{self._detail_url(self.last_prompt)}" rel="next"', count=2,
        )
        self.assertContains(
            page,
            'data-short-label="Sujet 2 sur 3" selected',
            count=2,
        )
        self.assertContains(page, "data-custom-select data-subject-select", count=2)
        self.assertContains(page, "prompt-nav--subject", count=2)
        self.assertContains(
            page,
            f'aria-label="Sujet précédent : {self.first_prompt.text}"',
            count=2,
        )
        self.assertContains(
            page,
            f'aria-label="Sujet suivant : {self.last_prompt.text}"',
            count=2,
        )

    def test_subject_picker_groups_only_active_subjects_in_the_selected_theme(self):
        later_family = factories.make_family("navigation-later-subtheme")
        later_family.order = self.family.order + 1
        later_family.save(update_fields=["order"])
        later = factories.make_response(theme=self.first_theme, family=later_family)
        later_prompt = later.prompts.get(is_canonical=True)
        factories.make_response(theme=self.second_theme, family=self.family)
        inactive_response = factories.make_response(
            theme=self.first_theme, family=self.family,
        )
        inactive_response.is_active = False
        inactive_response.save(update_fields=["is_active"])
        inactive_prompt = factories.make_response(
            theme=self.first_theme, family=self.family,
        ).prompts.get(is_canonical=True)
        inactive_prompt.is_active = False
        inactive_prompt.save(update_fields=["is_active"])

        page = self.client.get(self._detail_url(self.middle_prompt))

        choices = page.context["prompt_choices"]
        self.assertEqual(
            [choice["prompt"] for choice in choices],
            [self.first_prompt, self.middle_prompt, self.last_prompt, later_prompt],
        )
        self.assertEqual([choice["position"] for choice in choices], [1, 2, 3, 4])
        self.assertEqual(
            [choice["selected"] for choice in choices], [False, True, False, False],
        )
        self.assertEqual(
            [choice["url"] for choice in choices],
            [self._detail_url(choice["prompt"]) for choice in choices],
        )
        for family in (self.family, later_family):
            self.assertContains(page, f'<optgroup label="{family.name}">', count=2)
        self.assertContains(page, 'for="prompt-select-top"', count=1)
        self.assertContains(page, 'for="prompt-select-bottom"', count=1)

    def test_other_tasks_keep_the_position_pill(self):
        task = factories.make_task(self.part, "tache-1")
        theme = factories.make_theme("navigation-eo1", task=task)
        prompt = factories.make_response(theme=theme).prompts.get(is_canonical=True)

        page = self.client.get(self._detail_url(prompt))

        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["prompt_choices"], [])
        self.assertNotContains(page, "data-subject-select")
        self.assertContains(
            page,
            '<span class="prompt-nav__position"><span>Sujet</span>'
            "<strong>1</strong><span>sur 1</span></span>",
            count=2,
            html=True,
        )

    def test_ee3_subject_picker_keeps_theme_prompt_order_and_alias_identity(self):
        part = factories.make_part("ee")
        task = factories.make_task(part, "tache-3")
        theme = factories.make_theme("navigation-ee3", task=task)
        later_family = factories.make_family("navigation-ee3-later")
        later_family.order = self.family.order + 1
        later_family.save(update_fields=["order"])
        first = self._update_prompt(
            factories.make_response(theme=theme, family=later_family),
            number=1, text="Premier sujet écrit ?",
        )
        second = self._update_prompt(
            factories.make_response(theme=theme, family=self.family),
            number=2, text="Deuxième sujet écrit ?",
        )
        alias = Prompt.objects.create(
            content_key="test-prompt:navigation-ee3-alias",
            response=first.response, theme=theme, family=self.family,
            number=3, text="Autre consigne du premier sujet écrit ?",
        )
        other_theme = factories.make_theme("navigation-ee3-other", task=task)
        factories.make_response(theme=other_theme)
        inactive = factories.make_response(theme=theme)
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])

        for selection, expected, position in (
            ({}, [first, second], 1),
            ({"deduplicate": "0"}, [first, second, alias], 3),
        ):
            with self.subTest(selection=selection):
                page = self.client.get(self._detail_url(alias), selection)
                choices = page.context["prompt_choices"]
                self.assertEqual(page.context["selected_prompt"], alias)
                self.assertEqual(page.context["prompt_position"], position)
                self.assertEqual(page.context["prompt_total"], len(expected))
                self.assertEqual([choice["prompt"] for choice in choices], expected)
                self.assertEqual(
                    [choice["label"] for choice in choices],
                    [prompt.text for prompt in expected],
                )
                self.assertEqual(
                    [choice["selected"] for choice in choices],
                    [number == position for number in range(1, len(expected) + 1)],
                )
                self.assertTrue(all(choice["group"] is None for choice in choices))
                self.assertEqual(
                    [choice["url"] for choice in choices],
                    [
                        self._detail_url(prompt) + ("?deduplicate=0" if selection else "")
                        for prompt in expected
                    ],
                )
                self.assertContains(page, "data-subject-select", count=2)
                self.assertNotContains(page, "<optgroup")

    def test_top_navigation_sits_above_the_prompt_card(self):
        rendered = self.client.get(self._detail_url(self.middle_prompt)).content.decode()

        top_navigation = rendered.index('class="prompt-nav prompt-nav--subject"')
        prompt_card = rendered.index('<div class="detail-head">')
        bottom_navigation = rendered.index("prompt-nav--bottom")
        self.assertLess(top_navigation, prompt_card)
        self.assertLess(prompt_card, bottom_navigation)

    def test_navigation_has_correct_first_and_last_boundaries(self):
        first_page = self.client.get(self._detail_url(self.first_prompt))
        last_page = self.client.get(self._detail_url(self.last_prompt))

        self.assertIsNone(first_page.context["previous_prompt"])
        self.assertEqual(first_page.context["next_prompt"], self.middle_prompt)
        self.assertEqual(
            last_page.context["previous_prompt"],
            self.middle_prompt,
        )
        self.assertIsNone(last_page.context["next_prompt"])

    def test_theme_boundary_navigation_skips_empty_and_inactive_themes(self):
        self.second_theme.order = 4
        self.second_theme.save(update_fields=["order"])
        factories.make_theme("navigation-empty", order=2, task=self.task)
        inactive = factories.make_theme("navigation-inactive", order=3, task=self.task)
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        factories.make_response(theme=inactive, family=self.family)
        following = factories.make_response(theme=self.second_theme, family=self.family)
        first = following.prompts.get(is_canonical=True)
        end = self.client.get(self._detail_url(self.last_prompt))
        start = self.client.get(self._detail_url(first))
        self.assertEqual(end.context["theme_navigation"]["next"]["url"], self._detail_url(first))
        self.assertEqual(start.context["theme_navigation"]["previous"]["url"], self._detail_url(self.first_prompt))
        self.assertContains(end, "prompt-nav__link--theme", count=2)
        self.assertNotIn("next", start.context["theme_navigation"])
        middle = self.client.get(self._detail_url(self.middle_prompt))
        self.assertNotContains(middle, "prompt-nav__link--theme")

    def test_alias_navigation_uses_group_position_and_keeps_publication_opt_out(self):
        alias = Prompt.objects.create(
            content_key="test-prompt:navigation-same-theme-alias",
            response=self.middle_response,
            theme=self.first_theme,
            family=self.family,
            number=4,
            text="Autre consigne du sujet central ?",
        )
        url = self._detail_url(alias)
        page = self.client.get(url)
        self.assertEqual(page.context["selected_prompt"], alias)
        self.assertEqual(page.context["prompt_position"], 2)
        self.assertEqual(page.context["prompt_total"], 3)
        self.assertEqual(page.context["previous_prompt"], self.first_prompt)
        self.assertEqual(page.context["next_prompt"], self.last_prompt)
        self.assertContains(page, f'<h1 class="detail-prompt">{alias.text}</h1>', html=True)
        choices = page.context["prompt_choices"]
        self.assertEqual(len(choices), 3)
        selected = [choice for choice in choices if choice["selected"]]
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["prompt"], self.middle_prompt)
        self.assertEqual(selected[0]["position"], 2)

        all_page = self.client.get(url, {"deduplicate": "0"})
        self.assertEqual(all_page.context["prompt_position"], 4)
        self.assertEqual(all_page.context["prompt_total"], 4)
        self.assertEqual(all_page.context["previous_prompt"], self.last_prompt)
        self.assertIsNone(all_page.context["next_prompt"])
        all_choices = all_page.context["prompt_choices"]
        self.assertEqual(len(all_choices), 4)
        self.assertEqual(
            [choice["prompt"] for choice in all_choices if choice["selected"]], [alias],
        )
        self.assertTrue(all(choice["url"].endswith("?deduplicate=0") for choice in all_choices))
        self.assertContains(
            all_page, f'href="{self._detail_url(self.last_prompt)}?deduplicate=0"', count=2,
        )
        self.assertContains(
            all_page,
            f'href="{reverse("study:task_browse", args=["eo", "tache-3"])}'
            f'?deduplicate=0#theme-{self.first_theme.slug}"',
        )

    def test_deduplication_uses_first_nested_family_representative(self):
        self.family.order = 2
        self.family.save(update_fields=["order"])
        earlier_family = factories.make_family("earlier-family")
        earlier_family.order = 1
        earlier_family.save(update_fields=["order"])
        alias = Prompt.objects.create(
            content_key="test-prompt:navigation-earlier-family",
            response=self.middle_response,
            theme=self.first_theme,
            family=earlier_family,
            number=4,
            text="Première version dans l'ordre des sous-thèmes ?",
        )
        page = self.client.get(self._detail_url(self.middle_prompt))
        self.assertEqual(page.context["selected_prompt"], self.middle_prompt)
        self.assertEqual(page.context["prompt_position"], 1)
        self.assertEqual(page.context["prompt_total"], 3)
        self.assertIsNone(page.context["previous_prompt"])
        self.assertEqual(page.context["next_prompt"], self.first_prompt)
        self.assertEqual(
            [choice["prompt"] for choice in page.context["prompt_choices"]],
            [alias, self.first_prompt, self.last_prompt],
        )
        self.assertTrue(page.context["prompt_choices"][0]["selected"])
        next_page = self.client.get(self._detail_url(self.first_prompt))
        self.assertEqual(next_page.context["previous_prompt"], alias)

    def test_alias_prompt_keeps_its_heading_theme_family_and_links(self):
        alias_family = factories.make_family("navigation-alias")
        alias = Prompt.objects.create(
            content_key="test-prompt:navigation-alias",
            response=self.first_response,
            theme=self.second_theme,
            family=alias_family,
            number=1,
            text="Sujet équivalent dans le second thème ?",
            is_canonical=False,
        )
        phrase = factories.make_phrase()
        phrase.source_prompts.add(alias)

        page = self.client.get(self._detail_url(alias))

        self.assertEqual(page.status_code, 200)
        self.assertNotEqual(
            self._detail_url(alias),
            self._detail_url(self.first_prompt),
        )
        self.assertEqual(
            self._detail_url(alias),
            f"/expression/orale/tache-3/sujets/{alias.pk}/",
        )
        self.assertEqual(page.context["selected_prompt"], alias)
        self.assertEqual(page.context["task"], self.task)
        self.assertEqual(page.context["part"], self.part)
        self.assertIsNone(page.context["previous_prompt"])
        self.assertIsNone(page.context["next_prompt"])
        self.assertEqual(page.context["prompt_position"], 1)
        self.assertEqual(page.context["prompt_total"], 1)
        self.assertEqual(
            [choice["prompt"] for choice in page.context["prompt_choices"]], [alias],
        )
        self.assertContains(
            page,
            f'<h1 class="detail-prompt">{alias.text}</h1>',
            html=True,
        )
        self.assertContains(page, self.second_theme.display_name)
        self.assertContains(page, alias_family.name)

        theme_page = self.client.get(
            theme_detail_url(self.second_theme), {"deduplicate": "0"}
        )
        family_page = self.client.get(
            subject_group_url(
                self.part.slug, self.task.slug, self.second_theme.slug, alias_family.slug
            ),
            {"deduplicate": "0"},
        )
        search_page = self.client.get(
            reverse("study:search"),
            {"q": "équivalent"},
        )
        phrases_page = self.client.get(
            reverse(
                "study:task_vocabulary_category",
                args=[self.part.slug, self.task.slug, phrase.category.slug],
            ),
        )
        for origin_page in (
            theme_page,
            family_page,
            search_page,
        ):
            self.assertContains(origin_page, self._detail_url(alias))
        self.assertEqual(phrases_page.status_code, 404)

    def test_unknown_or_mismatched_prompt_path_is_rejected(self):
        invalid = self.client.get(
            f"/{self.part.slug}/{self.task.slug}/sujets/not-an-id/"
        )
        mismatched = self.client.get(
            reverse(
                "study:response_detail",
                args=["ee", self.task.slug, self.first_prompt.pk],
            ),
        )

        self.assertEqual(invalid.status_code, 404)
        self.assertEqual(mismatched.status_code, 404)


class ReviewFlowTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("reviewer")
        self.client.force_login(self.user)
        s = Settings.load(self.user)
        s.new_cards_per_day = 10
        s.max_reviews_per_day = 100
        s.save()
        self.card = factories.make_spine_card()

    def _present(self, query=""):
        r = self.client.get(reverse("study:review_next") + query)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["done"])
        return r.json()

    def test_presenting_a_response_starts_its_subject_material(self):
        state = self._present(
            f"?kind=spine&response={self.card.response_id}"
        )

        self.card.refresh_from_db()
        self.assertEqual(state["card_id"], self.card.pk)
        self.assertIsNotNone(self.card.started_at)
        self.assertIsNotNone(self.card.response_practice_started_at)
        self.assertEqual(self.card.state, CardState.NEW)
        self.assertIn("En cours", state["front_html"])

        response_page = self.client.get(
            response_detail_url(self.card.response)
        )
        self.assertContains(
            response_page,
            '<span class="progress-status progress-status--active" '
            f'data-subject-progress-status="{self.card.response_id}">'
            "En cours</span>",
            html=True,
        )
        theme_page = self.client.get(
            theme_detail_url(self.card.response.theme),
        )
        self.assertEqual(
            theme_page.context["subject_themes"][0]["progress"].status,
            "active",
        )

    def test_legacy_inferred_start_does_not_count_as_response_practice(self):
        self.card.started_at = timezone.now()
        self.card.save(update_fields=["started_at"])

        response_page = self.client.get(
            response_detail_url(self.card.response),
        )

        progress = response_page.context["subject_progress"]
        self.assertFalse(progress.response_practice_started)
        self.assertEqual(progress.status, "new")
        self.assertNotContains(response_page, "Commencée")
        theme_page = self.client.get(
            theme_detail_url(self.card.response.theme),
        )
        self.assertEqual(
            theme_page.context["subject_themes"][0]["progress"].status,
            "new",
        )

    def test_mature_response_practice_does_not_complete_subject_material(self):
        self.card.state = CardState.REVIEW
        self.card.interval_days = 21
        self.card.started_at = timezone.now()
        self.card.save(
            update_fields=["state", "interval_days", "started_at"]
        )

        response_page = self.client.get(
            response_detail_url(self.card.response)
        )

        self.assertContains(
            response_page,
            '<span class="progress-status progress-status--active" '
            f'data-subject-progress-status="{self.card.response_id}">'
            "En cours</span>",
            html=True,
        )

    def test_suspended_subject_vocabulary_does_not_block_vocabulary_completion(self):
        active_task = factories.make_task(factories.make_part("eo"), "tache-4")
        theme = self.card.response.theme
        theme.task = active_task
        theme.save(update_fields=["task"])
        prompt = self.card.response.prompts.get(is_canonical=True)
        active_phrase = factories.make_phrase(tier="subject")
        active_phrase.source_prompts.add(prompt)
        active_card = factories.make_phrase_card(
            phrase=active_phrase,
            user=self.user,
            state=CardState.REVIEW,
        )
        suspended_phrase = factories.make_phrase(tier="subject")
        suspended_phrase.source_prompts.add(prompt)
        factories.make_phrase_card(
            phrase=suspended_phrase,
            user=self.user,
            suspended=True,
        )

        response_page = self.client.get(
            response_detail_url(self.card.response),
        )

        progress = response_page.context["subject_progress"]
        self.assertEqual(progress.vocabulary_total, 1)
        self.assertEqual(progress.vocabulary_completed, 1)
        self.assertEqual(progress.status, "active")
        self.assertEqual(active_card.state, CardState.REVIEW)

    def test_answer_advances_and_logs(self):
        presented = self._present()
        self.assertEqual(
            presented["annotation_source_key"],
            f"response:{self.card.response.content_key}",
        )
        r = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
                "elapsed_ms": 1200,
            },
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["can_undo"])
        self.card.refresh_from_db()
        self.assertEqual(self.card.state, CardState.LEARNING)
        self.assertEqual(ReviewLog.objects.count(), 1)

    def test_review_page_has_only_revisit_and_correct_actions(self):
        r = self.client.get(reverse("study:review"))
        self.assertContains(r, 'data-action="revisit"', count=1)
        self.assertContains(r, 'data-action="correct"', count=1)
        self.assertNotContains(r, "Difficile")
        self.assertNotContains(r, "Facile")
        self.assertNotContains(r, "Suspendre")
        self.assertContains(r, 'id="previous-card"')

    def test_revisit_marks_card_and_uses_again_schedule(self):
        presented = self._present()
        r = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "revisit",
                "presentation_token": presented["presentation_token"],
            },
        )
        self.assertEqual(r.status_code, 200)
        self.card.refresh_from_db()
        self.assertTrue(self.card.needs_revisit)
        self.assertIsNotNone(self.card.revisit_added_at)
        self.assertEqual(self.card.last_rating, Rating.AGAIN)
        self.assertEqual(ReviewLog.objects.get().rating, Rating.AGAIN)

    def test_weak_area_drill_reviews_future_fragile_cards_once_per_pass(self):
        self.card.state = CardState.REVIEW
        self.card.due = timezone.now() + timedelta(days=30)
        self.card.interval_days = 10
        self.card.reps = 3
        self.card.last_rating = Rating.AGAIN
        self.card.save(
            update_fields=[
                "state",
                "due",
                "interval_days",
                "reps",
                "last_rating",
            ]
        )
        scope = "?kind=weak"
        page = self.client.get(reverse("study:review") + scope)
        self.assertContains(page, "Points à renforcer")

        presented = self._present(scope)
        self.assertEqual(presented["card_id"], self.card.id)
        result = self.client.post(
            reverse("study:review_answer"),
            {
                "kind": "weak",
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
            },
        )

        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["done"])
        self.assertTrue(result.json()["can_previous"])
        self.assertEqual(
            ReviewSession.load(self.user).revisit_seen_card_ids,
            [self.card.id],
        )

    def test_correct_clears_revisit_mark(self):
        self.card.needs_revisit = True
        self.card.revisit_added_at = timezone.now()
        self.card.save(update_fields=["needs_revisit", "revisit_added_at"])
        presented = self._present()
        r = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
            },
        )
        self.assertEqual(r.status_code, 200)
        self.card.refresh_from_db()
        self.assertFalse(self.card.needs_revisit)
        self.assertIsNone(self.card.revisit_added_at)
        self.assertEqual(self.card.last_rating, Rating.GOOD)
        session = ReviewSession.load(self.user)
        self.assertEqual(session.scope, {"kind": "spine"})
        self.assertIsNone(session.current_card_id)

    def test_revisit_list_is_accessible_and_removable(self):
        self.card.needs_revisit = True
        self.card.revisit_added_at = timezone.now()
        self.card.save(update_fields=["needs_revisit", "revisit_added_at"])
        url = reverse("study:revisit_list")
        r = self.client.get(url)
        self.assertContains(r, self.card.response.prompt)
        r = self.client.post(
            url,
            {"action": "remove", "card_id": self.card.id},
        )
        self.assertRedirects(r, url)
        self.card.refresh_from_db()
        self.assertFalse(self.card.needs_revisit)

    def test_unfinished_card_and_scope_resume(self):
        phrase_card = factories.make_phrase_card()
        self.client.get(reverse("study:review") + "?kind=phrase")
        first = self.client.get(reverse("study:review_next") + "?kind=phrase")
        self.assertEqual(first.json()["card_id"], phrase_card.id)
        session = ReviewSession.load(self.user)
        self.assertEqual(session.scope, {"kind": "phrase"})
        self.assertEqual(session.current_card_id, phrase_card.id)

        reopened = self.client.get(reverse("study:review"))
        self.assertEqual(reopened.context["scope"], {"kind": "phrase"})
        resumed = self.client.get(reverse("study:review_next"))
        self.assertEqual(resumed.json()["card_id"], phrase_card.id)

    def test_learning_response_is_full_but_review_card_stays_concise(self):
        argument = self.card.response.arguments.get()
        argument.developpement = "Développement détaillé pour apprendre."
        argument.exemple = "Exemple concret pour apprendre."
        argument.consequence = "Conséquence logique pour apprendre."
        argument.save(
            update_fields=["developpement", "exemple", "consequence"]
        )

        detail = self.client.get(
            response_detail_url(self.card.response)
        )
        self.assertContains(detail, argument.idea)
        self.assertContains(detail, argument.developpement)
        self.assertContains(detail, argument.exemple)
        self.assertContains(detail, argument.consequence)
        self.assertContains(detail, "Arguments développés")
        self.assertContains(detail, "Exemple concret")

        payload = self.client.get(reverse("study:review_next")).json()
        self.assertIn(argument.idea, payload["back_html"])
        self.assertNotIn(argument.developpement, payload["back_html"])
        self.assertNotIn(argument.exemple, payload["back_html"])
        self.assertNotIn(argument.consequence, payload["back_html"])

    def test_invalid_rating_rejected(self):
        presented = self._present()
        r = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "rating": 9,
                "presentation_token": presented["presentation_token"],
            },
        )
        self.assertEqual(r.status_code, 400)

    def test_undo_restores_card(self):
        presented = self._present()
        self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
            },
        )
        r = self.client.post(reverse("study:review_undo"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["undone"])
        self.card.refresh_from_db()
        self.assertEqual(self.card.state, CardState.NEW)
        self.assertEqual(ReviewLog.objects.count(), 0)

    def test_duplicate_presentation_is_rejected(self):
        presented = self._present()
        payload = {
            "card_id": self.card.id,
            "action": "correct",
            "presentation_token": presented["presentation_token"],
        }
        first = self.client.post(reverse("study:review_answer"), payload)
        second = self.client.post(reverse("study:review_answer"), payload)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["code"], "stale_presentation")
        self.assertEqual(ReviewLog.objects.count(), 1)

    def test_stale_token_can_recover_the_same_active_card(self):
        presented = self._present()
        session = ReviewSession.load(self.user)
        session.presentation_token = "replacement-token"
        session.save(update_fields=["presentation_token"])

        response = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "revisit",
                "presentation_token": presented["presentation_token"],
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "stale_presentation")
        self.assertEqual(response.json()["current_card_id"], self.card.id)
        self.assertEqual(
            response.json()["presentation_token"],
            "replacement-token",
        )
        self.assertEqual(ReviewLog.objects.count(), 0)

        recovered = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "revisit",
                "presentation_token": response.json()["presentation_token"],
            },
        )

        self.assertEqual(recovered.status_code, 200)
        self.card.refresh_from_db()
        self.assertTrue(self.card.needs_revisit)
        self.assertEqual(ReviewLog.objects.count(), 1)

    def test_repeated_next_preserves_the_active_presentation(self):
        first = self._present()
        second = self._present()
        self.assertEqual(second["card_id"], first["card_id"])
        self.assertEqual(
            second["presentation_token"],
            first["presentation_token"],
        )

    def test_answer_atomically_reserves_the_next_presentation(self):
        second_card = factories.make_spine_card()
        presented = self._present()
        answered = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
            },
        ).json()

        session = ReviewSession.load(self.user)
        self.assertEqual(answered["card_id"], second_card.id)
        self.assertEqual(session.current_card_id, second_card.id)
        self.assertEqual(
            session.presentation_token,
            answered["presentation_token"],
        )

        repeated = self._present()
        self.assertEqual(repeated["card_id"], second_card.id)
        self.assertEqual(
            repeated["presentation_token"],
            answered["presentation_token"],
        )

    def test_previous_card_is_read_only_and_preserves_current_card(self):
        second_card = factories.make_spine_card()
        presented = self._present()
        unavailable = self.client.get(reverse("study:review_previous"))
        self.assertEqual(unavailable.status_code, 404)

        answered = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
            },
        ).json()
        self.assertEqual(answered["card_id"], second_card.id)
        self.assertTrue(answered["can_previous"])

        session = ReviewSession.load(self.user)
        current_token = session.presentation_token
        previous = self.client.get(reverse("study:review_previous"))
        self.assertEqual(previous.status_code, 200)
        self.assertEqual(previous.json()["card_id"], self.card.id)
        self.assertEqual(
            previous.json()["annotation_source_key"],
            f"response:{self.card.response.content_key}",
        )
        self.assertIn(self.card.response.prompt, previous.json()["front_html"])

        session.refresh_from_db()
        self.assertEqual(session.current_card_id, second_card.id)
        self.assertEqual(session.presentation_token, current_token)
        self.assertEqual(ReviewLog.objects.count(), 1)

    def test_previous_card_remains_available_when_session_finishes(self):
        presented = self._present()

        finished = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
            },
        ).json()

        self.assertTrue(finished["done"])
        self.assertTrue(finished["can_previous"])
        session = ReviewSession.load(self.user)
        self.assertEqual(session.scope, {"kind": "spine"})
        self.assertEqual(session.previous_card_id, self.card.id)
        self.assertIsNotNone(session.previous_review_id)
        previous = self.client.get(reverse("study:review_previous"))
        self.assertEqual(previous.status_code, 200)
        self.assertEqual(previous.json()["card_id"], self.card.id)

    def test_undo_clears_previous_card_pointer(self):
        factories.make_spine_card()
        presented = self._present()
        self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
            },
        )
        self.assertEqual(
            ReviewSession.load(self.user).previous_card_id,
            self.card.id,
        )

        undone = self.client.post(reverse("study:review_undo"))
        self.assertTrue(undone.json()["undone"])
        self.assertFalse(undone.json()["can_previous"])
        self.assertIsNone(ReviewSession.load(self.user).previous_card_id)
        self.assertIsNone(ReviewSession.load(self.user).previous_review_id)

    def test_undo_cannot_cross_review_scopes(self):
        phrase_card = factories.make_phrase_card(user=self.user)
        presented = self._present("?kind=spine")
        self.client.post(
            reverse("study:review_answer"),
            {
                "kind": "spine",
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
            },
        )
        self.card.refresh_from_db()
        reviewed_state = self.card.state

        switched = self.client.get(
            reverse("study:review_next") + "?kind=phrase"
        ).json()
        self.assertEqual(switched["card_id"], phrase_card.id)
        undone = self.client.post(
            reverse("study:review_undo"),
            {"kind": "phrase"},
        )

        self.assertEqual(undone.status_code, 200)
        self.assertFalse(undone.json()["undone"])
        self.card.refresh_from_db()
        self.assertEqual(self.card.state, reviewed_state)
        self.assertEqual(ReviewLog.objects.filter(card=self.card).count(), 1)

    def test_stale_scope_cannot_undo_active_session(self):
        presented = self._present("?kind=spine")
        self.client.post(
            reverse("study:review_answer"),
            {
                "kind": "spine",
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": presented["presentation_token"],
            },
        )

        response = self.client.post(
            reverse("study:review_undo"),
            {"kind": "phrase"},
        )

        self.assertEqual(response.status_code, 409)
        self.card.refresh_from_db()
        self.assertNotEqual(self.card.state, CardState.NEW)
        self.assertEqual(ReviewLog.objects.count(), 1)

    def test_revisit_pass_visits_each_marked_card_once(self):
        now = timezone.now()
        self.card.needs_revisit = True
        self.card.revisit_added_at = now - timedelta(minutes=1)
        self.card.save(update_fields=["needs_revisit", "revisit_added_at"])
        second = factories.make_spine_card(
            needs_revisit=True,
            revisit_added_at=now,
        )

        self.client.get(reverse("study:review") + "?kind=revisit")
        first = self._present("?kind=revisit")
        self.assertEqual(first["card_id"], self.card.id)
        next_state = self.client.post(
            reverse("study:review_answer"),
            {
                "kind": "revisit",
                "card_id": self.card.id,
                "action": "revisit",
                "presentation_token": first["presentation_token"],
            },
        ).json()
        self.assertFalse(next_state["done"])
        self.assertEqual(next_state["card_id"], second.id)

        finished = self.client.post(
            reverse("study:review_answer"),
            {
                "kind": "revisit",
                "card_id": second.id,
                "action": "revisit",
                "presentation_token": next_state["presentation_token"],
            },
        ).json()
        self.assertTrue(finished["done"])
        self.card.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(self.card.needs_revisit)
        self.assertTrue(second.needs_revisit)

    def test_undo_without_history_is_noop(self):
        self.client.get(reverse("study:review"))
        r = self.client.post(reverse("study:review_undo"))
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["undone"])


@skipUnlessDBFeature("has_select_for_update")
@tag("database-locking")
class ReviewConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.user = factories.make_user("concurrent")
        self.client.force_login(self.user)
        settings = Settings.load(self.user)
        settings.new_cards_per_day = 10
        settings.max_reviews_per_day = 100
        settings.save()
        self.card = factories.make_spine_card()
        self.next_card = factories.make_spine_card()

    def test_stale_next_cannot_resurrect_a_graded_card(self):
        initial = self.client.get(reverse("study:review_next")).json()
        stale_selected_card = threading.Event()
        answer_attempted_lock = threading.Event()
        answer_acquired_lock = threading.Event()
        release_stale = threading.Event()
        failures = []
        responses = {}

        original_save_session = review_views._save_review_session
        original_locked_session = review_views._locked_review_session
        stale_client = Client()
        stale_client.force_login(self.user)
        answer_client = Client()
        answer_client.force_login(self.user)

        def delayed_save_session(session, scope, card=None, **kwargs):
            if threading.current_thread().name == "stale-next":
                if card is None or card.id != self.card.id:
                    raise AssertionError("Stale request did not select card A")
                stale_selected_card.set()
                if not release_stale.wait(timeout=10):
                    raise TimeoutError("Timed out waiting to release stale request")
            return original_save_session(
                session,
                scope,
                card,
                **kwargs,
            )

        def observed_locked_session(user):
            if threading.current_thread().name == "answer":
                answer_attempted_lock.set()
            session = original_locked_session(user)
            if threading.current_thread().name == "answer":
                answer_acquired_lock.set()
            return session

        def stale_next():
            try:
                responses["stale"] = stale_client.get(
                    reverse("study:review_next")
                )
            except BaseException as exc:  # pragma: no cover - thread handoff
                failures.append(exc)
            finally:
                connections.close_all()

        def answer():
            try:
                responses["answer"] = answer_client.post(
                    reverse("study:review_answer"),
                    {
                        "card_id": self.card.id,
                        "action": "correct",
                        "presentation_token": initial["presentation_token"],
                    },
                )
            except BaseException as exc:  # pragma: no cover - thread handoff
                failures.append(exc)
            finally:
                connections.close_all()

        with (
            patch.object(
                review_views,
                "_save_review_session",
                side_effect=delayed_save_session,
            ),
            patch.object(
                review_views,
                "_locked_review_session",
                side_effect=observed_locked_session,
            ),
        ):
            stale_thread = threading.Thread(
                target=stale_next,
                name="stale-next",
            )
            answer_thread = threading.Thread(target=answer, name="answer")
            stale_thread.start()
            if not stale_selected_card.wait(timeout=30):
                release_stale.set()
                stale_thread.join(timeout=30)
                self.fail(
                    "Stale request did not reach its delayed save: "
                    f"{failures!r}"
                )
            answer_thread.start()
            self.assertTrue(answer_attempted_lock.wait(timeout=30))
            self.assertFalse(answer_acquired_lock.wait(timeout=0.2))
            release_stale.set()
            stale_thread.join(timeout=30)
            answer_thread.join(timeout=30)

        self.assertFalse(stale_thread.is_alive())
        self.assertFalse(answer_thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(responses["stale"].status_code, 200)
        self.assertEqual(responses["answer"].status_code, 200)
        self.assertEqual(ReviewLog.objects.count(), 1)

        session = ReviewSession.load(self.user)
        self.assertEqual(session.current_card_id, self.next_card.id)
        duplicate = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": self.card.id,
                "action": "correct",
                "presentation_token": initial["presentation_token"],
            },
        )
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(ReviewLog.objects.count(), 1)


class RecentSessionTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("activity-owner")
        self.other = factories.make_user("activity-other")
        self.client.force_login(self.user)
        self.card = factories.make_spine_card(user=self.user)

    def _log(self, reviewed_at, rating=Rating.GOOD, *, user=None):
        card = (
            self.card
            if user is None or user == self.user
            else factories.make_spine_card(user=user)
        )
        return ReviewLog.objects.create(
            user=user or self.user,
            card=card,
            reviewed_at=reviewed_at,
            rating=rating,
            state_before=CardState.REVIEW,
            state_after=(
                CardState.RELEARNING
                if rating == Rating.AGAIN
                else CardState.REVIEW
            ),
            elapsed_ms=60000,
        )

    def test_stats_groups_recent_activity_and_keeps_it_private(self):
        now = timezone.now()
        self._log(now - timedelta(minutes=5))
        self._log(now - timedelta(minutes=20), Rating.AGAIN)
        self._log(now - timedelta(hours=2))
        self._log(now - timedelta(minutes=10), user=self.other)

        response = self.client.get(reverse("study:stats"))
        sessions = response.context["recent_sessions"]

        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0]["review_count"], 2)
        self.assertEqual(sessions[0]["accuracy"], 50)
        self.assertEqual(sessions[0]["study_minutes"], 2)
        self.assertEqual(sessions[1]["review_count"], 1)
        self.assertContains(response, "Dernières sessions")


class AllLearningStatsTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("all-learning")
        self.other = factories.make_user("all-learning-other")
        self.client.force_login(self.user)

    def _review(self, *, user=None):
        card = factories.make_spine_card(user=user or self.user)
        ReviewLog.objects.create(
            user=user or self.user,
            card=card,
            reviewed_at=timezone.now(),
            rating=Rating.GOOD,
            state_before=CardState.REVIEW,
            state_after=CardState.REVIEW,
            elapsed_ms=60000,
        )

    def _note(self, *, user=None, task=None):
        return Annotation.objects.create(
            user=user or self.user,
            task=task,
            kind=AnnotationKind.NOTE,
            title="Note",
            body="Corps",
            source_path="/lecon/",
            source_key=f"key-{factories._uid()}",
            source_title="Leçon",
        )

    def test_stats_counts_every_learning_type(self):
        now = timezone.now()
        self._review()
        subject_card = factories.make_spine_card(user=self.user)
        subject_card.subject_completed_at = now
        subject_card.save(update_fields=["subject_completed_at"])
        PersonalResponse.objects.create(
            user=self.user, response=factories.make_response()
        )
        self._note()
        test = factories.make_comprehension_test(question_count=2)
        factories.make_comprehension_attempt(
            user=self.user,
            test=test,
            status=ComprehensionAttemptStatus.COMPLETED,
            answered_questions=2,
        )
        MemoryQuestionProgress.objects.create(
            user=self.user, memory_number=1, question_key="q1"
        )
        # Another learner's activity must never leak into these totals.
        self._review(user=self.other)
        self._note(user=self.other)

        response = self.client.get(reverse("study:stats"))
        ctx = response.context
        breakdown = {item["key"]: item["count"] for item in ctx["breakdown"]}

        self.assertEqual(breakdown["reviews"], 1)
        self.assertEqual(breakdown["subjects"], 1)
        self.assertEqual(breakdown["responses"], 1)
        self.assertEqual(breakdown["notes"], 1)
        self.assertEqual(breakdown["comprehension"], 1)
        self.assertEqual(breakdown["memories"], 1)
        self.assertEqual(ctx["total_activity"], 6)
        self.assertEqual(ctx["total_reviews"], 1)
        self.assertEqual(ctx["activity_today"], 6)
        self.assertGreaterEqual(ctx["streak"], 1)
        self.assertContains(response, "Répartition de l’activité")

    def test_scoped_stats_excludes_out_of_scope_activity(self):
        part = factories.make_part("eo")
        task = factories.make_task(part=part, slug="tache-3")
        theme = factories.make_theme(slug="culture", task=task)
        response_obj = factories.make_response(theme=theme)
        PersonalResponse.objects.create(user=self.user, response=response_obj)
        self._note(task=task)
        # Comprehension + mémoires have no EO/EE task, so a scoped view drops them.
        test = factories.make_comprehension_test(question_count=2)
        factories.make_comprehension_attempt(
            user=self.user,
            test=test,
            status=ComprehensionAttemptStatus.COMPLETED,
            answered_questions=2,
        )
        MemoryQuestionProgress.objects.create(
            user=self.user, memory_number=1, question_key="q1"
        )

        response = self.client.get(
            reverse("study:task_stats", args=["eo", "tache-3"])
        )
        keys = {item["key"] for item in response.context["breakdown"]}

        self.assertIn("responses", keys)
        self.assertIn("notes", keys)
        self.assertNotIn("comprehension", keys)
        self.assertNotIn("memories", keys)


class SettingsActionTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("settings")
        self.client.force_login(self.user)

    def test_unsuspend_all(self):
        card = factories.make_spine_card(suspended=True)
        url = reverse("study:settings")
        data_url = reverse("study:settings", query={"section": "donnees"})
        self.assertContains(self.client.get(data_url), 'name="action" value="unsuspend_all"')
        r = self.client.post(url, {"action": "unsuspend_all"})
        self.assertRedirects(r, f"{data_url}&unsuspended=1")
        card.refresh_from_db()
        self.assertFalse(card.suspended)

    def test_sidebar_switches_between_separate_settings_sections(self):
        url = reverse("study:settings")
        for key, form_id, icon in (
            ("compte", "settings-pin", "users"),
            ("donnees", "settings-data", "file-text"),
            ("actions", "settings-reset", "alert-triangle"),
        ):
            with self.subTest(section=key):
                section_url = url if key == "compte" else f"{url}?section={key}"
                response = self.client.get(section_url)
                self.assertContains(response, f'href="{section_url}" aria-current="page"')
                self.assertContains(response, f'data-icon="{icon}"')
                self.assertContains(response, f'id="{form_id}"')
                for other in {"settings-pin", "settings-data", "settings-reset"} - {form_id}:
                    self.assertNotContains(response, f'id="{other}"')

    def test_settings_explain_unlimited_practice(self):
        response = self.client.get(reverse("study:settings", query={"section": "donnees"}))

        self.assertContains(response, "Aucun plafond quotidien")
        self.assertNotContains(response, "new_cards_per_day")
        self.assertNotContains(response, "max_reviews_per_day")

    def test_only_the_submitted_settings_form_opens_on_error(self):
        for route, row in (
            ("change_pin", "pin"),
            ("regenerate_recovery_codes", "recovery"),
            ("reset_progress", "reset"),
            ("delete_account", "delete"),
        ):
            with self.subTest(route=route):
                response = self.client.post(reverse(f"study:{route}"))
                self.assertContains(response, f'id="settings-{row}" open>', status_code=400)
                self.assertContains(response, ' open>', count=1, status_code=400)

    def test_reset_clears_progress(self):
        from study.review import scheduling as srs

        card = factories.make_spine_card(
            user=self.user,
            needs_revisit=True,
            revisit_added_at=timezone.now(),
            suspended=True,
        )
        srs.review(card, Rating.GOOD)
        session = ReviewSession.load(self.user)
        session.current_card = card
        session.scope = {"kind": "spine"}
        session.save()
        r = self.client.post(
            reverse("study:reset_progress"),
            {
                "current_pin": "123456",
                "confirmation": "REINITIALISER",
            },
        )
        self.assertRedirects(r, reverse("study:settings", query={"section": "actions", "reset": 1}))
        card.refresh_from_db()
        self.assertEqual(card.state, CardState.NEW)
        self.assertEqual(ReviewLog.objects.count(), 0)
        self.assertFalse(card.needs_revisit)
        self.assertFalse(card.suspended)
        session = ReviewSession.load(self.user)
        self.assertEqual(session.scope, {})
        self.assertIsNone(session.current_card_id)
        self.assertEqual(session.presentation_token, "")

    def test_reset_rejects_missing_server_side_confirmation(self):
        card = factories.make_spine_card(
            user=self.user,
            state=CardState.REVIEW,
            reps=4,
        )

        response = self.client.post(
            reverse("study:reset_progress"),
            {
                "current_pin": "123456",
                "confirmation": "non",
            },
        )

        self.assertEqual(response.status_code, 400)
        card.refresh_from_db()
        self.assertEqual(card.state, CardState.REVIEW)
        self.assertEqual(card.reps, 4)
