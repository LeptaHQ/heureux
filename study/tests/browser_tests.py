from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, replace
from datetime import timedelta
from io import StringIO
from threading import Event
from unittest import mock
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from django.conf import settings
from django.contrib.sessions.models import Session
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from django.utils import timezone

from study.catalogue import loader as content
from study.catalogue import registry as catalogue
from study.accounts.services import provision_user_study_data
from study.catalogue.loader import load_sections
from study.learning.courses import build_course_catalog, load_course_catalog
from study.learning.practice import practice_event, start_attempt
from study.learning.catalogue import load_learning_catalog
from study.management.commands.import_content import Command
from study.models import (
    AccountAccess,
    Annotation,
    AnnotationKind,
    Card,
    CardState,
    CardType,
    ComprehensionAttemptStatus,
    ComprehensionMode,
    ComprehensionQuestionStudy,
    ComprehensionTest,
    LearningLessonProgress,
    CourseAttempt,
    CourseProduction,
    PhraseCategory,
    PhraseTier,
    PersonalQuestionResponse,
    PersonalResponse,
    PersonalWritingResponse,
    Prompt,
    Rating,
    ReviewLog,
    ReviewSession,
    SubjectRetry,
    Task,
    WritingSimulationAttempt,
    WritingSimulationAttemptStatus,
    WritingSimulationEvaluationStatus,
    WritingSujet,
)
from study.navigation.routing import prompt_detail_url, response_detail_url, review_url, theme_detail_url
from study.simulation import evaluation, writing_evaluation
from study.views import writing_simulation

from . import factories
from .browser_server import BrowserLiveServerThread
from .course_fixtures import course_catalog, sectioned_course_lesson
from .eo2_live_browser_tests import LiveConversationBrowserMixin
from .formulation_browser_tests import FormulationBrowserTests
from .test_comprehension import reading_test
from .test_eo3_audio import AUDIO_SETTINGS


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"]
)
class BrowserTests(LiveConversationBrowserMixin, StaticLiveServerTestCase):
    server_thread_class = BrowserLiveServerThread

    @classmethod
    def setUpClass(cls):
        cls.previous_async_unsafe = os.environ.get("DJANGO_ALLOW_ASYNC_UNSAFE")
        os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
        super().setUpClass()
        cls.playwright = sync_playwright().start()
        cls.browser = getattr(
            cls.playwright, os.environ.get("PLAYWRIGHT_BROWSER", "chromium"),
        ).launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        super().tearDownClass()
        if cls.previous_async_unsafe is None:
            os.environ.pop("DJANGO_ALLOW_ASYNC_UNSAFE", None)
        else:
            os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = cls.previous_async_unsafe

    def setUp(self):
        self.user = factories.make_user("browser-user", pin="482731")
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-3")
        self.theme = factories.make_theme("culture", task=self.task)
        self.first = factories.make_spine_card(
            user=self.user,
            theme=self.theme,
        )
        self.second = factories.make_spine_card(
            user=self.user,
            theme=self.theme,
        )
        self.context = self.browser.new_context(
            viewport={"width": 390, "height": 844},
            device_scale_factor=2,
            is_mobile=True,
            has_touch=True,
            service_workers="block",
        )
        self.page = self.context.new_page()
        self.page.goto(self.live_server_url + reverse("study:login"))
        self.page.locator("#id_username").fill("browser-user")
        self.page.locator("#id_pin").fill("482731")
        self.page.get_by_role("button", name="Continuer").click()
        self.page.wait_for_url(self.live_server_url + "/")

    def tearDown(self):
        self.context.close()

    def test_admin_usage_tabs_filters_and_learner_charts_fit_on_mobile(self):
        self.assertEqual(self.user.study_page_usage.get(area="general").views, 1)
        self.user.username = "corn"
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        learner = factories.make_user("alice")
        LearningLessonProgress.objects.create(user=learner, lesson_id="verbs", completed_at=timezone.now())
        for number in range(16):
            factories.make_user(f"student-{number:02}")

        self.page.goto(self.live_server_url + reverse("study:administration"))
        tabs = self.page.get_by_role("navigation", name="Administration")
        expect(tabs.locator("[aria-current]")).to_have_text("Vue d’ensemble")
        chart = self.page.locator(".admin-daily")
        expect(chart.locator(".stats-bars__col")).to_have_count(30)
        for width in (1280, 768, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
            self.assertTrue(chart.evaluate("el => el.scrollWidth <= el.clientWidth"))
        self.page.get_by_role("link", name="7 jours", exact=True).click()
        self.page.get_by_role("link", name="Sans activité").click()
        self.page.get_by_role("searchbox", name="Rechercher un compte").fill("student")
        self.page.get_by_role("button", name="Rechercher", exact=True).click()
        self.page.locator(".admin-directory [rel=next]").click()
        expect(self.page.locator("#admin-directory-title")).to_have_text("Sans activité · 16")
        expect(self.page.locator(".admin-usage-table tbody a")).to_have_text("@student-15")
        expect(chart.locator(".stats-bars__col")).to_have_count(7)
        self.page.get_by_role("link", name="Avec activité").click()
        self.page.get_by_role("link", name="@alice").click()
        expect(tabs.locator("[aria-current]")).to_have_text("Comptes")
        expect(chart).to_be_visible()
        expect(chart.locator(".stats-bars__col")).to_have_count(7)
        expect(self.page.locator(".admin-areas")).to_contain_text("Apprendre")
        self.page.get_by_role("link", name="30 jours", exact=True).click()
        expect(chart).to_be_visible()
        expect(chart.locator(".stats-bars__col")).to_have_count(30)
        self.assert_no_horizontal_overflow()
        tabs.get_by_text("Nouveaux contenus").click()
        expect(self.page.get_by_text("Aucun test personnalisé disponible")).to_have_count(2)
        expect(self.page.get_by_role("switch", disabled=True)).to_have_count(5)
        tabs.get_by_text("Comptes").click()
        expect(self.page.get_by_role("heading", name="Nouveau compte")).to_be_visible()
        self.assert_no_horizontal_overflow()

    def test_admin_new_content_switches_publish_independently(self):
        call_command("import_content", stdout=StringIO())
        self.user.username = "corn"
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.page.goto(self.live_server_url + reverse("study:administration"))
        expect(self.page.get_by_role("switch")).to_have_count(0)
        tab = self.page.get_by_role("link", name="Nouveaux contenus")
        tab.click()
        table = self.page.get_by_role("table", name="Publication des nouveaux contenus")
        expect(table.get_by_role("columnheader")).to_have_text(["Épreuve", "Contenu", "Statut"])
        expect(table.get_by_role("rowheader")).to_have_count(5)
        switches = {
            name.split()[0]: table.get_by_role("switch", name=name, exact=True)
            for name in ("CO Compréhension orale", "CE Compréhension écrite", "EE Expression écrite",
                         "EO2 Expression orale", "EO3 Expression orale")
        }
        expect(self.page.get_by_role("switch")).to_have_count(5)
        for switch in switches.values():
            expect(switch).not_to_be_checked()
        for width in (1280, 720, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
            self.assertTrue(table.evaluate("el => el.offsetWidth <= el.parentElement.clientWidth"))
            boxes = [switch.bounding_box() for switch in switches.values()]
            for first, second in zip(boxes, boxes[1:]):
                self.assertAlmostEqual(first["x"], second["x"], delta=1)
                self.assertGreater(second["y"], first["y"] + first["height"])
        published = set()
        for code in ("CO", "EE", "CE", "EO2", "EO3", "EO2", "EE", "CO"):
            switches[code].click()
            published.symmetric_difference_update([code])
            for key, switch in switches.items():
                expect(switch).to_have_attribute("aria-checked", "true" if key in published else "false")
            expect(self.page.locator(".admin-publication__status", has_text="En ligne")).to_have_count(len(published))
        expect(tab).to_have_attribute("aria-current", "page")
        self.assert_no_horizontal_overflow()

    def test_admin_task_switches_preserve_paused_choices_across_saves(self):
        learner = factories.make_user("learner")
        self.user.username = "corn"
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.page.goto(self.live_server_url + reverse("study:administration"))
        self.page.get_by_role("searchbox", name="Rechercher un compte").fill("learn")
        self.page.get_by_role("button", name="Rechercher", exact=True).click()
        self.page.get_by_role("link", name="@learner").click()
        for width in (1280, 720, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
            self.assertTrue(self.page.locator(".account-admin .t1-table-shell").evaluate(
                "table => table.scrollWidth <= table.clientWidth",
            ))
            widths = [self.page.locator(f"#id_{key}").bounding_box()["width"] for key in ("expression", "ee", "ee2")]
            self.assertGreater(widths[0], widths[1])
            self.assertGreater(widths[1], widths[2])
        self.page.locator("#id_ee2").uncheck()
        expect(self.page.get_by_role("button", name="Enregistrer les accès")).to_be_in_viewport()
        self.page.locator("#id_ee").uncheck()
        expect(self.page.locator("#id_ee3")).to_have_attribute("inert", "")
        self.page.get_by_role("switch", name="Pratique · Apprendre").uncheck()
        self.page.get_by_role("switch", name="Pratique · Expression", exact=True).uncheck()
        expect(self.page.locator("#id_eo")).to_have_attribute("inert", "")
        expect(self.page.locator("#id_eo3")).to_have_attribute("inert", "")
        self.page.get_by_role("switch", name="Simulation · Compréhension", exact=True).uncheck()
        expect(self.page.locator("#id_sim_ce")).to_have_attribute("inert", "")
        self.page.locator("#id_co").uncheck()
        self.page.locator("#id_sim_ee1").uncheck()
        self.page.get_by_role("button", name="Enregistrer les accès").click()
        expect(self.page.get_by_text("Accès enregistrés pour @learner.")).to_be_visible()
        expect(self.page.get_by_role("searchbox", name="Rechercher un compte")).to_have_value("learn")
        self.assertEqual(learner.feature_access.task_slugs("ee"), [])
        self.assertEqual(learner.feature_access.task_slugs("ee", simulation=True), ["tache-2", "tache-3"])
        self.assertFalse(learner.feature_access.learn)
        self.assertEqual(learner.feature_access.parts, [])
        self.assertEqual(learner.feature_access.modes, ["ecrite"])
        self.assertEqual(learner.feature_access.simulation_modes, [])
        self.page.locator("#id_expression").check()
        self.page.locator("#id_sim_comprehension").check()
        expect(self.page.locator("#id_eo3")).not_to_have_attribute("inert", "")
        expect(self.page.locator("#id_ee3")).to_have_attribute("inert", "")
        self.page.locator("#id_ee").check()
        expect(self.page.locator("#id_ee2")).not_to_be_checked()
        expect(self.page.locator("#id_ee3")).to_be_checked()
        self.page.get_by_role("button", name="Enregistrer les accès").click()
        self.page.wait_for_load_state("networkidle")
        learner.refresh_from_db()
        self.assertEqual(learner.feature_access.task_slugs("ee"), ["tache-1", "tache-3"])
        self.assertEqual(learner.feature_access.simulation_modes, ["ecrite", "orale"])

    def disable_service_worker(self):
        """Serve assets straight from the live server for this page.

        The cached app shell can race a freshly versioned script, which makes
        progressive-enhancement assertions flaky without changing behavior.
        """
        self.page.evaluate(
            """
            () => {
              if (!navigator.serviceWorker) return null;
              return navigator.serviceWorker
                .getRegistrations()
                .then(registrations => Promise.all(
                  registrations.map(registration => registration.unregister())
                ))
                .then(() => null);
            }
            """
        )

    def open_new_tab(self, click):
        """Run ``click`` and return the tab it opens, sized like the current one."""
        viewport = self.page.viewport_size
        with self.context.expect_page() as popup:
            click()
        opened = popup.value
        if viewport:
            opened.set_viewport_size(viewport)
        opened.wait_for_load_state()
        return opened

    def assert_opens_in_current_tab(self, activate, path):
        activate()
        expect(self.page).to_have_url(self.live_server_url + path)
        self.assertEqual(len(self.context.pages), 1)

    def assert_opens_new_tab(self, click, path):
        """Assert a row hit area opens ``path`` in its own tab."""
        opened = self.open_new_tab(click)
        self.assertEqual(opened.url, self.live_server_url + path)
        opened.close()

    def click_subject_marker(self, button):
        """An in-place save keeps this document, not just the same URL."""
        self.page.evaluate("window.sameSubjectDocument = true")
        button.click()
        expect(self.page.locator("form[data-pending=true], form button[aria-busy=true]")).to_have_count(0)
        self.assertTrue(self.page.evaluate("window.sameSubjectDocument === true"))

    def assert_no_horizontal_overflow(self):
        fits = self.page.evaluate(
            "document.documentElement.scrollWidth <= "
            "document.documentElement.clientWidth + 1"
        )
        overflowing = self.page.locator("body *").evaluate_all(
            """
            elements => {
              const viewportWidth = document.documentElement.clientWidth;
              return elements
              .map(element => {
                const rect = element.getBoundingClientRect();
                return {
                  tag: element.tagName,
                  className: element.className,
                  text: (element.textContent || "").trim().slice(0, 80),
                  left: Math.round(rect.left),
                  right: Math.round(rect.right),
                  width: Math.round(rect.width),
                  overflow: Math.max(
                    rect.right - viewportWidth,
                    -rect.left,
                    0
                  ),
                };
              })
              .filter(item => item.overflow > 1)
              .sort((left, right) => right.overflow - left.overflow)
              .slice(0, 6);
            }
            """
        )
        self.assertTrue(fits, f"{self.page.url}: {overflowing}")

    @override_settings(GEMINI_API_KEY="")
    def test_legacy_eo2_bookmarks_open_only_the_matching_unavailable_live_studio(self):
        task = factories.make_task(self.part, "tache-2")
        theme = factories.make_theme("sujets", task=task)
        publication = ("mai", 2, 8)
        prompt = factories.make_response(theme=theme).prompts.get()
        prompt.content_key = content.tache_two_subject_content_key(*publication)
        prompt.save(update_fields=["content_key"])
        workshop = reverse("study:eo_tache_two_interaction")
        repetition = reverse("study:eo2_rehearsal", args=[prompt.pk])
        for old, target in (
            (workshop, reverse("study:eo_tache_two_live")),
            (repetition + "?deduplicate=0", reverse("study:eo_tache_two_live", args=publication) + "?deduplicate=0"),
        ):
            with self.subTest(bookmark=old):
                response = self.page.goto(self.live_server_url + old)
                self.assertEqual(self.page.url, self.live_server_url + target)
                expect(self.page.locator("#live-studio")).to_have_attribute("data-state", "unavailable")
                expect(self.page.locator(f'a[href="{workshop}"], a[href="{repetition}"]')).to_have_count(0)
                self.assertIn("microphone=()", response.headers["permissions-policy"])

    def test_eo2_picker_saves_multiple_markers_without_navigation(self):
        task = factories.make_task(self.part, "tache-2")
        theme = factories.make_theme("sujets", task=task)
        prompt = factories.make_response(theme=theme).prompts.get()
        prompt.content_key = content.tache_two_subject_content_key("mai", 2, 8)
        prompt.save(update_fields=["content_key"])
        url = self.live_server_url + reverse("study:eo2_topic_picker")
        self.page.goto(url)
        rows = self.page.locator("#eo2-topic-results tbody tr")
        photo, topic = rows.first, rows.last
        done, retry = photo.get_by_role("checkbox"), photo.get_by_role("button")
        expect(retry.locator('[data-icon="bookmark"]')).to_be_visible()
        self.assert_matching_actions(photo.locator("button"), 2)
        waiting = []
        pattern = re.compile(r"/(?:statut|a-refaire/training/\d+)/(?:\?.*)?$")
        self.page.route(pattern, lambda route: waiting.append(route))
        self.page.evaluate("window.pickerDocument = true")
        done.click()
        retry.click()
        topic.get_by_role("checkbox").click()
        expect(rows.locator('[aria-busy="true"]')).to_have_count(3)
        expect(done).to_be_checked()
        expect(retry).to_have_attribute("aria-pressed", "true")
        waiting.pop().fulfill(status=503, body="")
        for route in reversed(waiting):
            route.continue_()
        expect(rows.locator("[aria-busy]")).to_have_count(0)
        expect(topic.get_by_role("checkbox")).not_to_be_checked()
        expect(self.page.locator("[data-subject-progress-toast]")).to_contain_text("Réessayez")
        self.page.unroute(pattern)
        topic.get_by_role("checkbox").click()
        expect(self.page.locator(".oral-sujet-result-count")).to_contain_text("2 terminés · 1 à refaire")
        self.assertTrue(self.page.evaluate("window.pickerDocument"))
        self.assertEqual(self.page.url, url)
        self.page.reload()
        expect(rows.locator('[aria-checked="true"]')).to_have_count(2)
        expect(retry).to_have_attribute("aria-pressed", "true")

        filtered = url + "?etat=retry&tri=az"
        self.page.goto(filtered)
        self.page.evaluate("window.pickerDocument = true")
        retry.click()
        expect(rows).to_have_count(0)
        expect(self.page.locator(".oral-sujet-result-count")).to_contain_text("Aucun sujet")
        self.assertEqual(self.page.url, filtered)
        self.assertTrue(self.page.evaluate("window.pickerDocument"))

    def test_writing_picker_saves_and_filters_retry_without_changing_completion(self):
        task = factories.make_task(factories.make_part("ee"), "tache-1")
        sujet = factories.make_writing_sujet(task, slug="invitation", prompt="Invitez une amie à dîner.")
        factories.make_writing_sujet(task, category="sorties", category_label="Sorties")
        picker = self.live_server_url + reverse("study:ee1_subject_picker")
        self.page.set_viewport_size({"width": 320, "height": 700})
        self.page.goto(picker)
        groups = self.page.locator("[data-simulation-picker-results] [data-t1-table-theme]")
        expect(groups).to_have_count(2)
        self.page.locator("#theme-sorties > summary").click()
        self.assert_no_horizontal_overflow()
        row = self.page.locator(f"#sujet-{sujet.pk}")
        done = row.get_by_role("checkbox")
        retry = row.get_by_role("button", name=f"À refaire : {sujet.prompt}")
        expect(retry.locator('[data-icon="bookmark"]')).to_be_visible()
        self.assert_matching_actions(row.locator("button"), 2)
        completion = urlsplit(done.evaluate("button => button.form.action")).path
        waiting = []
        pattern = "**" + completion
        self.page.route(pattern, lambda route: waiting.append(route))
        self.page.evaluate("window.sameSubjectDocument = true")
        with self.page.expect_request(lambda request: urlsplit(request.url).path == completion):
            done.click()
        expect(done).to_be_checked()
        expect(retry).to_have_attribute("aria-pressed", "false")

        retry.click()
        expect(retry).not_to_have_attribute("aria-busy", "true")
        expect(done).to_have_attribute("aria-busy", "true")
        expect(self.page.locator(".oral-sujet-result-count")).to_contain_text("0 à refaire")
        waiting.pop().continue_()
        expect(self.page.locator(".oral-sujet-result-count")).to_contain_text("1 à refaire")
        expect(self.page.locator("#theme-sorties table")).to_be_hidden()
        self.page.unroute(pattern)
        expect(done).to_be_checked()
        self.assertTrue(self.page.evaluate("window.sameSubjectDocument"))

        filtered = picker + "?etat=retry&deduplicate=0"
        self.page.goto(filtered)
        self.page.evaluate("window.pickerDocument = true")
        expect(groups).to_have_count(1)
        expect(groups.locator(".t1-theme__title")).to_have_text("Invitations")
        expect(retry).to_have_attribute("aria-pressed", "true")
        retry.click()
        expect(row).to_have_count(0)
        expect(groups).to_have_count(0)
        self.assertEqual(self.page.url, filtered)
        self.assertTrue(self.page.evaluate("window.pickerDocument"))
        self.page.goto(picker)
        expect(done).to_be_checked()
        expect(retry).to_have_attribute("aria-pressed", "false")

    def test_writing_bilan_markers_stay_on_the_heading_and_save_without_grading(self):
        task = factories.make_task(factories.make_part("ee"), "tache-1")
        sujet = factories.make_writing_sujet(task, slug="invitation", prompt="Invitez une amie à dîner.")
        provider = "copilot-mai"
        report = {
            "score": 12, "graderVersion": writing_evaluation.GRADER_VERSION - 1,
            "taskCompliance": [], "criteria": [], "strengths": [], "corrections": [],
            "relevance": [], "upgrades": [], "priorities": [],
        }
        attempt = WritingSimulationAttempt.objects.create(
            user=self.user, task=task, sujet=sujet, deadline_at=timezone.now(),
            status=WritingSimulationAttemptStatus.SUBMITTED,
            snapshot={"prompt": sujet.prompt}, body="Je t’invite à dîner samedi.",
            evaluation_status=WritingSimulationEvaluationStatus.READY,
            evaluation={"provider": provider, "reports": {provider: report}},
            proposal_edits={provider: {"parts": ["Ma proposition."], "wordCount": 2}},
        )
        url = self.live_server_url + reverse("study:ee1_simulation_attempt", args=[attempt.pk])
        evaluation = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        retry_url = reverse("study:subject_retry", args=["ee", "tache-1", "writing-sujet", sujet.pk])
        reads = []
        self.page.on("request", lambda request: reads.append(request.method) if urlsplit(request.url).path == evaluation else None)
        with mock.patch("study.accounts.github_copilot.active_link_id", return_value=42):
            self.page.goto(url)
            title = self.page.locator(".lv-title-row")
            heading = title.get_by_role("heading", name="Simulation")
            model_picker = title.get_by_role("button", name="Choisir le modèle d’évaluation")
            refresh = title.get_by_role("button", name="Actualiser le bilan")
            new_simulation = title.get_by_role("link", name="Nouvelle simulation")
            study = title.get_by_role("link", name="Étudier ce sujet")
            retry = title.get_by_role("button", name=f"À refaire : {sujet.prompt}")
            done = title.get_by_role("checkbox")
            actions = title.locator(".lv-heading-actions :is(a, button)")
            expect(new_simulation.locator('[data-icon="reset"]')).to_be_visible()
            expect(retry.locator('[data-icon="bookmark"]')).to_be_visible()
            for width in (1100, 390):
                self.page.set_viewport_size({"width": width, "height": 900})
                boxes = [button.bounding_box() for button in (heading, model_picker, refresh, new_simulation, study, retry, done)]
                centers = [box["y"] + box["height"] / 2 for box in boxes]
                self.assertLessEqual(max(centers) - min(centers), 1, f"Title wraps at {width}px: {boxes}")
                for left, right in zip(boxes, boxes[1:]):
                    self.assertLessEqual(left["x"] + left["width"], right["x"])
                done_box, row_box = boxes[-1], title.bounding_box()
                self.assertAlmostEqual(done_box["x"] + done_box["width"], row_box["x"] + row_box["width"], delta=1)
                self.assert_matching_actions(actions, 4)
                self.assert_no_horizontal_overflow()
            self.page.set_viewport_size({"width": 320, "height": 900})
            self.assert_no_horizontal_overflow()

            retry_pattern = "**" + retry_url
            self.page.route(retry_pattern, lambda route: route.fulfill(status=503, body=""))
            retry.click()
            expect(self.page.locator("[data-subject-progress-toast]")).to_contain_text("Réessayez.")
            expect(retry).to_have_attribute("aria-pressed", "false")
            self.page.unroute(retry_pattern)

            with self.page.expect_response(lambda response: urlsplit(response.url).path == retry_url) as saved:
                retry.click()
            self.assertEqual(saved.value.json(), {"key": f"writing-sujet:{sujet.pk}", "retry": True})
            expect(retry).not_to_have_attribute("aria-busy", "true")
            expect(retry).to_be_focused()
            expect(done).not_to_be_checked()
            self.click_subject_marker(done)
            expect(done).to_be_checked()
            expect(retry).to_have_attribute("aria-pressed", "true")
            expect(self.page.locator("#lv-level")).to_have_text("12/20")
            expect(self.page.locator("#lv-proposal-lines p")).to_have_text("Ma proposition.")

            self.page.reload()
            expect(retry).to_have_attribute("aria-pressed", "true")
            expect(done).to_be_checked()
            self.assert_matching_actions(actions, 4)
            expect(model_picker).to_be_visible()
            expect(refresh).to_be_visible()
            self.assertEqual(self.page.url, url)
            self.assertEqual(reads, [])

    def test_service_worker_retries_failed_assets_and_preserves_other_caches(self):
        worker = self.client.get("/sw.js").content.decode()
        result = self.page.evaluate(
            """async () => {
                const listeners = {};
                const stored = new Map();
                const deleted = [];
                let fetches = 0;
                const self = {
                    location: window.location,
                    addEventListener: (name, handler) => { listeners[name] = handler; },
                    clients: {claim: () => Promise.resolve()},
                };
                const caches = {
                    keys: async () => ["another-app", "heureux-v0", CACHE],
                    delete: async key => { deleted.push(key); return true; },
                    match: async request => stored.get(request.url)?.clone(),
                    open: async () => ({
                        put: async (request, response) => {
                            stored.set(request.url, response);
                        },
                    }),
                };
                const fetch = async () => {
                    fetches += 1;
                    return new Response("asset", {status: fetches === 1 ? 503 : 200});
                };
            """ + worker + """
                const request = new Request(
                    window.location.origin + "/static/study/transient-asset.js"
                );
                const statuses = [];
                for (let index = 0; index < 3; index += 1) {
                    let response;
                    const background = [];
                    listeners.fetch({
                        request,
                        respondWith: promise => { response = promise; },
                        waitUntil: promise => { background.push(promise); },
                    });
                    statuses.push((await response).status);
                    await Promise.all(background);
                }
                let activation;
                listeners.activate({waitUntil: promise => { activation = promise; }});
                await activation;
                return {statuses, fetches, deleted};
            }"""
        )
        self.assertEqual(result["statuses"], [503, 200, 200])
        self.assertEqual(result["fetches"], 2)
        self.assertEqual(result["deleted"], ["heureux-v0"])

    def open_offline_library(self, *, protected=False):
        cookies = self.context.cookies()
        self.context.close()
        self.context = self.browser.new_context(
            service_workers="allow", viewport={"width": 390, "height": 844}, has_touch=True,
        )
        self.context.add_cookies(cookies)
        self.page = self.context.new_page()
        self.page.goto(self.live_server_url + reverse("study:offline_library"))
        if protected:
            self.page.get_by_role("button", name="Protéger par un code local").click()
            self.page.locator("[data-offline-code]").fill("local-passphrase")
            self.page.locator("[data-offline-repeat] input").fill("local-passphrase")
            self.page.get_by_role("button", name="Activer la lecture hors ligne").click()
        else:
            self.page.get_by_role("button", name="Ouvrir sans code sur cet appareil", exact=True).click()
        expect(self.page.locator("[data-offline-shelf]")).to_be_visible()

    def test_offline_library_observes_changed_access_without_erasing_downloads(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        sujet = factories.make_writing_sujet(task, slug="avril-combinaison-4", order=1)
        library = self.live_server_url + reverse("study:offline_library")
        subject = self.live_server_url + reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
        self.open_offline_library()
        self.page.get_by_role("button", name="Télécharger Invitations").click()
        pack = self.page.locator(".offline-entry .offline-open")
        expect(pack).to_contain_text("Invitations", timeout=20000)
        pack.click()
        self.page.locator("[data-offline-contents] button").first.click()
        expect(self.page.locator("[data-offline-counter]")).to_be_visible()

        access = AccountAccess.objects.create(user=self.user, ee2=False, comprehension=False, learn=False)
        self.page.reload()
        expect(self.page.locator("[data-offline-shelf]")).to_be_visible()
        expect(pack).to_have_count(0)
        expect(self.page.get_by_role("button", name="Reprendre")).to_have_count(0)
        self.context.set_offline(True)
        self.page.goto(subject)
        expect(self.page.locator(".home-page")).to_be_visible()
        expect(self.page.locator('[data-home-destination="comprehension"]')).to_be_hidden()
        expect(self.page.locator('[data-home-destination="learn"]')).to_be_hidden()
        expect(self.page.locator('[data-nav-tone="learning"]')).to_have_count(0)
        self.page.goto(library)
        expect(self.page.locator("[data-offline-shelf]")).to_be_visible()
        expect(pack).to_have_count(0)

        self.context.set_offline(False)
        access.ee2 = True
        access.save()
        self.page.reload()
        expect(pack).to_contain_text("Invitations")

    def test_existing_offline_eo2_pack_loses_only_the_retired_page(self):
        task = self._import_eo_tache_two_content()
        theme = task.themes.get(slug="tache-2-sport")
        url = reverse("study:offline_theme", args=["eo", task.slug, theme.slug])
        self.open_offline_library()

        def legacy_pack(route):
            response = route.fetch()
            data = response.json()
            data["items"].append({"url": "", "title": "Vocabulaire", "html": "<p>Ancien lot</p>"})
            route.fulfill(response=response, json=data)

        self.page.route("**" + url, legacy_pack)
        group = self.page.locator(f'[data-offline-tasks] details[data-task="{task.short_label}"]')
        if not group.evaluate("group => group.open"):
            group.locator("summary").click()
        group.get_by_role("button", name="Télécharger " + theme.display_name).click()
        expect(self.page.locator("[data-offline-status]")).to_contain_text("Téléchargement terminé", timeout=20000)
        count = theme.prompts.filter(is_active=True, response__is_active=True).count()
        pack = group.locator(".offline-open").filter(has_text=theme.display_name)
        expect(pack).to_contain_text(f"{count + 1} fiches")
        pack.click()
        home = self.page.locator("[data-offline-home]")
        expect(home).to_be_visible()
        bookmarks = self.page.evaluate("""count => {
            const account = localStorage.getItem("heureux:offline:account");
            const { id } = history.state.offline;
            const prefix = "heureux:reading:" + account + ":offline:" + id + ":";
            const last = "heureux:offline:last:" + account;
            localStorage.setItem(prefix + 0, JSON.stringify({paragraph: 2, fraction: 0}));
            localStorage.setItem(prefix + count, JSON.stringify({paragraph: 3, fraction: 0}));
            localStorage.setItem(last, JSON.stringify({id, index: count}));
            return [prefix + 0, prefix + count, last];
        }""", count)
        home.click()
        self.page.reload()
        expect(pack).to_contain_text(f"{count} fiches")
        self.assertEqual(
            self.page.evaluate("keys => keys.map(key => JSON.parse(localStorage.getItem(key)))", bookmarks),
            [{"paragraph": 2, "fraction": 0}, None, None],
        )
        if not group.evaluate("group => group.open"):
            group.locator("summary").click()
        pack.click()
        self.page.locator("[data-offline-deduplicate]").uncheck()
        choices = self.page.locator("[data-offline-contents] .offline-open")
        expect(choices).to_have_count(count)
        expect(choices.filter(has_text="Vocabulaire")).to_have_count(0)

    def test_offline_library_reopens_encrypted_pages_and_resumes_without_a_connection(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        sujet = factories.make_writing_sujet(task, slug="avril-combinaison-4", order=1)
        second = factories.make_writing_sujet(task, slug="aout-combinaison-13", order=2, versions=())
        second_url = self.live_server_url + reverse("study:writing_sujet_detail", args=["ee", task.slug, second.pk])
        response = "\n\n".join(f"Mon récit personnel, paragraphe {i} au bord de la mer." for i in range(44))
        PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body=response)
        self.open_offline_library()
        self.page.get_by_role("button", name="Télécharger Invitations").click()
        expect(self.page.locator("[data-offline-status]")).to_contain_text("Téléchargement terminé", timeout=20000)
        self.assert_no_horizontal_overflow()
        self.page.evaluate("""() => {
          localStorage.setItem("theme", "reader");
          localStorage.setItem("layout", "tablet");
        }""")
        self.assertTrue(self.page.evaluate("""async () => {
          const requests = [];
          for (const name of await caches.keys()) requests.push(...await (await caches.open(name)).keys());
          const paths = requests.map(request => new URL(request.url).pathname);
          return paths.includes("/offline/") && paths.every(path =>
            path.startsWith("/static/") || path === "/offline/" || path === "/manifest.webmanifest"
          );
        }"""))
        self.assertTrue(self.page.evaluate("""async () => {
          const read = request => new Promise(resolve => { request.onsuccess = () => resolve(request.result); });
          const db = await read(indexedDB.open("heureux:offline:v1:" + localStorage.getItem("heureux:offline:account")));
          const files = await read(db.transaction("library").objectStore("library").getAll());
          db.close();
          const stored = JSON.stringify(localStorage) + JSON.stringify(files) +
            files.map(file => new TextDecoder().decode(file.bytes)).join("");
          return files.length === 2 && !stored.includes("Mon récit personnel") &&
            !stored.includes("local-passphrase") && !stored.includes("Invitations");
        }"""))
        self.page.close()
        self.context.set_offline(True)
        self.context.clear_cookies()
        self.page = self.context.new_page()
        requests = []
        self.page.on("request", lambda request: requests.append(request.url))
        self.page.set_viewport_size({"width": 820, "height": 1180})
        self.page.goto(self.live_server_url + "/")
        expect(self.page.locator("[data-reader-account]")).to_have_count(0)
        expect(self.page.locator(".home-page")).to_be_visible()
        expect(self.page.locator("[data-offline-access]")).to_be_hidden()
        self.assert_no_horizontal_overflow()
        self.page.locator("[data-nav-more] summary").tap()
        expect(self.page.get_by_role("button", name="Tablette", pressed=True)).to_be_visible()
        self.page.get_by_role("button", name="Sombre", exact=True).tap()
        expect(self.page.get_by_role("button", name="Réglages de lecture")).to_be_hidden()
        self.page.get_by_role("button", name="Liseuse sombre").tap()
        self.page.get_by_role("button", name="Réglages de lecture", exact=True).tap()
        dialog = self.page.get_by_role("dialog", name="Réglages de lecture")
        expect(dialog.get_by_role("group", name="Taille du texte")).to_be_visible()
        dialog.get_by_role("button", name="Fermer les réglages de lecture").tap()
        expect(self.page.locator("body")).to_have_css("background-color", "rgb(0, 0, 0)")
        self.page.locator('[data-home-destination="simulation"]').click()
        expect(self.page.locator("[data-connection-notice]")).to_contain_text("connexion Internet")
        expect(self.page).to_have_url(self.live_server_url + "/")
        self.page.locator('[data-home-destination="expression"]').tap()
        self.page.locator('.expression-hub a[href="/expression/ecrite/"]').tap()
        self.page.locator('[data-expression-task="tache-2"]:visible').tap()
        self.page.locator("[data-offline-themes] a").tap()
        choices = self.page.locator("[data-offline-contents] .offline-open")
        expect(choices).to_have_count(1)
        self.page.locator("[data-offline-deduplicate]").uncheck()
        expect(choices).to_have_count(2)
        choices.first.click()
        expect(self.page.locator("[data-offline-context] a:visible")).to_have_text(["Expression", "Écrite", task.name])
        expect(self.page.locator("[data-offline-current]")).to_have_text("Sujet 1")
        expect(self.page.locator(".t1-response__body")).to_contain_text([
            "Mon récit personnel", sujet.model_versions[0]["body"],
        ])
        expect(self.page.locator("[data-offline-online]")).to_be_hidden()
        self.page.locator("[data-offline-next]").click()
        expect(self.page).to_have_url(second_url)
        expect(self.page.locator("[data-offline-current]")).to_have_text("Sujet 2")
        expect(self.page.locator("[data-offline-counter]")).to_have_text("2 / 2")
        for view in ("study:login", "study:simulation", "study:offline_device"):
            self.assertFalse(any(reverse(view) in url for url in requests))
        self.assert_no_horizontal_overflow()
        self.page.keyboard.press("PageDown")
        expect(self.page.locator(".tache-two-consigne")).not_to_be_in_viewport()
        self.assertGreater(self.page.evaluate("scrollY"), 700)
        self.page.reload()
        expect(self.page.locator("html")).to_have_attribute("data-theme", "reader-dark")
        expect(self.page.locator("[data-offline-counter]")).to_have_text("2 / 2")
        expect(self.page.locator(".tache-two-consigne")).not_to_be_in_viewport()
        self.assertGreater(self.page.evaluate("scrollY"), 700)
        self.page.locator(".brand").click()
        expect(self.page).to_have_url(self.live_server_url + "/")
        self.page.get_by_role("button", name="Reprendre").click()
        expect(self.page).to_have_url(second_url)
        expect(self.page.locator("[data-offline-counter]")).to_have_text("2 / 2")
        self.page.go_back()
        expect(self.page).to_have_url(self.live_server_url + "/")
        expect(self.page.locator(".home-page")).to_be_visible()

    def test_offline_reading_keeps_documents_private_and_reveals_evidence_without_a_score(self):
        test = next(t for t in content.load_comprehension_tests() if t.slug == "ce-test-1")
        Command()._import_comprehension_tests([replace(test, questions=test.questions[:2], expected_question_count=2)])
        self.open_offline_library()
        self.page.get_by_role("button", name="Télécharger Test 1", exact=True).click()
        expect(self.page.locator(".offline-entry .offline-open")).to_contain_text("2 questions", timeout=20000)
        self.assertFalse(self.page.evaluate("""async () => {
          for (const name of await caches.keys()) {
            const requests = await (await caches.open(name)).keys();
            if (requests.some(r => r.url.includes("/images/ce/") || r.url.includes("/hors-ligne/"))) return true;
          }
          return false;
        }"""))
        self.page.evaluate("localStorage.setItem('theme', 'reader-dark')")
        self.context.set_offline(True)
        self.context.clear_cookies()
        self.page.goto(self.live_server_url + "/")
        self.page.locator('[data-home-destination="comprehension"]').tap()
        self.page.locator(".comprehension-hub .home-destination--ce").tap()
        self.page.locator("[data-offline-themes] a").tap()
        contents = self.page.locator("[data-offline-contents] button")
        expect(contents).to_have_count(2)
        contents.first.tap()
        breadcrumb = self.page.get_by_role("navigation", name="Fil d’Ariane")
        expect(breadcrumb.locator("a:visible, button:visible, strong")).to_have_text(
            ["Compréhension", "Écrite", "Test 1", "Question 1"],
        )
        card = self.page.locator(".ce-reading-card")
        expect(card).to_contain_text("Faites connaissance")
        expect(card.locator("img, mark")).to_have_count(0)
        expect(self.page.locator(".ce-document button")).to_have_count(0)
        self.assertTrue(self.page.evaluate("async () => (await document.fonts.load('1rem Inter')).length > 0"))
        choice_font = self.page.locator(".co-choice").first.evaluate("el => getComputedStyle(el).fontFamily")
        expect(self.page.locator(".ce-document p strong")).to_have_css("font-family", choice_font)
        size = card.evaluate("el => getComputedStyle(el).fontSize")
        card.tap()
        expect(card).to_have_css("font-size", size)
        expect(self.page.locator(".co-feedback")).to_have_count(0)
        self.page.locator("button.co-choice").first.tap()
        expect(card.locator("mark")).to_have_text(["Faites connaissance avec des gens du monde entier"])
        expect(self.page.locator(".co-verdict")).to_contain_text("Votre choix : A · Bonne réponse : D")
        expect(self.page.locator(".co-why")).to_contain_text("Pourquoi pas A ?")
        self.page.get_by_role("button", name="Question suivante").tap()
        expect(breadcrumb.locator('[aria-current="page"]')).to_have_text("Question 2")
        expect(card.locator("mark")).to_have_count(0)
        self.page.get_by_role("button", name="Voir la réponse").tap()
        expect(card.locator("mark")).to_have_text(["suivre vos cours par Internet"])
        expect(self.page.locator(".co-verdict")).to_contain_text("Réponse consultée · A")
        self.page.get_by_role("button", name="Sommaire").tap()
        self.page.get_by_role("button", name="Quick review").tap()
        expect(self.page.locator(".co-review tbody tr")).to_have_count(2)
        self.page.locator(".co-review a").last.tap()
        expect(self.page.locator("[data-offline-counter]")).to_have_text("2 / 2")
        self.page.reload()
        self.page.locator("button.co-choice").first.tap()
        expect(self.page.locator(".co-verdict > strong")).to_have_text("Bonne réponse : A")
        self.assert_no_horizontal_overflow()
        self.assertFalse(self.user.comprehension_attempts.exists())

    def test_offline_local_code_is_optional_and_lock_revokes_remembered_access(self):
        sujet = factories.make_writing_sujet()
        self.open_offline_library(protected=True)
        self.page.locator("[data-offline-all]").click()
        expect(self.page.locator(".offline-entry .offline-open")).to_be_visible(timeout=20000)
        self.context.set_offline(True)
        url = self.live_server_url + reverse("study:writing_sujet_detail", args=["ee", "tache-1", sujet.pk])
        self.page.goto(url)
        self.page.locator("[data-offline-code]").fill("incorrect")
        self.page.get_by_role("button", name="Déverrouiller").click()
        expect(self.page.locator("[data-offline-status]")).to_contain_text("incorrect")
        expect(self.page.locator("[data-offline-tasks]")).to_be_empty()
        self.page.locator("[data-offline-code]").fill("local-passphrase")
        self.page.locator("[data-offline-remember]").check()
        self.page.get_by_role("button", name="Déverrouiller").click()
        expect(self.page.locator(".t1-response__body")).to_be_visible()
        self.assertNotIn("local-passphrase", self.page.evaluate("JSON.stringify(localStorage)"))
        other = self.context.new_page()
        other.goto(url)
        expect(other.locator(".t1-response__body")).to_be_visible()
        self.page.evaluate("window.Translator = undefined")
        self.select_prompt(target=self.page.locator(".t1-response__body p").first)
        self.page.locator("[data-highlight-selection]").tap()
        expect(self.page.locator("[data-connection-notice]")).to_contain_text("surlignages")
        self.page.locator("[data-translate-selection]").tap()
        expect(self.page.locator("[data-translation-status-text]")).to_contain_text("internet connection")
        other.locator("[data-offline-lock]").click()
        expect(self.page.locator("[data-offline-page]")).to_be_empty()
        expect(self.page.locator("[data-offline-contents]")).to_be_empty()
        expect(self.page.locator("[data-translation-panel]")).to_be_hidden()
        expect(self.page.locator("[data-translation-source]")).to_be_empty()
        expect(other.locator("[data-offline-page]")).to_be_empty()
        other.goto(url)
        expect(other.locator("[data-offline-code]")).to_be_visible()

    def test_offline_library_locks_across_tabs_on_logout_and_is_separate_for_the_next_account(self):
        sujet = factories.make_writing_sujet()
        PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body="Mon invitation personnelle.")
        self.open_offline_library()
        self.page.locator("[data-offline-all]").click()
        expect(self.page.locator(".offline-entry .offline-open")).to_be_visible(timeout=20000)
        self.context.clear_cookies()
        account = self.context.new_page()
        account.goto(self.live_server_url + reverse("study:login"))
        expect(self.page.locator("[data-offline-shelf]")).to_have_count(0)
        self.context.set_offline(True)
        self.page.goto(self.live_server_url + "/")
        expect(self.page.locator(".home-page")).to_be_visible()
        task_url = self.live_server_url + reverse("study:task_detail", args=["ee", "tache-1"])
        self.page.goto(task_url)
        expect(self.page.locator("[data-offline-directory]:visible h1")).to_contain_text("Tâche 1")
        expect(self.page.locator("[data-offline-themes]:visible")).to_contain_text("Aucun thème")
        self.page.get_by_role("link", name="Formulations", exact=True).tap()
        expect(self.page.locator("[data-connection-notice]")).to_be_visible()
        expect(self.page).to_have_url(task_url)
        self.page.locator("[data-offline-badge]").tap()
        expect(self.page.locator("[data-offline-empty]")).to_be_visible()
        expect(self.page.locator("[data-offline-access]")).to_be_hidden()
        self.assertIsNone(self.page.evaluate("localStorage.getItem('heureux:offline:access')"))
        self.context.set_offline(False)
        self.client.force_login(factories.make_user("second-reader"))
        self.context.add_cookies([{
            "name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
            "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
        }])
        account.goto(self.live_server_url + reverse("study:offline_library"))
        account.locator("[data-offline-personal]").click()
        expect(account.locator("[data-offline-size]")).to_have_text("Aucun téléchargement")
        self.client.force_login(self.user)
        self.context.add_cookies([{
            "name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
            "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
        }])
        account.reload()
        expect(account.locator("[data-offline-shelf]")).to_be_hidden()
        account.locator("[data-offline-personal]").click()
        account.locator(".offline-entry .offline-open").click()
        account.locator("[data-offline-contents] .offline-open").first.click()
        expect(account.locator(".t1-response__body").first).to_contain_text("Mon invitation personnelle.")

    def test_offline_refresh_on_reconnection_cannot_be_overwritten_by_a_stale_tab(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        factories.make_writing_sujet(task)
        self.open_offline_library()
        self.page.locator("[data-offline-all]").click()
        row = self.page.locator(".offline-entry .offline-open")
        expect(row).to_contain_text("1 fiche", timeout=20000)
        stale = self.context.new_page()
        stale.goto(self.page.url)
        expect(stale.locator(".offline-entry .offline-open")).to_be_visible()
        self.context.set_offline(True)
        self.page.locator("[data-offline-all]").click()
        expect(self.page.locator("[data-connection-notice]")).to_contain_text("connexion Internet")
        self.page.locator("[data-offline-storage] summary").click()
        self.page.locator("[data-offline-sync]").check()
        expect(self.page.locator("[data-offline-sync]")).to_be_enabled()
        factories.make_writing_sujet(task)
        self.context.set_offline(False)
        expect(row).to_contain_text("2 fiches")
        stale.get_by_role("button", name="Retirer Invitations").click()
        stale.locator("[data-confirm-accept]").click()
        expect(stale.locator("[data-offline-status]")).to_contain_text("bibliothèque a changé")
        stale.locator("[data-offline-lock]").click()
        stale.locator("[data-offline-personal]").click()
        expect(stale.locator(".offline-entry .offline-open")).to_contain_text("2 fiches")

    def assert_progress_before_pistes(self, page):
        status = page.locator(".response-sidebar-card--status")
        hints = page.locator(".subject-hints")
        expect(status).to_be_visible()
        expect(hints).to_be_visible()
        expect(status.locator(".subject-progress-control__help")).to_have_count(0)
        expect(status.locator("dt").filter(has_text=re.compile(r"^(Position|Réponses modèles)$"))).to_have_count(0)
        self.assertTrue(status.evaluate("""status => Boolean(
            status.compareDocumentPosition(document.querySelector(".subject-hints"))
                & Node.DOCUMENT_POSITION_FOLLOWING
        )"""))
        progress_box, hints_box = status.bounding_box(), hints.bounding_box()
        self.assertLessEqual(progress_box["y"] + progress_box["height"], hints_box["y"] + 1)
        self.assertLessEqual(hints_box["y"] - progress_box["y"] - progress_box["height"], 24)

    def assert_compact_collection_toolbar(self):
        toolbar = self.page.locator("[data-collection-toolbar]")
        expect(toolbar).to_have_count(1)
        expect(toolbar.locator(".progress, [role='progressbar']")).to_have_count(0)
        geometry = toolbar.evaluate(
            """
            toolbar => {
              const bounds = toolbar.getBoundingClientRect();
              const controls = [...toolbar.querySelectorAll(
                "button, a.btn, input[type='search'], [data-collection-progress]"
              )].map(element => {
                const rect = element.getBoundingClientRect();
                return {
                  width: rect.width, height: rect.height,
                  top: rect.top, bottom: rect.bottom,
                  left: rect.left, right: rect.right,
                };
              });
              return {
                bounds: {left: bounds.left, right: bounds.right, height: bounds.height},
                controls,
                hasSearch: !!toolbar.querySelector("input[type='search']"),
                inputWidth: toolbar.querySelector("input[type='search']")
                  ?.getBoundingClientRect().width,
                nestedForms: toolbar.querySelectorAll("form form").length,
              };
            }
            """
        )
        self.assertEqual(geometry["nestedForms"], 0)
        controls = geometry["controls"]
        for index, control in enumerate(controls):
            self.assertGreaterEqual(control["height"], 32)
            self.assertGreaterEqual(control["left"], geometry["bounds"]["left"] - 1)
            self.assertLessEqual(control["right"], geometry["bounds"]["right"] + 1)
            for other in controls[index + 1:]:
                overlaps = (
                    control["left"] < other["right"] - 1
                    and control["right"] > other["left"] + 1
                    and control["top"] < other["bottom"] - 1
                    and control["bottom"] > other["top"] + 1
                )
                self.assertFalse(overlaps, f"{self.page.url}: {geometry}")
        if self.page.viewport_size["width"] > 760:
            self.assertLessEqual(geometry["bounds"]["height"], 48)
            self.assertLessEqual(
                max(control["top"] for control in controls)
                - min(control["top"] for control in controls),
                2,
            )
        elif geometry["hasSearch"]:
            self.assertLessEqual(geometry["bounds"]["height"], 100)
        if geometry["hasSearch"]:
            self.assertGreaterEqual(geometry["inputWidth"], 180)
        self.assert_no_horizontal_overflow()

    def touch_swipe(self, locator, from_x, to_x, y):
        locator.evaluate(
            """
            (element, points) => {
              const event = (type, x, buttons) => new PointerEvent(type, {
                bubbles: true,
                cancelable: true,
                pointerId: 91,
                pointerType: "touch",
                isPrimary: true,
                button: 0,
                buttons,
                clientX: x,
                clientY: points.y,
              });
              element.dispatchEvent(event("pointerdown", points.fromX, 1));
              for (let step = 1; step <= 5; step += 1) {
                const x = points.fromX
                  + ((points.toX - points.fromX) * step / 5);
                element.dispatchEvent(event("pointermove", x, 1));
              }
              element.dispatchEvent(event("pointerup", points.toX, 0));
            }
            """,
            {"fromX": from_x, "toX": to_x, "y": y},
        )
        self.page.wait_for_timeout(250)

    def _import_ee_tache_three_content(self):
        command = Command()
        months = content.load_ee_tache_three_months()
        task_by_slug = command._import_sections(load_sections())
        theme_by_name = command._import_themes(
            content.ee_tache_three_themes(months),
            task_by_slug,
        )
        family_by_name = command._import_families(
            content.ee_tache_three_families(months)
        )
        responses = content.parse_ee_tache_three_responses(months)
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
        provision_user_study_data(self.user)
        task = task_by_slug["ee/tache-3"]
        return months, task

    def _import_ee_writing_content(self):
        command = Command()
        task_by_slug = command._import_sections(load_sections())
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
        provision_user_study_data(self.user)
        return {
            tache: task_by_slug[f"ee/tache-{tache}"]
            for tache in (1, 2)
        }

    def _import_eo_tache_three_content(self):
        for prompt in Prompt.objects.filter(content_key__startswith="test-prompt:"):
            prompt.number = 10000 + prompt.pk
            prompt.save(update_fields=["number"])
        command = Command()
        tasks = command._import_sections(load_sections())
        themes = command._import_themes(content.load_themes(), tasks)
        _family_map, families = content.parse_families()
        families = command._import_families(families)
        responses = content.parse_responses()
        mapping = command._import_responses(responses, themes, families)
        command._import_prompts(responses, mapping, themes, families)
        command._sync_cards(mapping, user=self.user)
        return tasks["eo/tache-3"]

    def _import_eo_tache_two_content(self):
        command = Command()
        task_by_slug = command._import_sections(load_sections())
        months = content.load_tache_two_subject_months()
        theme_by_name = command._import_themes(
            content.tache_two_themes(months),
            task_by_slug,
        )
        family_by_name = command._import_families(
            content.tache_two_families(months)
        )
        responses = content.parse_tache_two_responses(months)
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
        command._sync_cards(response_by_key, user=self.user)
        return task_by_slug["eo/tache-2"]

    def test_settings_disclosure_keeps_an_invalid_confirmation_visible(self):
        self.page.set_viewport_size({"width": 1183, "height": 844})
        self.page.goto(self.live_server_url + reverse("study:settings"))
        navigation = self.page.get_by_role("navigation", name="Rubriques des réglages")
        expect(navigation.get_by_role("link", name="Compte")).to_have_attribute("aria-current", "page")
        self.assertLess(navigation.bounding_box()["x"], self.page.locator("#settings-account").bounding_box()["x"])
        navigation.get_by_role("link", name="Données").click()
        expect(self.page.get_by_role("link", name="Télécharger mes données")).to_be_visible()
        expect(self.page.locator("#settings-pin")).to_have_count(0)

        self.page.set_viewport_size({"width": 320, "height": 844})
        danger_link = navigation.get_by_role("link", name="Actions irréversibles")
        danger_link.focus()
        danger_link.press("Enter")
        expect(danger_link).to_have_attribute("aria-current", "page")
        row = self.page.locator("#settings-reset")
        summary = row.locator("summary")
        confirmation = row.get_by_label("Tapez « REINITIALISER »")

        expect(confirmation).to_be_hidden()
        summary.focus()
        summary.press("Space")
        expect(confirmation).to_be_visible()
        expect(danger_link).to_have_attribute("aria-current", "page")
        row.get_by_label("Code PIN actuel").fill("482731")
        confirmation.fill("non")
        row.get_by_role("button", name="Réinitialiser définitivement").click()

        expect(confirmation).to_be_visible()
        expect(row.get_by_text("Tapez exactement « REINITIALISER ».")).to_be_visible()
        expect(self.page.locator("#settings-delete")).not_to_have_attribute("open", "")
        self.assert_no_horizontal_overflow()

    @override_settings(ADMIN_PIN="FixtureGenerationPin123")
    def test_corn_can_review_and_delete_all_other_accounts_from_the_account_menu(self):
        factories.make_user("corn", pin="PersonalPin123")
        factories.make_user("second-learner")
        self.context.clear_cookies()
        self.page.goto(self.live_server_url + reverse("study:login"))
        self.page.locator("#id_username").fill("Corn")
        self.page.locator("#id_pin").fill("PersonalPin123")
        self.page.get_by_role("button", name="Continuer").click()
        self.page.get_by_role("button", name="Ouvrir le menu").click()
        self.page.get_by_label("Compte et réglages").click()
        self.page.get_by_role("link", name="Admin", exact=True).click()
        self.page.get_by_role("link", name="Gérer les comptes").click()

        table = self.page.locator("#result_list")
        expect(table.get_by_text("Admin", exact=True)).to_be_visible()
        expect(table.locator("input.action-select")).to_have_count(2)
        self.assert_no_horizontal_overflow()
        for confirm in (False, True):
            self.page.locator("#action-toggle").check()
            self.page.locator('select[name="action"]').select_option("delete_selected")
            self.page.locator('button[name="index"]').click()
            preview = self.page.locator("#content")
            expect(preview).to_contain_text("@browser-user")
            expect(preview).to_contain_text("@second-learner")
            expect(preview).not_to_contain_text("@corn")
            if not confirm:
                preview.locator(".cancel-link").click()
                expect(table.locator("input.action-select")).to_have_count(2)
            else:
                preview.locator('input[type="submit"]').click()
        expect(table.locator("tbody tr")).to_have_count(1)
        expect(table.get_by_role("link", name="corn")).to_be_visible()

    def test_account_menu_continues_to_github_under_the_same_origin_form_policy(self):
        self.page.set_viewport_size({"width": 1183, "height": 844})
        requests = []
        settings_url = self.live_server_url + reverse("study:settings")
        callback = reverse("study:github_copilot_callback")

        def github(route):
            requests.append(route.request)
            route.fulfill(status=200, content_type="text/html", body="<h1>Authorize Heureux</h1>")

        self.page.route(re.compile(r"^https://github\.com/login/oauth/authorize\?"), github)
        with (
            self.settings(
                DEBUG=True,
                COPILOT_GITHUB_CLIENT_ID="fixture-client",
                COPILOT_GITHUB_CLIENT_SECRET="fixture-secret",
                COPILOT_GITHUB_CALLBACK_URL=self.live_server_url + callback,
                COPILOT_TOKEN_ENCRYPTION_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            ),
            mock.patch("study.accounts.github_copilot.connect", return_value=True),
        ):
            start = self.page.goto(settings_url)
            self.assertIn("form-action 'self'", start.headers["content-security-policy"])
            self.page.evaluate("history.replaceState(null, '', '?theme=culture#main')")
            self.page.get_by_label("Compte et réglages").click()
            menu = self.page.locator(".nav__menu")
            connect = menu.get_by_role("button", name="Connecter GitHub")
            for item in (menu.get_by_role("link", name="Stats"), menu.get_by_role("link", name="Réglages"), connect):
                item.hover()
                expect(item).to_have_css("background-color", "rgba(0, 0, 0, 0)")
                expect(item).to_have_css("text-decoration-line", "underline")
            connect.click()
            expect(self.page.get_by_role("heading", name="Authorize Heureux")).to_be_visible(timeout=5000)
            request, = requests
            query = parse_qs(urlsplit(request.url).query)
            self.page.goto(self.live_server_url + reverse(
                "study:github_copilot_callback", query={"code": "fixture-code", "state": query["state"][0]},
            ))
            expect(self.page).to_have_url(settings_url + "?theme=culture&copilot=connected#main")

        self.assertEqual(request.method, "GET")
        self.assertIsNone(request.post_data)
        self.assertEqual(query["code_challenge_method"], ["S256"])

    def assert_session_copy(self, subject, response):
        self.page.evaluate("""() => Object.defineProperty(navigator, "clipboard", {configurable:true,
          value:{writeText: async text => { window.copiedSession = text; }}})""")
        label = "Copier le sujet et ma réponse"
        button = self.page.locator("#lv-subject").get_by_role("button", name=label, exact=True)
        expect(button).to_have_attribute("title", label)
        expect(button.locator('[data-icon="copy"]')).to_be_visible()
        expect(button.locator("[data-prompt-copy-label]")).to_have_class("sr-only")
        button.click()
        self.assertEqual(self.page.evaluate("window.copiedSession"), f"Sujet :\n{subject}\n\nMa réponse :\n{response}")

    @override_settings(GROQ_API_KEY="")
    def test_writing_simulation_uses_inline_timer_and_shared_delete_confirmation(self):
        task = factories.make_task(factories.make_part("ee"), "tache-1")
        sujet = factories.make_writing_sujet(task)
        next_sujet = factories.make_writing_sujet(
            task, slug="deuxieme", category=sujet.category, order=sujet.order + 1,
        )
        setup = self.live_server_url + reverse("study:ee1_simulation", query={"sujet_id": sujet.pk})
        next_setup = self.live_server_url + reverse("study:ee1_simulation", query={"sujet_id": next_sujet.pk})
        self.page.set_viewport_size({"width": 320, "height": 900})
        self.page.goto(setup)

        def stage_layout(label, key):
            track = self.page.get_by_role("list", name="Déroulé de la séance")
            title = self.page.locator("#lv-title")
            expect(track.locator(".lv-step__name")).to_have_text(["Consigne", "Rédaction", "Bilan"])
            expect(track.locator('[aria-current="step"]')).to_have_attribute("data-step", key)
            expect(self.page.locator("#lv-kicker")).to_have_text(label)
            expect(title).to_have_text("Simulation")
            subject = self.page.locator("#lv-subject")
            expect(subject.locator("summary")).to_have_text("Sujet")
            expect(subject.locator("p").first).to_have_text(sujet.prompt)
            bar = track.locator('[aria-current="step"] .lv-step__bar')
            self.assertAlmostEqual(bar.bounding_box()["width"], bar.locator("i").bounding_box()["width"], delta=1)
            self.assertLess(track.bounding_box()["y"], title.bounding_box()["y"])
            self.assertLess(title.bounding_box()["y"], subject.bounding_box()["y"])
            self.assert_no_horizontal_overflow()
            return title.evaluate("node => [node.offsetLeft, getComputedStyle(node).color, getComputedStyle(node).fontSize]")

        shared_heading = stage_layout("Consigne", "reading")
        nav = self.page.get_by_role("navigation", name="Navigation entre les sujets")
        nav.get_by_role("link", name=re.compile(r"^Sujet suivant")).click()
        expect(self.page).to_have_url(next_setup)
        nav.get_by_role("button", name=re.compile(r"Sujet 2 sur 2")).click()
        nav.get_by_role("option", name=re.compile(r"^Sujet 1 ")).click()
        expect(self.page).to_have_url(setup)
        start = self.page.get_by_role("button", name="Démarrer", exact=True)
        hit_area = start.bounding_box()
        setup_area = self.page.locator(".lv-setup").bounding_box()
        self.assertAlmostEqual(hit_area["x"] + hit_area["width"] / 2, setup_area["x"] + setup_area["width"] / 2, delta=1)
        self.assertGreater(hit_area["width"], hit_area["height"])
        expect(start).to_have_text("Démarrer")
        expect(start.locator('[data-icon="play"]')).to_be_visible()
        start.click()
        self.assertEqual(stage_layout("Rédaction", "live"), shared_heading)
        expect(self.page.locator("#lv-subject [data-prompt-copy]")).to_be_hidden()
        self.page.locator("#writing-body").fill("Ce brouillon reste en place.")
        self.assert_session_copy(sujet.prompt, "Ce brouillon reste en place.")
        for label, icon in (("Enregistrer le brouillon", "save"), ("Remettre la réponse", "check")):
            button = self.page.get_by_role("button", name=label)
            expect(button).to_have_text("")
            svg = button.locator(f'[data-icon="{icon}"]')
            expect(svg).to_be_visible()
            self.assertGreater(svg.locator("use").evaluate("node => node.getBBox().width"), 0)
        timer = self.page.locator(".ee1-timer-control")
        apply = timer.get_by_role("button", name="Appliquer le temps")
        expect(apply).to_be_hidden()
        timer.locator("summary").click()
        minutes = timer.get_by_role("spinbutton", name="Minutes")
        seconds = timer.get_by_role("spinbutton", name="Secondes")
        minutes.fill("7")
        seconds.fill("30")
        expect(apply).to_have_text("")
        expect(apply.locator('[data-icon="check"]')).to_be_visible()
        self.assertEqual(timer.locator(".ee1-timer-control__form").evaluate("el => getComputedStyle(el).position"), "static")
        self.assertLessEqual(seconds.bounding_box()["x"] + seconds.bounding_box()["width"], apply.bounding_box()["x"])
        self.assert_no_horizontal_overflow()
        apply.click()
        expect(timer).not_to_have_attribute("open", "")
        expect(self.page.get_by_role("timer")).to_contain_text(re.compile(r"07:(29|30)"))
        expect(self.page.locator("#writing-body")).to_have_value("Ce brouillon reste en place.")

        draft = "Même abandonné, mon dernier texte reste disponible."
        self.page.locator("#writing-body").fill(draft)
        abandon = self.page.get_by_role("button", name="Abandonner la séance")
        dialog = self.page.locator("[data-confirm-dialog]")
        abandon.click()
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        expect(self.page.locator("#writing-body")).to_have_value(draft)
        abandon.click()
        dialog.get_by_role("button", name="Abandonner", exact=True).click()
        expect(self.page.get_by_text("Cette session a été abandonnée", exact=False)).to_be_visible()
        expect(self.page.locator("#lv-transcript")).to_contain_text(draft)
        self.assertEqual(stage_layout("Bilan", "done"), shared_heading)

        self.page.goto(setup)
        saved = self.page.locator(".lv-saved li")
        delete = saved.get_by_role("button", name="Supprimer la séance du")
        expect(delete.locator('[data-icon="trash"]')).to_be_visible()
        delete.click()
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        expect(saved).to_have_count(1)
        delete.click()
        with self.page.expect_navigation():
            dialog.locator("[data-confirm-accept]").click()
        expect(saved).to_have_count(0)
        self.assertEqual(self.page.url, setup)

    @override_settings(GROQ_API_KEY="")
    def test_writing_simulation_text_uses_the_available_card_width(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        sujet = factories.make_writing_sujet(
            task, category="voyages", category_label="Voyages",
            prompt=(
                "Racontez une excursion dans un lieu que vous ne connaissiez pas. "
                "Décrivez ce que vous y avez découvert et expliquez ce qui vous a marqué."
            ),
        )
        self.page.goto(self.live_server_url + reverse("study:ee2_simulation", query={"sujet_id": sujet.pk}))
        self.page.get_by_role("button", name="Démarrer", exact=True).click()
        consigne = self.page.locator(".lv-subject__consigne")
        subject_card = self.page.locator(".lv-subject", has=consigne)
        expect(subject_card).to_have_css("border-radius", "8px")
        expect(subject_card.locator(":scope > summary")).to_have_css(
            "border-top-left-radius", "7px",
        )
        expect(self.page.locator("#writing-form")).to_have_css("border-radius", "8px")
        read_aloud = consigne.get_by_role("button", name="Lire la consigne en français")
        for width in (320, 1280):
            with self.subTest(stage="live", width=width):
                self.page.set_viewport_size({"width": width, "height": 900})
                prompt = consigne.locator("#writing-prompt-text").bounding_box()
                gap = consigne.evaluate("node => parseFloat(getComputedStyle(node).columnGap)")
                self.assertAlmostEqual(
                    prompt["x"] + prompt["width"] + gap, read_aloud.bounding_box()["x"], delta=1,
                )
                self.assert_no_horizontal_overflow()

        body = (
            f"Référence de l’excursion : {'A' * 90}\n\n"
            + " ".join(["Voici un souvenir de cette excursion."] * 20)
        )
        self.page.locator("#writing-body").fill(body)
        self.page.get_by_role("button", name="Remettre la réponse").click()
        original = self.page.locator("#lv-transcript .lv-written-response")
        self.assertEqual(original.text_content(), body)
        self.assert_session_copy(sujet.prompt, WritingSimulationAttempt.objects.get(user=self.user).body)
        expect(self.page.locator("#lv-transcript")).to_have_css("border-radius", "8px")
        for width in (320, 1280):
            self.page.set_viewport_size({"width": width, "height": 900})
            for content, reference in (
                ("#lv-subject-prompt", ".lv-subject__body"),
                ("#lv-transcript .lv-written-response", ".lv-writing-tools--original"),
            ):
                with self.subTest(width=width, content=content):
                    self.assertAlmostEqual(
                        self.page.locator(content).bounding_box()["width"],
                        self.page.locator(reference).bounding_box()["width"],
                        delta=1,
                    )
            self.assert_no_horizontal_overflow()

    def test_writing_timer_counts_negative_without_posting_or_leaving_the_editor(self):
        task = factories.make_task(factories.make_part("ee"), "tache-1")
        sujet = factories.make_writing_sujet(task)
        self.page.clock.install()
        self.page.goto(self.live_server_url + reverse("study:ee1_simulation", query={"sujet_id": sujet.pk}))
        self.page.get_by_role("button", name="Démarrer", exact=True).click()
        url = self.page.url
        draft = self.page.locator("#writing-body")
        draft.fill("Mon brouillon reste modifiable.")
        timer = self.page.get_by_role("timer")
        posts = []
        self.page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else None)
        remaining = int(timer.get_attribute("data-remaining"))

        self.page.clock.fast_forward((remaining + 2) * 1000)
        expect(timer).to_contain_text(re.compile(r"-00:0[23]"))
        self.page.clock.fast_forward(3000)
        expect(timer).to_contain_text(re.compile(r"-00:0[56]"))
        self.page.clock.set_system_time(self.page.evaluate("new Date(Date.now() + 5000).toISOString()"))
        self.page.evaluate("window.dispatchEvent(new Event('pageshow'))")
        expect(timer).to_contain_text(re.compile(r"-00:1[01]"))
        expect(self.page).to_have_url(url)
        expect(draft).to_have_value("Mon brouillon reste modifiable.")
        expect(draft).to_be_editable()
        expect(self.page.get_by_role("button", name="Remettre la réponse")).to_be_enabled()
        self.assertEqual(posts, [])

    @override_settings(GROQ_API_KEY="")
    def test_comparison_studio_counts_and_preserves_each_section(self):
        _, task = self._import_ee_tache_three_content()
        self.page.goto(self.live_server_url + reverse("study:task_detail", args=["ee", task.slug]))
        self.page.locator(".task-nav").get_by_role("link", name="Simulation").click()
        expect(self.page).to_have_url(self.live_server_url + reverse("study:ee3_subject_picker"))
        self.page.get_by_role("button", name="Dédupliquer", exact=True).click()
        expect(self.page).to_have_url(self.live_server_url + reverse("study:ee3_subject_picker", query={"deduplicate": "0"}))
        self.page.locator("[data-simulation-picker-results] tbody tr").first.get_by_role("link").click()
        prompt = Prompt.objects.get(pk=parse_qs(urlsplit(self.page.url).query)["sujet_id"][0])
        _, source = catalogue.ee_tache_three_sources_by_key()[prompt.content_key]
        sources = self.page.locator(".ee-source-doc")
        expect(sources).to_have_count(2)
        expect(sources.first).to_contain_text(source.document1)
        expect(sources.last).to_contain_text(source.document2)
        self.page.set_viewport_size({"width": 1280, "height": 900})
        self.assertAlmostEqual(sources.first.bounding_box()["y"], sources.last.bounding_box()["y"], delta=1)
        self.page.set_viewport_size({"width": 320, "height": 900})
        self.assertGreater(sources.last.bounding_box()["y"], sources.first.bounding_box()["y"])
        self.assert_no_horizontal_overflow()
        self.page.get_by_role("button", name="Démarrer", exact=True).click()
        expect(self.page.get_by_role("heading", name="Document 1")).to_be_visible()
        expect(self.page.get_by_role("heading", name="Document 2")).to_be_visible()
        title = self.page.get_by_role("textbox", name="Titre (facultatif)")
        title.fill("Regards croisés")
        synthesis = " ".join(["Résumé"] * 40)
        opinion = " ".join(["Exemple"] * 80)
        self.page.get_by_role("textbox", name="Synthèse neutre").fill(synthesis)
        self.page.get_by_role("textbox", name="Point de vue argumenté").fill(opinion)
        expect(self.page.locator("#writing-body-word-status")).to_contain_text("40 mots")
        expect(self.page.locator("#writing-position-word-status")).to_contain_text("80 mots")
        expect(self.page.locator("[data-writing-word-count-display]")).to_have_text("122")
        subject = (
            f"{content.ee_tache_three_instruction(prompt.text)}\n\n"
            f"Document 1 :\n{source.document1}\n\nDocument 2 :\n{source.document2}"
        )
        response = f"Regards croisés\n\n{synthesis}\n\n{opinion}"
        self.assert_session_copy(subject, response)
        self.assert_no_horizontal_overflow()
        self.page.get_by_role("button", name="Enregistrer le brouillon").click()
        expect(title).to_have_value("Regards croisés")
        expect(self.page.get_by_role("textbox", name="Synthèse neutre")).to_have_value(synthesis)
        expect(self.page.get_by_role("textbox", name="Point de vue argumenté")).to_have_value(opinion)
        self.page.get_by_role("button", name="Remettre la réponse").click()
        expect(self.page.locator("#lv-transcript")).to_contain_text("Regards croisés")
        expect(self.page.get_by_role("heading", name="Synthèse neutre · 40 / 40–60 mots")).to_be_visible()
        expect(self.page.get_by_role("heading", name="Point de vue argumenté · 80 / 80–120 mots")).to_be_visible()
        self.assert_no_horizontal_overflow()
        done = self.page.locator(".lv-heading-actions").get_by_role("checkbox")
        self.click_subject_marker(done)
        expect(done).to_be_checked()
        self.page.get_by_role("link", name="Nouvelle simulation").click()
        expect(self.page.locator("[data-simulation-picker-results] tbody tr").first.get_by_role("checkbox")).to_be_checked()
        self.page.get_by_role("link", name="Séances enregistrées").click()
        self.assert_no_horizontal_overflow()
        self.page.locator(".lv-saved li a").click()
        expect(self.page.locator("#lv-transcript")).to_contain_text("Regards croisés")
        self.assert_session_copy(subject, response)
        self.page.get_by_role("link", name="Étudier ce sujet").click()
        expect(self.page).to_have_url(self.live_server_url + prompt_detail_url(prompt) + "?deduplicate=0")
        expect(self.page.locator("[data-subject-completion-form]").get_by_role("checkbox")).to_be_checked()
        self.assert_no_horizontal_overflow()
        self.page.get_by_role("link", name="Lancer la simulation écrite").click()
        expect(self.page).to_have_url(self.live_server_url + reverse("study:ee3_simulation", query={
            "sujet_id": prompt.pk, "deduplicate": "0",
        }))

    @override_settings(
        EE1_EVALUATION_PROVIDER="groq", GEMINI_API_KEY="fixture-gemini-key", GROQ_API_KEY="fixture-groq-key",
        CLOUDFLARE_WORKERS_API_KEY="fixture-workers-token", CLOUDFLARE_ACCOUNT_ID="0123456789abcdef" * 2,
    )
    def test_written_simulation_debrief_retries_and_separates_original_from_edits(self):
        task = factories.make_task(factories.make_part("ee"), "tache-1")
        sujet = factories.make_writing_sujet(task)
        next_sujet = factories.make_writing_sujet(task)
        setup = reverse("study:ee1_simulation")
        self.page.goto(f"{self.live_server_url}{setup}?sujet_id={sujet.pk}")
        self.page.get_by_role("button", name="Démarrer", exact=True).click()
        invitation = "Je vous invite a dîner."
        wish = "J’aimerais que vous veniez samedi."
        developed = "J’aimerais que vous veniez samedi : on aura le temps de discuter autour du repas."
        colour, fluent_colour = "en couleur bleue", "en bleu"
        thanks, advance_thanks = "Merci encore", "Merci d’avance"
        body = (
            f"  {invitation}\n{wish}\nLa salle sera décorée {colour}.\n{thanks} de me confirmer votre présence.\n\n"
            "**Bonjour** " + " ".join(["Bonjour"] * 50) + "\n<Nora>\n  "
        )
        revised = (
            f"Bonjour !\n\n{developed}\n\nLa salle sera décorée {fluent_colour}. "
            f"{advance_thanks} de me confirmer votre présence."
        )
        self.page.locator("#writing-body").fill(body)
        submit = self.page.get_by_role("button", name="Remettre la réponse")
        expect(submit).to_have_accessible_description("Envoi à Groq (Qwen 3.8 27B) : réponse, consigne.")
        self.assertLessEqual(submit.evaluate("button => parseFloat(getComputedStyle(button).paddingInlineStart)"), 12)
        attempt_id = urlsplit(self.page.url).path.rstrip("/").rsplit("/", 1)[-1]
        evaluation_url = reverse("study:ee1_simulation_evaluate", args=[attempt_id])
        report = {
            "score": 12, "cefr": "B2", "nclc": "NCLC 8", "nclcRange": "NCLC 7 à NCLC 8",
            "scoreRange": {"min": 10, "max": 13}, "confidence": "",
            "verdict": "Le message est clair.", "uncertainty": "",
            "gradeRationale": "Le but est formulé dès le début.", "gradeEvidence": [invitation, wish],
            "taskCompliance": [
                {"item": "Invitation", "status": "Met", "evidence": "You invite your friends to dinner.", "quote": invitation},
                {"item": "Heure", "status": "Missing", "evidence": "There is no time for dinner.", "quote": ""},
            ],
            "strengths": [{"quote": invitation, "text": "You state your invitation directly."}],
            "verbFeedback": [{
                "quote": wish,
                "text": "The subjunctive « veniez » fits the wish introduced by « j’aimerais que ».",
            }],
            "criteria": [
                {"key": "linguistic", "rating": "Adequate", "evidence": "Il manque un accent.", "quotes": [invitation, wish]},
                {"key": "pragmatic", "rating": "Strong", "evidence": "Le but est clair.", "quotes": [invitation]},
                {"key": "sociolinguistic", "rating": "Strong", "evidence": "Le ton est adapté.", "quotes": [wish]},
            ],
            "corrections": [{"before": "a dîner", "after": "à dîner", "type": "Orthographe", "why": "Il faut un accent."}],
            "relevance": [
                {"quote": invitation, "decision": "Keep", "why": "The invitation is the purpose of the message."},
                {"quote": "Bonjour Bonjour", "decision": "Cut", "why": "One greeting is enough."},
                {"quote": wish, "decision": "Develop", "replacement": developed,
                 "why": "Explain why you’d like to have your friends over: to spend time together."},
                {"quote": colour, "decision": "Rephrase", "replacement": fluent_colour,
                 "why": "The shorter colour phrase is more natural."},
                {"quote": thanks, "decision": "Context", "replacement": advance_thanks,
                 "why": "You’re asking for a reply that hasn’t come yet."},
            ],
            "upgrades": ["Try « Ça vous dit ? » if you want to ask for a reply."],
            "priorities": ["Write the preposition « à » before « dîner »."],
            "improvedResponse": revised,
            "improvedWordCount": len(revised.split()),
            "proposalTarget": "NCLC 7",
        }
        corrected = body.replace("a dîner", "à dîner")
        groq_report = {
            **{key: value for key, value in report.items() if key != "verbFeedback"},
            "score": 11, "scoreRange": {"min": 10, "max": 12}, "nclc": "NCLC 7", "priorities": [],
            "gradeRationale": "", "gradeEvidence": [invitation], "strengths": [],
            "criteria": [{**entry, "quotes": [invitation]} for entry in report["criteria"]],
            "corrections": [{**report["corrections"][0], "why": "Accent grave sur la préposition."}],
            "relevance": report["relevance"][:1], "upgrades": [],
            "improvedResponse": corrected, "improvedWordCount": len(corrected.split()), "proposalFromCorrections": True,
        }
        csrf_probe = []
        workers_requests = []
        replies = iter([
            None,
            (200, {"status": "unavailable", "error": "Le bilan est illisible. Votre réponse reste disponible."}),
            (202, {"status": "processing"}),
            (502, {}),
            (200, {"status": "ready", "report": report}),
        ])

        def evaluation_reply(route):
            provider = (
                parse_qs(urlsplit(route.request.url).query).get("provider", [None])[0]
                if route.request.method == "GET" else route.request.post_data_json["provider"]
            )
            if provider == "groq":
                route.fulfill(json={"status": "ready", "report": groq_report})
                return
            workers_requests.append(route.request.method)
            reply = next(replies)
            if reply is None:
                response = route.fetch()
                csrf_probe.append(response.status)
                route.fulfill(response=response)
            else:
                status, payload = reply
                route.fulfill(status=status, json=payload)

        self.page.route(re.compile(re.escape(evaluation_url) + r"(?:\?[^#]*)?$"), evaluation_reply)
        with mock.patch.object(writing_simulation.evaluations, "wake") as wake:
            submit.click()
            expect(self.page.locator("#lv-level")).to_have_text("10–12/20")
        wake.assert_called_once_with("groq")
        proposal = self.page.locator("#lv-proposal")
        original = self.page.locator("#lv-transcript .lv-written-response")
        self.assertEqual(original.text_content(), body)
        expect(original).to_have_css("white-space", "pre-wrap")
        expect(self.page.locator("#lv-transcript [data-writing-corrections]")).to_have_count(0)
        expect(proposal).to_be_visible()
        expect(proposal.locator("[data-writing-corrections] ins")).to_have_text("à dîner")
        expect(proposal.get_by_role("heading", name="Version partielle")).to_be_visible()
        expect(proposal.locator("[data-writing-rewrite-note]")).to_contain_text("Vérifiez les points signalés")
        self.assertEqual(proposal.locator("#lv-proposal-lines p").all_text_contents(), corrected.split("\n\n"))
        title = self.page.get_by_role("heading", name="Simulation", exact=True)
        expect(self.page.locator("#lv-kicker")).to_have_text("Bilan")
        subject_card = self.page.locator("#lv-subject")
        prompt = subject_card.locator("#lv-subject-prompt")
        expect(prompt).to_have_text(sujet.prompt)
        expect(subject_card.locator("#lv-status")).to_have_text("Séance enregistrée.")
        expect(subject_card.locator(".lv-glance")).to_contain_text(sujet.category_label)
        subject_card.locator("summary").click()
        expect(prompt).to_be_hidden()
        expect(self.page.locator("#lv-level")).to_be_visible()
        subject_card.locator("summary").click()
        expect(prompt).to_be_visible()
        breadcrumb = self.page.get_by_role("navigation", name="Fil d’Ariane")
        expect(breadcrumb).to_contain_text(sujet.category_label)
        expect(breadcrumb.get_by_role("link", name="Simulation")).to_have_attribute("href", reverse("study:simulation"))
        expect(breadcrumb.get_by_role("link", name="Expression écrite", exact=True)).to_have_attribute(
            "href", reverse("study:simulation_track", args=["ee"]),
        )
        trigger = title.locator("..").get_by_role("button", name="Choisir le modèle d’évaluation")
        models = self.page.get_by_role("group", name="Modèles d’évaluation")
        expect(models).to_be_hidden()
        trigger.click()
        expect(models.get_by_role("button")).to_have_text(["Groq", "Workers"])
        expect(models.get_by_role("button", name="Workers")).to_be_visible()
        self.page.keyboard.press("Tab")
        expect(models.get_by_role("button", name="Groq")).to_be_focused()
        self.page.keyboard.press("Escape")
        expect(models).to_be_hidden()
        expect(trigger).to_be_focused()

        def select_model(name):
            trigger.click()
            models.get_by_role("button", name=name).click()

        csrf = next(cookie for cookie in self.context.cookies(self.live_server_url) if cookie["name"] == settings.CSRF_COOKIE_NAME)
        self.context.add_cookies([{**csrf, "value": "a" * 32}])
        with self.page.expect_request(lambda request: request.method == "POST" and request.url.endswith(evaluation_url)) as request:
            select_model("Workers")
        self.assertEqual(request.value.post_data_json, {"consent": True, "provider": "cloudflare"})
        expect(self.page.get_by_role("status").filter(has_text="Un autre bilan est déjà en cours.")).to_be_visible()
        self.assertEqual(csrf_probe, [409])  # The rotated cookie passed Django's real CSRF check.
        expect(proposal).to_be_visible()
        expect(self.page.locator("#lv-level")).to_have_text("10–12/20")
        select_model("Workers")
        expect(self.page.get_by_role("status").filter(has_text="Le bilan est illisible")).to_be_visible()
        self.assertEqual(original.text_content(), body)
        select_model("Workers")
        expect(self.page.get_by_role("status").filter(has_text="Vérification de l’état du bilan")).to_be_visible()
        expect(self.page.locator("#lv-level")).to_have_text("10–13/20")
        self.assertEqual(workers_requests, ["POST", "POST", "POST", "GET", "GET"])
        expect(self.page.locator("[data-writing-score]")).to_contain_text("NCLC 7 à NCLC 8")
        expect(self.page.locator("[data-writing-score]")).not_to_contain_text("confiance")
        expect(self.page.get_by_role("heading", name="Au prochain essai")).to_be_visible()
        notes = self.page.locator("[data-writing-strengths]")
        expect(notes.locator("li")).to_contain_text(["You state your invitation directly.", "The subjunctive « veniez »"])
        expect(self.page.get_by_role("heading", name="Temps et modes")).to_have_count(0)
        compliance = self.page.locator("[data-writing-compliance]")
        expect(compliance.locator("li")).to_contain_text(["Invitation · Satisfait", "Heure · Manquant"])
        criteria = self.page.locator("[data-writing-criteria]")
        for label, rating in (("Linguistique", "Adequate"), ("Pragmatique", "Strong"), ("Sociolinguistique", "Strong")):
            row = criteria.get_by_role("row").filter(
                has=self.page.get_by_role("rowheader", name=label, exact=True),
            )
            expect(row.get_by_role("cell", name=rating, exact=True)).to_be_visible()
        assessment = self.page.locator("#lv-assessment")
        expect(assessment).not_to_contain_text("/5")
        expect(assessment.get_by_text("Passages cités", exact=True)).to_have_count(0)
        expect(assessment.locator("q")).to_have_count(0)
        expect(assessment).not_to_contain_text(re.compile(r"\[\d+\]"))
        expect(assessment.locator("[data-writing-grade-rationale]")).to_have_text(report["gradeRationale"])
        corrections = proposal.locator("[data-writing-corrections]")
        expect(corrections.locator("del")).to_have_text("a dîner")
        expect(corrections.locator("ins")).to_have_text("à dîner")
        expect(corrections.locator("strong")).to_have_text(["Orthographe", "Fluidité · facultatif", "Contexte · facultatif"])
        expect(corrections.locator("q")).to_have_text([colour, fluent_colour, thanks, advance_thanks])
        suggestions = proposal.locator("[data-writing-suggestions]")
        expect(suggestions.locator("li")).to_contain_text([
            "One greeting is enough.", "to spend time together.", "Try « Ça vous dit ? »",
        ])
        expect(suggestions.get_by_text("Développer")).to_be_visible()
        expect(suggestions.locator("q")).to_have_text(["Bonjour Bonjour", wish, developed])
        expect(suggestions).not_to_contain_text("Garder")
        expect(self.page.get_by_text("À vérifier", exact=True)).to_have_count(0)
        expect(proposal.get_by_role("heading", name="Version révisée")).to_be_visible()
        expect(proposal.get_by_text("Exemple d’entraînement · objectif NCLC 7.")).to_be_visible()
        expect(proposal.locator("#lv-proposal-lines p")).to_have_text(report["improvedResponse"].split("\n\n"))
        for width in (320, 390, 1280):
            self.page.set_viewport_size({"width": width, "height": 900})
            cards = [self.page.locator(f"#lv-{name}").bounding_box()["y"] for name in ("assessment", "transcript", "proposal")]
            self.assertLess(cards[0], cards[1])
            self.assertLess(cards[1], cards[2])
            heading, sparkle = title.bounding_box(), trigger.bounding_box()
            self.assertAlmostEqual(heading["y"] + heading["height"] / 2, sparkle["y"] + sparkle["height"] / 2, delta=1)
            self.assertLessEqual(heading["x"] + heading["width"], sparkle["x"])
            self.assert_no_horizontal_overflow()
        actions = self.page.locator(".lv-title-row .lv-heading-actions")
        expect(actions.get_by_role("link", name="Étudier ce sujet").locator('[data-icon="book-open"]')).to_be_visible()
        expect(self.page.get_by_role("navigation", name="Actions de fin de session")).to_have_count(0)
        self.page.set_viewport_size({"width": 390, "height": 900})
        retry = actions.get_by_role("link", name="Nouvelle simulation")
        retry_box = retry.bounding_box()
        self.assertAlmostEqual(retry_box["width"], retry_box["height"], delta=1)
        expect(retry).to_have_text("")
        expect(retry.locator('[data-icon="reset"]')).to_be_visible()
        self.page.locator("#lv-assessment > summary").click()
        expect(trigger).to_be_visible()
        select_model("Groq")
        expect(self.page.locator("#lv-level")).to_have_text("10–12/20")
        expect(self.page.locator("#lv-assessment")).to_have_attribute("open", "")
        expect(corrections).to_contain_text("Accent grave sur la préposition.")
        expect(corrections.locator("q")).to_have_count(0)
        expect(notes).to_be_hidden()
        expect(suggestions).to_be_hidden()
        expect(self.page.get_by_role("heading", name="Au prochain essai")).to_have_count(0)
        self.assertEqual(original.text_content(), body)
        expect(proposal.get_by_role("heading", name="Version partielle")).to_be_visible()
        expect(proposal.get_by_text("Exemple d’entraînement · objectif NCLC 7.")).to_have_count(0)
        self.assertEqual(proposal.locator("#lv-proposal-lines p").all_text_contents(), corrected.split("\n\n"))

        retry.click()
        expect(self.page).to_have_url(self.live_server_url + reverse("study:ee1_subject_picker"))
        self.page.get_by_role("link", name=f"Pratiquer : {next_sujet.prompt}", exact=True).click()
        self.page.get_by_role("button", name="Démarrer", exact=True).click()
        expect(self.page.locator("#writing-prompt-text")).to_have_text(next_sujet.prompt)
        expect(self.page.locator("#writing-body")).to_have_value("")

    @override_settings(GROQ_API_KEY="")
    def test_written_proposal_editor_saves_a_private_copy_and_copies_both_versions(self):
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              value: { writeText: text => {
                window.__copiedResponse = text;
                return Promise.resolve();
              }}
            });
            """
        )
        task = factories.make_task(factories.make_part("ee"), "tache-3")
        originals = ("  Les textes parlent de la lectur.\r\n<Résumé>  ", "Je préfère lire un livr dans le train.")
        corrections = [
            {"before": before, "after": after, "type": "Orthographe", "why": "Mot incomplet."}
            for before, after in (("lectur", "lecture"), ("livr", "livre"))
        ]
        report = {
            "score": 12, "taskCompliance": [], "criteria": [], "strengths": [],
            "corrections": corrections, "relevance": [], "upgrades": [], "priorities": [],
            "improvedResponse": "",
        }
        attempt = WritingSimulationAttempt.objects.create(
            user=self.user, task=task, deadline_at=timezone.now(), status=WritingSimulationAttemptStatus.SUBMITTED,
            snapshot={"prompt": "Comparez les deux points de vue.", "documents": ["Document A", "Document B"]},
            body=originals[0], position_body=originals[1],
            evaluation_status=WritingSimulationEvaluationStatus.READY, evaluation=report,
        )
        url = reverse("study:ee3_simulation_attempt", args=[attempt.pk])
        endpoint = reverse("study:ee3_simulation_evaluate", args=[attempt.pk])
        self.page.set_viewport_size({"width": 320, "height": 900})
        self.page.goto(self.live_server_url + url)
        proposal = self.page.locator("#lv-proposal")
        expect(proposal.get_by_role("heading", name="Version corrigée")).to_be_visible()
        expect(self.page.get_by_role("button", name="Actualiser le bilan")).to_be_hidden()
        expect(proposal.locator("[data-writing-rewrite-note]")).to_contain_text("La réponse à la consigne peut rester incomplète.")
        self.page.get_by_role("button", name="Copier ma réponse").click()
        self.assertEqual(self.page.evaluate("window.__copiedResponse"), "\n\n".join(originals))
        copy = proposal.locator('[data-prompt-copy-source="writing-proposal-copy"]')
        copy.click()
        corrected = ("  Les textes parlent de la lecture.\n<Résumé>  ", "Je préfère lire un livre dans le train.")
        self.assertEqual(self.page.evaluate("window.__copiedResponse"), "\n\n".join(corrected))

        edit = proposal.get_by_role("button", name="Modifier la proposition")
        edit.click()
        synthesis = proposal.get_by_role("textbox", name="Synthèse neutre")
        opinion = proposal.get_by_role("textbox", name="Point de vue argumenté")
        expect(synthesis).to_be_focused()
        expect(synthesis).to_have_value(corrected[0])
        expect(opinion).to_have_value(corrected[1])
        synthesis.fill("Ce brouillon sera annulé.")
        proposal.get_by_role("button", name="Annuler").click()
        expect(edit).to_be_focused()
        edit.click()
        expect(synthesis).to_have_value(corrected[0])
        revised = (
            "### Deux façons de lire\n\nLes textes opposent **deux pratiques**.\n<Résumé>\n\n"
            "Ton texte | Correction | Explication\n"
            "« la lectur » | « la **lecture** » | Mot incomplet.\n"
            "« un livr » | « un livre » | Il manque un e.",
            "Pour ma part, je lis en voyage.\n\n- Dans le train\n- À l’hôtel",
        )
        synthesis.fill(revised[0])
        opinion.fill(revised[1])
        self.assert_no_horizontal_overflow()
        save = proposal.get_by_role("button", name="Enregistrer la proposition")
        self.page.route("**" + endpoint, lambda route: route.fulfill(status=503, body=""))
        save.click()
        expect(proposal.get_by_role("status")).to_contain_text("Vos modifications sont toujours dans l’éditeur.")
        expect(opinion).to_have_value(revised[1])
        self.page.unroute("**" + endpoint)
        save.click()
        expect(edit).to_be_focused()
        expect(proposal.locator("[data-writing-proposal-status]")).to_be_empty()
        expect(proposal.get_by_role("heading", name="Version personnalisée (modifiée)")).to_be_visible()
        preview = proposal.locator("#lv-proposal-lines")
        expect(preview.get_by_role("heading", name="Deux façons de lire", level=3)).to_be_visible()
        table = preview.get_by_role("table")
        expect(table).to_be_visible()
        expect(table.get_by_role("columnheader")).to_have_text(["Ton texte", "Correction", "Explication"])
        expect(table.locator("tbody tr")).to_have_count(2)
        expect(table.locator("strong")).to_have_text("lecture")
        expect(preview.locator("p strong")).to_have_text("deux pratiques")
        expect(preview.locator("p br")).to_have_count(1)
        expect(preview).to_contain_text("<Résumé>")
        expect(preview.get_by_role("listitem")).to_have_text(["Dans le train", "À l’hôtel"])
        tools = proposal.locator(".lv-writing-proposal-tools")
        for width in (1280, 320):
            self.page.set_viewport_size({"width": width, "height": 900})
            self.assertAlmostEqual(preview.bounding_box()["width"], tools.bounding_box()["width"], delta=1)
            self.assert_no_horizontal_overflow()
        expect(proposal.locator("[data-writing-rewrite-note]")).to_be_hidden()
        expect(self.page.locator("#lv-level")).to_have_text("12/20")
        copy.click()
        self.assertEqual(self.page.evaluate("window.__copiedResponse"), "\n\n".join(revised))

        status_reads = []

        def block_status(route):
            status_reads.append(route.request.method)
            route.abort()

        self.page.route(lambda url: urlsplit(url).path == endpoint, block_status)
        self.page.reload()
        expect(proposal.get_by_role("heading", name="Version personnalisée (modifiée)")).to_be_visible()
        self.assertEqual(status_reads, [])
        expect(preview.get_by_role("heading", name="Deux façons de lire", level=3)).to_be_visible()
        expect(preview.get_by_role("listitem")).to_have_text(["Dans le train", "À l’hôtel"])
        expect(table.get_by_role("cell", name="Il manque un e.")).to_be_visible()
        edit.click()
        expect(synthesis).to_have_value(revised[0])
        expect(opinion).to_have_value(revised[1])
        attempt.refresh_from_db()
        self.assertEqual((attempt.body, attempt.position_body, attempt.evaluation), (*originals, report))

    def test_written_bilan_refresh_keeps_the_saved_proposal_editable_without_a_new_draft(self):
        task = factories.make_task(factories.make_part("ee"), "tache-3")
        provider = "copilot-mai"
        previous = {
            "score": 10, "taskCompliance": [], "criteria": [], "strengths": [],
            "corrections": [], "relevance": [], "upgrades": [], "priorities": [],
            "improvedParts": ["Synthèse proposée.", "Argument proposé."],
        }
        current = {
            **previous, "score": 13, "graderVersion": writing_evaluation.GRADER_VERSION,
            "improvedParts": [], "improvedResponse": "",
        }
        edits = ["Ma synthèse personnelle.", "Mon argument personnel."]
        attempt = WritingSimulationAttempt.objects.create(
            user=self.user, task=task, deadline_at=timezone.now(), status=WritingSimulationAttemptStatus.SUBMITTED,
            snapshot={"prompt": "Comparez les deux points de vue.", "documents": ["Document A", "Document B"]},
            body="Les textes parlent de la lecture.", position_body="Je préfère lire pendant le trajet.",
            evaluation_status=WritingSimulationEvaluationStatus.READY,
            evaluation={"provider": provider, "reports": {provider: previous}},
            proposal_edits={provider: {"parts": edits, "wordCount": 6}},
        )
        page = reverse("study:ee3_simulation_attempt", args=[attempt.pk])
        endpoint = reverse("study:ee3_simulation_evaluate", args=[attempt.pk])
        reads = []
        self.page.on("request", lambda request: reads.append(request.method) if urlsplit(request.url).path == endpoint else None)
        self.page.set_viewport_size({"width": 320, "height": 900})
        self.page.clock.install()
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 10000"))
        with (
            mock.patch("study.accounts.github_copilot.active_link_id", return_value=42),
            mock.patch.object(writing_simulation.evaluations, "wake"),
            mock.patch("study.simulation.copilot_runtime.linked_report_transport"),
            mock.patch.object(writing_evaluation, "score", side_effect=[
                evaluation.EvaluationError(504, "Le bilan n’est pas arrivé à temps."), current,
            ]) as score,
        ):
            self.page.goto(self.live_server_url + page)
            title = self.page.locator(".lv-title-row")
            model_picker = title.get_by_role("button", name="Choisir le modèle d’évaluation")
            refresh = title.get_by_role("button", name="Actualiser le bilan")
            expect(model_picker).to_be_visible()
            expect(refresh.locator('[data-icon="reset"]')).to_be_visible()
            expect(refresh).to_have_text("")
            self.assertIsNone(refresh.get_attribute("aria-label"))
            expect(refresh).to_have_accessible_description("Envoi à MAI via GitHub Copilot : réponse, consigne et documents.")
            picker_box, refresh_box = model_picker.bounding_box(), refresh.bounding_box()
            self.assertLess(picker_box["x"], refresh_box["x"])
            self.assertAlmostEqual(picker_box["y"], refresh_box["y"], delta=1)
            self.assert_no_horizontal_overflow()
            expect(self.page.locator("#lv-level")).to_have_text("10/20")
            self.assertEqual(reads, [])

            for report in (None, current):
                with self.page.expect_response(lambda response: urlsplit(response.url).path == endpoint) as queued:
                    refresh.click()
                self.assertEqual(queued.value.status, 202)
                self.assertEqual(queued.value.request.post_data_json, {"consent": True, "provider": provider, "refresh": True})
                expect(refresh).to_be_disabled()
                expect(self.page.locator("#lv-assessment-status")).to_have_text("Actualisation du bilan…")
                expect(self.page.locator("#lv-level")).to_have_text("10/20")
                expect(self.page.locator("#lv-proposal-lines p")).to_have_text(edits)
                job, _ = writing_simulation._claim_evaluation(copilot=True)
                job.run()
                with self.page.expect_response(lambda response: urlsplit(response.url).path == endpoint):
                    self.page.clock.run_for(1500)
                if report is None:
                    expect(self.page.locator("#lv-assessment-status")).to_contain_text("n’est pas arrivé à temps")
                    expect(refresh).to_be_enabled()

            expect(self.page.locator("#lv-level")).to_have_text("13/20")
            expect(self.page.locator("#lv-assessment-status")).to_have_text("Bilan actualisé.")
            expect(refresh).to_be_hidden()
            proposal = self.page.locator("#lv-proposal")
            expect(proposal.get_by_role("heading", name="Version personnalisée (modifiée)")).to_be_visible()
            expect(proposal.locator("#lv-proposal-lines p")).to_have_text(edits)
            proposal.get_by_role("button", name="Modifier la proposition").click()
            expect(proposal.get_by_role("textbox", name="Synthèse neutre")).to_have_value(edits[0])
            opinion = proposal.get_by_role("textbox", name="Point de vue argumenté")
            expect(opinion).to_have_value(edits[1])
            updated_opinion = "Je préfère lire pendant mes déplacements."
            opinion.fill(updated_opinion)
            with self.page.expect_response(lambda response: urlsplit(response.url).path == endpoint) as saved:
                proposal.get_by_role("button", name="Enregistrer la proposition").click()
            self.assertEqual(saved.value.status, 200)
            expect(opinion).to_be_hidden()
            expect(proposal.locator("[data-writing-proposal-status]")).to_be_empty()
            self.page.reload()
            expect(proposal.locator("#lv-proposal-lines p")).to_have_text([edits[0], updated_opinion])
        self.assertEqual(score.call_count, 2)
        self.assertEqual(reads, ["POST", "GET", "POST", "GET", "PATCH"])

    @override_settings(GROQ_API_KEY="fixture-groq", COPILOT_GITHUB_CLIENT_ID="")
    def test_written_bilan_recovers_a_lost_queue_response_without_resending(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        attempt = WritingSimulationAttempt.objects.create(
            user=self.user, task=task, deadline_at=timezone.now(), status=WritingSimulationAttemptStatus.SUBMITTED,
            snapshot={"prompt": "Racontez votre visite."}, body="J’ai visité le musée samedi.",
        )
        report = {
            "score": 12, "taskCompliance": [], "criteria": [], "strengths": [],
            "corrections": [], "relevance": [], "upgrades": [], "priorities": [],
        }
        endpoint = reverse("study:ee2_simulation_evaluate", args=[attempt.pk])
        requests = []
        self.page.on("request", lambda request: requests.append(request.method) if urlsplit(request.url).path == endpoint else None)

        self.page.clock.install()
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 10000"))
        with (
            mock.patch.object(writing_simulation.evaluations, "wake") as wake,
            mock.patch.object(writing_evaluation, "score", return_value=report) as score,
        ):
            page = reverse("study:ee2_simulation_attempt", args=[attempt.pk])
            self.page.goto(self.live_server_url + page)
            self.page.evaluate("""endpoint => {
              const original = window.fetch;
              window.fetch = async (url, options) => {
                const response = await original(url, options);
                if (new URL(url, location.href).pathname !== endpoint || options.method !== "POST") return response;
                document.documentElement.dataset.queued = response.status;
                return new Promise((resolve, reject) => {
                  options.signal.addEventListener("abort", () => reject(options.signal.reason), {once: true});
                });
              };
            }""", endpoint)
            self.page.get_by_role("button", name="Évaluer ma réponse").tap()
            expect(self.page.locator("html")).to_have_attribute("data-queued", "202")
            self.context.set_offline(True)
            self.page.clock.run_for(15000)
            expect(self.page.locator("#lv-assessment-status")).to_contain_text("Vérification du bilan à la reconnexion")
            job, _ = writing_simulation._claim_evaluation(copilot=False)
            job.run()
            self.context.set_offline(False)
            expect(self.page.locator("#lv-level")).to_have_text("12/20")
            expect(self.page.locator("#lv-assess")).to_be_hidden()
        wake.assert_called_once_with("groq")
        score.assert_called_once()
        self.assertEqual(requests, ["POST", "GET", "GET"])

    @override_settings(GROQ_API_KEY="fixture-groq", COPILOT_GITHUB_CLIENT_ID="")
    def test_written_bilan_status_rides_out_a_server_restart(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        started = timezone.now()
        attempt = WritingSimulationAttempt.objects.create(
            user=self.user, task=task, deadline_at=started, status=WritingSimulationAttemptStatus.SUBMITTED,
            snapshot={"prompt": "Racontez votre visite."}, body="J’ai visité le musée samedi.",
            evaluation={"provider": "groq", "reports": {}},
            evaluation_status=WritingSimulationEvaluationStatus.PROCESSING, evaluation_started_at=started,
        )
        page = reverse("study:ee2_simulation_attempt", args=[attempt.pk])
        endpoint = reverse("study:ee2_simulation_evaluate", args=[attempt.pk])
        pattern = re.compile(re.escape(endpoint) + r"(?:\?[^#]*)?$")
        requests = []

        def bilan_response(response):
            return urlsplit(response.url).path == endpoint

        self.page.on("request", lambda request: requests.append(request.method) if urlsplit(request.url).path == endpoint else None)
        self.page.clock.install()
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 10000"))
        with self.page.expect_response(bilan_response) as polling:
            self.page.goto(self.live_server_url + page)
        self.assertEqual(polling.value.json()["status"], "processing")
        status = self.page.locator("#lv-assessment-status")
        self.page.route(pattern, lambda route: route.fulfill(status=502, content_type="text/html", body="Bad Gateway"))
        for delay in (1500, 1500, 3000, 6000):
            with self.page.expect_response(bilan_response) as restarting:
                self.page.clock.run_for(delay)
            self.assertEqual(restarting.value.status, 502)
            expect(status).to_have_text("Vérification de l’état du bilan…")
        # The stopping worker handed its claim back before the server came up again.
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(evaluation_lease_until=started)
        self.page.unroute(pattern)
        with self.page.expect_response(bilan_response) as recovered:
            self.page.clock.run_for(8000)
        self.assertEqual(recovered.value.status, 200)
        expect(status).to_have_text("Le bilan précédent n’a pas abouti. Vous pouvez relancer l’évaluation.")
        expect(self.page.get_by_role("button", name="Réessayer")).to_be_enabled()
        self.assertEqual(requests, ["GET"] * 6)

    def test_linked_ee1_submit_starts_polling_mai_without_a_second_action(self):
        self._assert_linked_writing_submit_starts_mai(1, 60)

    def test_linked_ee2_submit_starts_polling_mai_without_a_second_action(self):
        self._assert_linked_writing_submit_starts_mai(2, 120)

    def _assert_linked_writing_submit_starts_mai(self, number, words):
        task = factories.make_task(factories.make_part("ee"), f"tache-{number}")
        attempt = WritingSimulationAttempt.objects.create(
            user=self.user, task=task, deadline_at=timezone.now(), status=WritingSimulationAttemptStatus.ACTIVE,
            snapshot={"prompt": "Invitez un ami."},
        )
        page = reverse(f"study:ee{number}_simulation_attempt", args=[attempt.pk])
        endpoint = reverse(f"study:ee{number}_simulation_evaluate", args=[attempt.pk])
        body = " ".join(["bonjour"] * words)
        self.page.clock.install()
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 10000"))

        def bilan_response(response):
            return urlsplit(response.url).path == endpoint

        with (
            mock.patch("study.accounts.github_copilot.active_link_id", return_value=42),
            mock.patch.object(writing_simulation.evaluations, "wake"),
        ):
            self.page.goto(self.live_server_url + page)
            self.page.locator("#writing-body").fill(body)
            submit = self.page.get_by_role("button", name="Remettre la réponse")
            expect(self.page.locator("#writing-submit-note")).to_have_count(0)
            expect(submit).not_to_have_attribute("aria-describedby", "writing-submit-note")
            with self.page.expect_response(bilan_response) as polling:
                submit.click()
            self.assertEqual(polling.value.request.method, "GET")
            self.assertEqual(parse_qs(urlsplit(polling.value.url).query), {"provider": ["copilot-mai"]})
            self.assertEqual(polling.value.json()["status"], "processing")
            self.assertTrue(polling.value.json()["queued"])
            expect(self.page.locator("#lv-assessment-status")).to_have_text("Bilan en attente…")
            job, _ = writing_simulation._claim_evaluation(copilot=True)
            self.assertEqual((job.attempt_id, job.provider, job.copilot_link_id), (attempt.pk, "copilot-mai", 42))
            expect(self.page.locator("#lv-transcript .lv-written-response")).to_have_text(body)
            expect(self.page.locator("#lv-assess")).to_have_attribute("aria-busy", "true")
            for delay in (1500, 3000, 4000):
                with self.page.expect_response(bilan_response, timeout=5000) as next_status:
                    self.page.clock.run_for(delay)
                self.assertEqual(next_status.value.json()["status"], "processing")
                expect(self.page.locator("#lv-assessment-status")).to_have_text("Bilan en préparation…")
        self.assertIsNone(writing_simulation._claim_evaluation(copilot=True)[0])

    @override_settings(
        GROQ_API_KEY="", GEMINI_API_KEY="", CLOUDFLARE_WORKERS_API_KEY="", COPILOT_GITHUB_CLIENT_ID="",
    )
    def test_copilot_bilan_shows_reconnect_guidance_on_poll_and_reload(self):
        task = factories.make_task(factories.make_part("ee"), "tache-1")
        body = "Bonjour Camille, veux-tu venir dîner samedi ?"
        attempt = WritingSimulationAttempt.objects.create(
            user=self.user, task=task, deadline_at=timezone.now(),
            status=WritingSimulationAttemptStatus.SUBMITTED,
            snapshot={"prompt": "Invitez un ami."}, body=body,
            evaluation={"provider": "copilot-mai", "reports": {}},
            evaluation_status=WritingSimulationEvaluationStatus.PROCESSING,
            evaluation_started_at=timezone.now(),
        )
        page = reverse("study:ee1_simulation_attempt", args=[attempt.pk])
        endpoint = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        self.page.clock.install()
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 10000"))
        with self.page.expect_response(lambda response: urlsplit(response.url).path == endpoint) as polling:
            self.page.goto(self.live_server_url + page)
        self.assertEqual(polling.value.json()["status"], "processing")
        status = self.page.locator("#lv-assessment-status")
        expect(status).to_have_text("Bilan en préparation…")

        self.page.evaluate(
            """endpoint => {
              const originalFetch = window.fetch;
              window.fetch = (url, options) => {
                if (new URL(url, location.href).pathname !== endpoint) return originalFetch(url, options);
                window.fetch = originalFetch;
                return new Promise((resolve, reject) => {
                  options.signal?.addEventListener("abort", reject, {once: true});
                });
              };
            }""",
            endpoint,
        )
        self.page.clock.run_for(1500)
        message = "Reconnectez votre compte GitHub pour utiliser Copilot."
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            evaluation_status=WritingSimulationEvaluationStatus.UNAVAILABLE, evaluation_error=message,
        )
        self.page.clock.run_for(8000)
        expect(status).to_have_text("Vérification de l’état du bilan…")
        with self.page.expect_response(lambda response: urlsplit(response.url).path == endpoint) as retry:
            self.page.clock.run_for(1500)
        self.assertEqual(retry.value.request.method, "GET")
        expect(status).to_have_text(message)
        self.page.reload()
        expect(status).to_have_text(message)
        expect(self.page.locator("#lv-assess")).to_have_count(0)
        expect(self.page.locator("#lv-transcript .lv-written-response")).to_have_text(body)

    def test_writing_copy_buttons_keep_the_model_available_beside_personal_text(self):
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: { writeText: text => {
                window.__copiedResponse = text;
                return Promise.resolve();
              }}
            });
            """
        )
        part = factories.make_part("ee")
        for tache in (1, 2):
            task = factories.make_task(part, f"tache-{tache}")
            model = "Bonjour,\n\nVoici ma première version.\nMerci !"
            sujet = factories.make_writing_sujet(task, versions=(model,))
            detail_url = self.live_server_url + reverse(
                "study:writing_sujet_detail", args=["ee", task.slug, sujet.pk]
            )
            for personal in (False, True):
                expected = {"model-1": model}
                if personal:
                    body = "Ma version privée.\n\nLes caractères < > & sont conservés."
                    PersonalWritingResponse.objects.create(
                        user=self.user, sujet=sujet, body=body
                    )
                    expected["personal"] = body
                self.page.goto(detail_url)
                expect(self.page.locator(".t1-response__body")).to_have_count(len(expected))
                for key, text in expected.items():
                    button = self.page.locator(
                        '[data-prompt-copy-source="ee-writing-response-content"]'
                        f'[data-prompt-copy-key="{key}"]'
                    )
                    button.click()
                    self.page.wait_for_function(
                        "expected => window.__copiedResponse === expected",
                        arg=text,
                    )
                    self.assertEqual(self.page.url, detail_url)
                self.assert_no_horizontal_overflow()

    def test_ee2_editor_counts_up_to_180_words_and_keeps_the_model_visible(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        original = "Le récit d'origine."
        sujet = factories.make_writing_sujet(task, versions=(original,))
        path = reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
        self.page.goto(self.live_server_url + path)
        self.page.get_by_role("link", name="Personnaliser la réponse").click()
        editor = self.page.get_by_label("Votre réponse", exact=True)
        expect(editor).to_have_value(original)
        expect(self.page.locator(".section-card--model .t1-response__body")).to_have_text(original)
        status = self.page.locator("[data-writing-word-status]")
        for count, guidance in ((181, "1 mot à retirer"), (153, "dans la limite")):
            with self.subTest(count=count):
                body = " ".join(["Bonjour"] * count)
                editor.fill(body)
                expect(status).to_have_text(f"{count} mots · {guidance} · objectif 120–180")
        self.page.get_by_role("button", name="Enregistrer les modifications", exact=True).click()
        responses = self.page.locator(".t1-response__body")
        expect(responses).to_have_text([body, original])
        self.page.get_by_role("link", name="Modifier ma réponse").click()
        expect(editor).to_have_value(body)
        expect(self.page.locator(".section-card--model .t1-response__body")).to_have_text(original)

    def test_ee1_pistes_preserve_personal_response_highlights_and_copy_controls(self):
        task = self._import_ee_writing_content()[1]
        sujet = WritingSujet.objects.get(task=task, slug="janvier-combinaison-2")
        body = "Bonjour, voici ma réponse personnelle.\n\nSes précisions restent inchangées."
        PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body=body)
        path = reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
        self.context.add_init_script("""
            Object.defineProperty(navigator, "clipboard", {
                configurable: true,
                value: {writeText: text => {
                    window.__copiedResponse = text;
                    return Promise.resolve();
                }}
            });
        """)
        with mock.patch("study.views.library.catalogue.ee_tache_one_subject_hints", return_value={sujet.slug: ()}):
            self.page.goto(self.live_server_url + path)
            root = self.page.locator(".section-card--personal .t1-response__body")
            saved = root.evaluate("""root => {
                const quote = root.querySelector("p").textContent;
                const text = root.textContent;
                const start = text.indexOf(quote);
                return {text, quote, start, end: start + quote.length,
                    prefix: text.slice(0, start), suffix: text.slice(start + quote.length)};
            }""")
        Annotation.objects.create(
            user=self.user, task=task, kind=AnnotationKind.HIGHLIGHT,
            source_path=path, source_key=f"writing-sujet:{sujet.pk}:personal",
            quote=saved["quote"], start_offset=saved["start"], end_offset=saved["end"],
            prefix=saved["prefix"], suffix=saved["suffix"],
        )
        self.page.reload()
        hints = self.page.locator(".subject-hints--writing")
        expect(hints.get_by_role("heading", name="Pistes", exact=True)).to_be_visible()
        expect(self.page.get_by_role("link", name="Voir les pistes", exact=True)).to_have_count(0)
        self.assertTrue(hints.evaluate("element => element.closest('[data-annotation-root]') === null"))
        expect(root.locator("mark.user-highlight")).to_have_text(saved["quote"])
        self.assertEqual(root.text_content(), saved["text"])
        main = self.page.locator(".section-card--personal")
        expect(main.locator("[data-writing-response-edit]")).to_have_count(1)
        expect(main.locator("[data-writing-response-delete]")).to_have_count(1)
        main.get_by_role("button", name="Copier ma réponse", exact=True).click()
        self.page.wait_for_function("window.__copiedResponse !== undefined")
        self.assertEqual(self.page.evaluate("window.__copiedResponse"), body)
        expect(self.page.locator(".section-card--model")).to_be_visible()
        self.assert_no_horizontal_overflow()

    def test_ee1_pistes_share_equivalent_subjects_without_javascript(self):
        task = self._import_ee_writing_content()[1]
        context = self.browser.new_context(
            java_script_enabled=False, storage_state=self.context.storage_state(),
            viewport={"width": 1280, "height": 850},
        )
        try:
            page = context.new_page()
            for group in (
                ("janvier-combinaison-2", "mars-combinaison-12"),
                ("aout-combinaison-14", "aout-combinaison-16", "novembre-combinaison-11"),
                ("janvier-combinaison-1", "mars-combinaison-11", "novembre-combinaison-3"),
                ("janvier-combinaison-3", "mars-combinaison-13", "juillet-combinaison-42", "septembre-combinaison-2"),
            ):
                original = None
                for slug in group:
                    sujet = WritingSujet.objects.get(task=task, slug=slug)
                    path = reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
                    page.goto(self.live_server_url + path + "?deduplicate=0")
                    hints = page.locator(".subject-hints--writing")
                    expect(hints).to_be_visible()
                    if original is None:
                        original = hints.inner_text()
                    else:
                        self.assertEqual(hints.inner_text(), original)
                    french = hints.locator(".subject-hints__french[lang=fr]")
                    english = hints.locator(".subject-hints__english[lang=en]")
                    self.assertTrue(5 <= french.count() <= 8)
                    self.assertEqual(french.count(), english.count())
                    for width in (320, 390, 1280):
                        page.set_viewport_size({"width": width, "height": 850})
                        if width <= 760:
                            expect(page.locator("[data-nav-links]")).to_be_hidden()
                        expect(page.get_by_role("link", name="Voir les pistes", exact=True)).to_have_count(0)
                        hints.get_by_role("heading", name="Pistes", exact=True).scroll_into_view_if_needed()
                        expect(hints.get_by_role("heading", name="Pistes", exact=True)).to_be_in_viewport()
                        self.assert_progress_before_pistes(page)
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"),
                            page.evaluate("window.innerWidth") + 1,
                        )
        finally:
            context.close()

    def test_only_the_personal_answer_can_be_deleted_and_the_model_keeps_its_marks(self):
        part = factories.make_part("ee")
        task = factories.make_task(part, "tache-1")
        sujet = factories.make_writing_sujet(task, versions=("Réponse partagée.",))
        body = "Ma réponse principale.\n\nElle reste inchangée."
        personal = PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body=body)
        path = reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
        self.page.goto(self.live_server_url + path + "?deduplicate=0")
        for suffix, quote in (("personal", "Ma réponse principale."), ("model-1", "Réponse partagée.")):
            root = self.page.locator(
                f'[data-annotation-source-key="writing-sujet:{sujet.pk}:{suffix}"]'
            )
            offsets = root.evaluate("""(element, quote) => {
                const text = element.textContent;
                const start = text.indexOf(quote);
                return {start, end: start + quote.length,
                    prefix: text.slice(0, start), suffix: text.slice(start + quote.length)};
            }""", quote)
            Annotation.objects.create(
                user=self.user, task=task, kind=AnnotationKind.HIGHLIGHT,
                source_path=path, source_key=f"writing-sujet:{sujet.pk}:{suffix}",
                quote=quote, start_offset=offsets["start"], end_offset=offsets["end"],
                prefix=offsets["prefix"], suffix=offsets["suffix"],
            )
        self.page.reload()
        main = self.page.locator(".section-card--personal")
        model = self.page.locator(".section-card--model")
        expect(model.locator("[data-writing-response-edit], [data-writing-response-delete]")).to_have_count(0)
        expect(model.locator("mark.user-highlight")).to_have_text("Réponse partagée.")
        expect(main.locator('[data-writing-response-edit] [data-icon="pencil"]')).to_be_visible()
        expect(main.locator('[data-writing-response-delete] [data-icon="trash"]')).to_be_visible()
        expect(main.get_by_role("link", name="Modifier ma réponse")).to_be_visible()
        expect(main.locator("mark.user-highlight")).to_have_text("Ma réponse principale.")
        for width in (390, 1183):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
            for controls in self.page.locator(".writing-response-controls").all():
                buttons = controls.locator(".icon-button")
                boxes = buttons.evaluate_all(
                    "buttons => buttons.map(button => {const r = button.getBoundingClientRect();"
                    " return {x: r.x, y: r.y, width: r.width, height: r.height};})"
                )
                for box in boxes:
                    self.assertEqual(box["width"], 32)
                    self.assertEqual(box["height"], 32)
                    self.assertAlmostEqual(box["y"], boxes[0]["y"], delta=1)
                self.assertEqual([box["x"] for box in boxes], sorted(box["x"] for box in boxes))
        delete = main.get_by_role("button", name="Supprimer ma réponse")
        delete.click()
        dialog = self.page.locator("[data-confirm-dialog]")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        expect(main).to_be_visible()
        delete.click()
        with self.page.expect_navigation():
            dialog.locator("[data-confirm-accept]").click()
        self.assertIn("deduplicate=0", self.page.url)
        expect(main).to_have_count(0)
        expect(model.locator("mark.user-highlight")).to_have_text("Réponse partagée.")
        expect(model.get_by_role("link", name="Personnaliser la réponse")).to_be_visible()
        self.assertFalse(PersonalWritingResponse.objects.filter(pk=personal.pk).exists())

    def test_ee1_personalizing_the_opening_leaves_model_highlights_in_place(self):
        self._assert_ee1_opening_edit_preserves_highlights()

    def test_ee1_existing_copy_keeps_its_own_highlights_when_edited_again(self):
        self._assert_ee1_opening_edit_preserves_highlights(existing_copy=True)

    def _assert_ee1_opening_edit_preserves_highlights(self, *, existing_copy=False):
        from .test_writing_model_edits import EDITED, ORIGINAL, QUOTES

        task = factories.make_task(factories.make_part("ee"), "tache-1")
        sujet = factories.make_writing_sujet(task, versions=(ORIGINAL,))
        path = reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
        key = f"writing-sujet:{sujet.pk}:model-1"
        if existing_copy:
            PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body=EDITED)
            key = f"writing-sujet:{sujet.pk}:personal"
        self.page.goto(self.live_server_url + path + "?deduplicate=0")
        root = self.page.locator(f'[data-annotation-source-key="{key}"]')
        saved = []
        for quote in QUOTES:
            offsets = root.evaluate("""(root, quote) => {
                const text = root.textContent, start = text.indexOf(quote);
                return {start_offset: start, end_offset: start + quote.length,
                    prefix: text.slice(Math.max(0, start - 160), start),
                    suffix: text.slice(start + quote.length, start + quote.length + 160)};
            }""", quote)
            self.assertGreaterEqual(offsets["start_offset"], 0)
            saved.append(Annotation.objects.create(
                user=self.user, task=task, kind=AnnotationKind.HIGHLIGHT,
                source_path=path, source_key=key, quote=quote, **offsets,
            ))
        self.page.reload()
        expect(self.page.locator(".t1-response__body[data-annotation-root]")).to_have_count(2 if existing_copy else 1)
        expect(root.locator("mark.user-highlight")).to_have_count(len(saved))
        root.locator("xpath=ancestor::section[1]").locator("[data-writing-response-edit]").click()
        changed = (
            EDITED.replace("Bonjour Cédric,", "Bonjour Cédric et toute la famille,")
            if existing_copy else EDITED
        )
        self.page.locator('textarea[name="body"]').fill(changed)
        self.page.locator('button[type="submit"][value="save"]').click()
        self.assertIn("deduplicate=0", self.page.url)
        expect(self.page.locator(".section-card--personal")).to_contain_text("Je suis ravi que tu viennes à mon mariage")
        expect(self.page.locator(".section-card--model")).to_contain_text("Salut Cédric,")
        for _ in range(2):
            for annotation in saved:
                expect(root.locator(f'mark[data-highlight-id="{annotation.pk}"]')).to_have_text(annotation.quote)
            self.page.reload()
        self.assertEqual(PersonalWritingResponse.objects.get(user=self.user, sujet=sujet).body, changed)

    def test_ee2_article_title_is_in_the_answer_and_copy_without_losing_highlights(self):
        tasks = self._import_ee_writing_content()
        sujet = tasks[2].writing_sujets.get(slug="janvier-combinaison-2")
        body = sujet.model_versions[0]["body"]
        title, _, old_body = body.replace("\r\n", "\n").partition("\n\n")
        quote = "apprendre le français"
        start = old_body.index(quote)
        path = reverse("study:writing_sujet_detail", args=["ee", "tache-2", sujet.pk])
        Annotation.objects.create(
            user=self.user, task=tasks[2], kind=AnnotationKind.HIGHLIGHT,
            source_path=path, source_key=f"writing-sujet:{sujet.pk}:model-1",
            quote=quote, start_offset=start, end_offset=start + len(quote),
            prefix=old_body[max(0, start - 160):start],
            suffix=old_body[start + len(quote):start + len(quote) + 160],
        )
        self.context.add_init_script("""
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {writeText: text => {window.__answerCopy = text; return Promise.resolve();}}
            });
        """)
        self.page.goto(self.live_server_url + path)
        root = self.page.locator(
            f'[data-annotation-root][data-annotation-source-key="writing-sujet:{sujet.pk}:model-1"]'
        )
        expect(root.locator("p").first).to_have_text(title)
        expect(root.locator("mark.user-highlight")).to_have_text(quote)
        toggle = self.page.locator('#t1-model-label [data-eo3-section-toggle="all"]')
        french = root.locator('[data-eo3-french="body"]')
        english = root.locator('[data-eo3-english="body"]')
        toggle.click()
        expect(english.locator("p").first).to_have_text("My journey learning French")
        expect(french).to_be_hidden()
        self.assertIn(quote, root.get_attribute("data-read-aloud-value"))
        self.page.locator(
            '[data-prompt-copy-source="ee-writing-response-content"][data-prompt-copy-key="model-1"]'
        ).click()
        self.page.wait_for_function("window.__answerCopy !== undefined")
        self.assertEqual(self.page.evaluate("window.__answerCopy"), body)
        self.select_prompt(start=0, end=10, target=english.locator("p").first)
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_text("My journey")
        toggle.press("Enter")
        expect(french.locator("mark.user-highlight")).to_be_visible()
        expect(english).to_be_hidden()
        self.page.reload()
        expect(french.locator("mark.user-highlight")).to_have_text(quote)
        toggle.click()
        expect(english.locator("mark.user-highlight")).to_have_text("My journey")
        self.assert_no_horizontal_overflow()

    def test_task_three_copies_the_complete_answer_without_source_documents(self):
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: { writeText: text => {
                window.__copiedResponse = text;
                return Promise.resolve();
              }}
            });
            """
        )
        months, task = self._import_ee_tache_three_content()
        canonical = Prompt.objects.select_related("response").get(
            content_key=months[0].combinaisons[0].content_key,
        )
        response = canonical.response
        path = prompt_detail_url(canonical)
        self.page.goto(self.live_server_url + path)
        root = self.page.locator(
            "[data-annotation-root]"
            f'[data-annotation-source-key^="response:{canonical.content_key}:variant-"]'
        )
        edit = self.page.locator("[data-response-edit]")
        expect(edit).to_be_visible()
        self.assertIn(
            reverse(
                "study:edit_response",
                args=[
                    task.part.slug,
                    task.slug,
                    canonical.pk,
                ],
            ),
            edit.get_attribute("href"),
        )
        historical = root.evaluate(
            """
            root => {
              const walker = document.createTreeWalker(
                root,
                NodeFilter.SHOW_TEXT,
                {
                  acceptNode(node) {
                    return node.parentElement?.closest("[data-annotation-exclude]")
                      ? NodeFilter.FILTER_REJECT
                      : NodeFilter.FILTER_ACCEPT;
                  },
                }
              );
              let text = "";
              let node;
              while ((node = walker.nextNode())) text += node.data;
              const selectors = [
                ".ee-source-docs p",
                ".section-card--ee-synthese .spine-text",
                ".section-card--ee-point-de-vue .spine-text",
              ];
              const anchors = selectors.map(selector => {
                const value = root.querySelector(selector).textContent.trim();
                const quote = value.match(/^\\S+(?:\\s+\\S+){0,4}/)[0];
                const start = text.indexOf(quote);
                return {
                  quote,
                  start,
                  end: start + quote.length,
                  prefix: text.slice(Math.max(0, start - 160), start),
                  suffix: text.slice(start + quote.length, start + quote.length + 160),
                };
              });
              return {text, anchors};
            }
            """
        )
        section_separator = "\n        \n      \n\n      \n        \n          "
        part_one_label = historical["text"].index("Partie 1 — Synthèse")
        part_two_label = historical["text"].index("Partie 2 — Point de vue personnel")
        part_one_end = (
            historical["text"].index(response.position, part_one_label)
            + len(response.position)
        )
        self.assertTrue(
            historical["text"][:part_one_label].endswith(section_separator)
        )
        self.assertEqual(
            historical["text"][part_one_end:part_two_label],
            section_separator,
        )
        for anchor in historical["anchors"]:
            Annotation.objects.create(
                user=self.user,
                task=task,
                kind=AnnotationKind.HIGHLIGHT,
                source_path=path,
                source_key=f"response:{response.content_key}",
                quote=anchor["quote"],
                start_offset=anchor["start"],
                end_offset=anchor["end"],
                prefix=anchor["prefix"],
                suffix=anchor["suffix"],
            )
        for width in (320, 390, 1280):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.page.goto(self.live_server_url + path)
                detail_head = self.page.locator(".detail-head--compact")
                expect(detail_head).to_be_visible()
                self.assertLessEqual(
                    detail_head.bounding_box()["height"],
                    120 if width <= 390 else 90,
                )
                expect(self.page.locator(".ee-subject-consigne p")).to_have_text(
                    canonical.text, use_inner_text=True,
                )
                ordered_components = self.page.locator(
                    ".tache-two-consigne, "
                    ".section-card--ee-documents, "
                    ".section-card--ee-response"
                )
                expect(ordered_components).to_have_count(3)
                self.assertEqual(
                    ordered_components.evaluate_all(
                        "nodes => nodes.map(node => node.className)"
                    ),
                    [
                        "tache-two-consigne ee-subject-consigne",
                        "card section-card section-card--ee-documents",
                        "card section-card section-card--ee-response",
                    ],
                )
                response_card = self.page.locator(".section-card--ee-response")
                expect(response_card.locator(".ee-response-card__head .spine-label")).to_contain_text("Réponse modèle")
                expect(response_card.locator(".ee-response-part")).to_have_count(2)
                expect(response_card.locator("[data-outline-label]")).to_have_count(0)
                opinion = response_card.locator(".section-card--ee-point-de-vue p")
                expect(opinion).to_have_count(1)
                expect(opinion).to_have_text(response.position_claire, use_inner_text=True)
                expect(root.locator("mark.user-highlight")).to_have_count(3)
                self.assertEqual(
                    root.locator("mark.user-highlight").all_text_contents(),
                    [anchor["quote"] for anchor in historical["anchors"]],
                )
                expect(
                    self.page.locator(
                        ".card.section-card.section-card--ee-synthese, "
                        ".card.section-card.section-card--ee-point-de-vue"
                    )
                ).to_have_count(0)
                self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 1280, "height": 844})
        self.page.goto(self.live_server_url + path)
        self.page.locator(
            '[data-prompt-copy-source="ee-tache-three-response-content"]'
        ).click()
        self.page.wait_for_function(
            "expected => window.__copiedResponse === expected",
            arg="\n\n".join(
                (response.reformulation, response.position, response.position_claire)
            ),
        )
        self.assert_no_horizontal_overflow()

    def test_ee3_language_pills_switch_one_part_or_the_whole_model(self):
        self._import_ee_tache_three_content()
        prompt = Prompt.objects.get(content_key="ee-tache3:decembre:combinaison-10")
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        card = self.page.locator("#ee3-response-player-text")
        documents = self.page.locator(".ee-source-docs").inner_text()
        reading = card.locator("[data-read-aloud-text]").get_attribute("data-read-aloud-value")
        whole = card.get_by_role("button", name=re.compile("Réponse modèle"))
        summary = card.get_by_role("button", name=re.compile("Partie 1"))
        opinion = card.get_by_role("button", name=re.compile("Partie 2"))
        expect(summary.locator("span")).to_have_text(["FR", "AN"])
        card.get_by_text("Partie 1 — Synthèse", exact=True).click()
        expect(summary).to_have_attribute("aria-pressed", "false")
        expect(card.locator("[data-eo3-french]:visible")).to_have_count(3)
        summary.click()
        expect(card.locator("[data-eo3-english]:visible")).to_have_count(1)
        expect(card.locator(".section-card--ee-synthese p")).to_contain_text(
            "Both documents discuss wearing school uniforms in Quebec.", use_inner_text=True,
        )
        expect(whole).to_have_attribute("aria-pressed", "mixed")
        opinion.press("Enter")
        expect(card.locator("[data-eo3-english]:visible")).to_have_count(2)
        expect(card.locator("h2")).to_have_text(prompt.response.reformulation, use_inner_text=True)
        whole.click()
        expect(card.locator("[data-eo3-english]:visible")).to_have_count(3)
        expect(card.locator("h2")).to_have_text("School uniforms in Quebec: comfort and self-expression", use_inner_text=True)
        expect(card.locator(".section-card--ee-point-de-vue p")).to_contain_text(
            "I am against compulsory uniforms", use_inner_text=True,
        )
        self.assertEqual(self.page.locator(".ee-source-docs").inner_text(), documents)
        expect(card.locator("[data-read-aloud-text]")).to_have_attribute("data-read-aloud-value", reading)
        self.assert_no_horizontal_overflow()
        english = card.locator('[data-eo3-english="opinion"]')
        self.select_prompt(start=0, end=11, target=english)
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_text("For my part")
        self.assertTrue(Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT).source_key.startswith("english:ee3:"))
        whole.press("Space")
        expect(card.locator("[data-eo3-french]:visible")).to_have_count(3)
        expect(card.locator("mark.user-highlight")).to_be_hidden()
        self.page.locator("[data-response-edit]").click()
        draft = self.page.locator("[name='position_claire']")
        draft.fill("Mon brouillon.")
        self.page.get_by_role("button", name="Voir la réponse modèle").click()
        preview = self.page.locator("#ee3-model")
        preview.locator("#ee3-model-title button").click()
        expect(preview.locator("[data-eo3-english]:visible")).to_have_count(3)
        preview.locator("[data-dialog-close]").click()
        expect(draft).to_have_value("Mon brouillon.")

    def test_ee3_republished_model_only_translates_unmatched_text_on_device_on_demand(self):
        self._import_ee_tache_three_content()
        prompt = Prompt.objects.get(content_key="ee-tache3:janvier:combinaison-1")
        prompt.response.position_claire = "Ma position.\r\n\r\nMon exemple."
        prompt.response.save(update_fields=["position_claire"])
        self.page.add_init_script("""
            window.translations = [];
            Object.defineProperty(window, "Translator", {value: {create: async () => ({
              translate: async text => {
                window.translations.push(text);
                return {"Ma position.": "My position.", "Mon exemple.": "My example."}[text];
              }
            })}});
        """)
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        card = self.page.locator("#ee3-response-player-text")
        whole = card.locator('[data-eo3-section-toggle="all"]')
        card.locator('[data-eo3-section-toggle="synthesis"]').click()
        self.assertEqual(self.page.evaluate("window.translations"), [])
        whole.click()
        expect(card.locator("[data-eo3-english]:visible")).to_have_count(3)
        self.assertEqual(card.locator(".section-card--ee-point-de-vue p").inner_text(), "My position.\n\nMy example.")
        whole.click()
        whole.click()
        self.assertEqual(self.page.evaluate("window.translations"), ["Ma position.", "Mon exemple."])

    def test_ee3_note_can_extend_a_legacy_model_highlight(self):
        months, task = self._import_ee_tache_three_content()
        canonical = Prompt.objects.select_related("response").get(
            content_key=months[0].combinaisons[0].content_key,
        )
        response = canonical.response
        path = prompt_detail_url(canonical)
        self.page.goto(self.live_server_url + path)
        root = self.page.locator(
            "[data-annotation-root]"
            f'[data-annotation-source-key^="response:{canonical.content_key}:variant-"]'
        )
        anchor = root.evaluate(
            """
            (element, quote) => {
              const walker = document.createTreeWalker(
                element,
                NodeFilter.SHOW_TEXT,
                {
                  acceptNode(node) {
                    return node.parentElement?.closest("[data-annotation-exclude]")
                      ? NodeFilter.FILTER_REJECT
                      : NodeFilter.FILTER_ACCEPT;
                  },
                }
              );
              let text = "";
              let node;
              while ((node = walker.nextNode())) text += node.data;
              const start = text.indexOf(quote);
              const end = start + quote.length;
              return {
                text,
                quote,
                start,
                end,
                prefix: text.slice(Math.max(0, start - 160), start),
                suffix: text.slice(end, end + 160),
              };
            }
            """,
            response.position[:28],
        )
        legacy = Annotation.objects.create(
            user=self.user,
            task=task,
            kind=AnnotationKind.HIGHLIGHT,
            source_path=path,
            source_key=f"response:{response.content_key}",
            quote=anchor["quote"],
            start_offset=anchor["start"],
            end_offset=anchor["end"],
            prefix=anchor["prefix"],
            suffix=anchor["suffix"],
        )

        self.page.reload()
        expect(root.locator("mark.user-highlight")).to_have_text(anchor["quote"])
        progress_status = self.page.locator(
            f'[data-subject-progress-status="{response.pk}"]'
        )
        expect(progress_status).to_have_text("En cours")
        expanded_quote = response.position[:36]
        self.select_prompt(
            start=0,
            end=len(expanded_quote),
            target=root.locator(".section-card--ee-synthese .spine-text"),
        )
        self.page.locator("[data-note-selection]").click()
        panel = self.page.locator("[data-note-panel]")
        panel.locator("[data-note-body]").fill("À mémoriser.")
        panel.locator("[data-note-save-close]").click()

        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné."
        )
        expect(progress_status).to_have_text("En cours")
        legacy.refresh_from_db()
        self.assertEqual(
            legacy.source_key,
            root.get_attribute("data-annotation-source-key"),
        )
        self.assertEqual(
            legacy.quote,
            expanded_quote,
        )
        self.assertEqual(
            Annotation.objects.filter(
                user=self.user,
                kind=AnnotationKind.HIGHLIGHT,
            ).count(),
            1,
        )
        expect(root.locator("mark.user-highlight")).to_have_count(1)
        expect(root.locator("mark.user-highlight")).to_have_text(legacy.quote)

    def test_ee3_highlight_updates_subject_progress_without_reload(self):
        months, _ = self._import_ee_tache_three_content()
        prompt = Prompt.objects.get(content_key=months[0].combinaisons[0].content_key)
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator(
            ".section-card--ee-response .section-card--ee-point-de-vue .spine-text"
        )
        progress_status = self.page.locator(
            f'[data-subject-progress-status="{prompt.response_id}"]'
        )
        expect(progress_status).to_have_text("À commencer")
        self.select_prompt(start=0, end=24, target=root)
        self.page.locator("[data-highlight-selection]").click()

        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Passage surligné."
        )
        expect(progress_status).to_have_text("En cours")
        mark = root.locator("mark.user-highlight")
        self.select_prompt(target=mark)
        self.page.locator("[data-highlight-selection]").click()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Surlignage supprimé."
        )
        expect(progress_status).to_have_text("À commencer")

    def test_ee3_document_and_unchanged_response_highlights_survive_edit(self):
        months, task = self._import_ee_tache_three_content()
        canonical = Prompt.objects.select_related("response").get(
            content_key=months[0].combinaisons[0].content_key,
        )
        response = canonical.response
        path = prompt_detail_url(canonical)
        edit_url = reverse(
            "study:edit_response",
            args=[task.part.slug, task.slug, canonical.pk],
        )
        self.page.goto(self.live_server_url + path)
        document = self.page.locator(".ee-source-docs p").first
        synthesis = self.page.locator(
            ".section-card--ee-response .section-card--ee-synthese .spine-text"
        )
        saved_quotes = []
        for target in (document, synthesis):
            quote = target.evaluate(
                "element => element.textContent.trim().slice(0, 28).trim()"
            )
            saved_quotes.append(quote)
            self.select_prompt(start=0, end=len(quote), target=target)
            self.page.locator("[data-highlight-selection]").click()
            expect(target.locator("mark.user-highlight")).to_have_text(quote)
        old_keys = set(
            Annotation.objects.filter(
                user=self.user,
                kind=AnnotationKind.HIGHLIGHT,
            ).values_list("source_key", flat=True)
        )
        self.assertEqual(len(old_keys), 1)

        self.page.goto(self.live_server_url + edit_url)
        expect(
            self.page.get_by_text("Version personnelle", exact=True)
        ).to_have_count(0)
        expect(
            self.page.get_by_role(
                "button",
                name="Utiliser de nouveau la version d'origine",
                exact=True,
            )
        ).to_have_count(0)
        synthese_input = self.page.locator("[name='position']")
        synthese_status = synthese_input.locator(
            "xpath=ancestor::*[contains(@class, 'response-edit-field')][1]"
        ).locator("[data-writing-word-status]")
        synthese_input.fill(" ".join(f"Mot{index}" for index in range(61)))
        expect(synthese_status).to_contain_text(
            "61 mots · 1 mot à retirer · objectif 40–60"
        )
        synthese_input.fill(response.position)
        self.page.locator("[name='reformulation']").fill("Titre personnel")
        with self.page.expect_navigation():
            self.page.locator(".response-edit button[type='submit']").click()

        root = self.page.locator(
            "[data-annotation-root]"
            f'[data-annotation-source-key^="response:{canonical.content_key}:variant-"]'
        )
        expect(root.locator("mark.user-highlight")).to_have_count(2)
        self.assertEqual(
            root.locator("mark.user-highlight").all_text_contents(),
            saved_quotes,
        )
        current_key = root.get_attribute("data-annotation-source-key")
        self.assertNotIn(current_key, old_keys)
        self.assertEqual(
            set(
                Annotation.objects.filter(
                    user=self.user,
                    kind=AnnotationKind.HIGHLIGHT,
                ).values_list("source_key", flat=True)
            ),
            {current_key},
        )

        self.page.goto(self.live_server_url + edit_url)
        changed_synthesis = response.position.replace(
            saved_quotes[1],
            "Ces textes examinent ce thème",
            1,
        )
        self.page.locator("[name='position']").fill(changed_synthesis)
        with self.page.expect_navigation():
            self.page.locator(".response-edit button[type='submit']").click()

        expect(document.locator("mark.user-highlight")).to_have_text(saved_quotes[0])
        expect(synthesis.locator("mark.user-highlight")).to_have_count(0)
        self.assertEqual(
            Annotation.objects.filter(
                user=self.user,
                kind=AnnotationKind.HIGHLIGHT,
            ).count(),
            2,
        )

    def test_ee3_preserves_typed_paragraphs_and_confirms_the_save_once(self):
        self._import_ee_tache_three_content()
        prompt = Prompt.objects.get(content_key="ee-tache3:aout:combinaison-1")
        prompt.response.position_claire = "Première idée.\n\nDeuxième idée."
        prompt.response.save(update_fields=["position_claire"])
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        self.page.locator("[data-response-edit]").click()
        synthesis = "Le premier document présente un avantage.\nLe second le nuance."
        opinion = "Pour ma part, je suis d’accord.\n\nVoici pourquoi.\nUn exemple."
        self.page.locator("[name='position']").fill(synthesis)
        self.page.locator("[name='position_claire']").fill(opinion)
        self.page.get_by_role("button", name="Enregistrer ma réponse").click()

        toast = self.page.locator(".response-toast")
        expect(toast).to_be_visible()
        expect(toast).to_have_text("Réponse enregistrée.")
        expect(toast).to_have_css("position", "fixed")
        self.assertEqual(self.page.locator(".section-card--ee-synthese p").inner_text(), synthesis)
        self.assertEqual(self.page.locator(".section-card--ee-point-de-vue p").inner_text(), opinion)
        expect(toast).to_be_hidden(timeout=4000)
        self.page.reload()
        expect(toast).to_have_count(0)
        self.page.get_by_role("button", name="Voir la réponse modèle").click()
        self.assertEqual(self.page.locator("#ee3-model p").last.inner_text(), prompt.response.position_claire)
        self.page.locator("#ee3-model [data-dialog-close]").click()
        self.page.locator("[data-response-edit]").click()
        expect(self.page.locator("[name='position_claire']")).to_have_value(opinion)

    def test_ee3_model_preview_preserves_draft_and_restores_only_on_confirmation(self):
        self._import_ee_tache_three_content()
        prompt = Prompt.objects.get(content_key="ee-tache3:mai:combinaison-4")
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        self.page.locator("[data-response-edit]").click()
        title = self.page.locator("[name='reformulation']")
        title.fill("Mon titre")
        preview = self.page.get_by_role("button", name="Voir la réponse modèle")
        preview.click()
        dialog = self.page.locator("#ee3-model")
        expect(dialog).to_contain_text(prompt.model_content["position"])
        dialog.locator("[data-dialog-close]").click()
        expect(title).to_have_value("Mon titre")
        self.page.get_by_role("button", name="Enregistrer ma réponse").click()
        heading = self.page.locator(".ee-response-card__head h2")
        expect(heading).to_have_text("Mon titre")
        preview.click()
        restore = dialog.get_by_role("button", name="Rétablir le modèle")
        restore.click()
        self.page.locator("[data-confirm-cancel]").click()
        expect(dialog).to_be_visible()
        expect(heading).to_have_text("Mon titre")
        restore.click()
        self.page.locator("[data-confirm-accept]").click()
        expect(heading).to_have_text(prompt.model_content["reformulation"])
        expect(preview).to_have_count(0)

    def test_ee3_memory_bookmarks_open_the_single_formulations_feature(self):
        self._import_ee_tache_three_content()
        paths = [reverse("study:task_memories", args=["ee", "tache-3"])] + [
            reverse("study:task_memory_detail", args=["ee", "tache-3", number])
            for number in range(1, 5)
        ]
        for path in paths:
            self.page.goto(self.live_server_url + path)
            self.assertEqual(self.page.url, self.live_server_url + reverse("study:ee_formulations"))
            expect(self.page.get_by_role("heading", name="Formulations", exact=True)).to_be_visible()
            expect(self.page.locator(".formulation-directory-table")).to_have_count(2)
            expect(self.page.locator("[data-formulation-subdivision]")).to_have_count(21)
            self.assert_no_horizontal_overflow()

    def test_tache_one_question_response_editor_saves_and_reopens(self):
        task = Command()._import_sections(load_sections())["eo/tache-1"]
        page_url = reverse(
            "study:task_detail",
            args=[task.part.slug, task.slug],
        )
        self.page.goto(self.live_server_url + page_url)

        edit_buttons = self.page.locator("[data-question-response-edit]")
        self.assertEqual(edit_buttons.count(), 70)
        first_row = self.page.locator("[data-question-bank-question]").first
        first_button = first_row.locator("[data-question-response-edit]")
        first_button.click()

        dialog = self.page.locator("[data-question-response-dialog]")
        dialog.wait_for(state="visible")
        body = dialog.locator("[data-question-response-body]")
        body.fill("Voici ma réponse personnelle.")
        with self.page.expect_response(
            lambda response: "/reponse/" in response.url
        ) as response_info:
            dialog.get_by_role("button", name="Enregistrer").click()
        save_response = response_info.value
        self.assertEqual(
            save_response.status,
            200,
            save_response.text(),
        )
        dialog.wait_for(state="hidden", timeout=5_000)

        self.assertEqual(
            first_row.locator("[data-question-response-display]").inner_text(),
            "Voici ma réponse personnelle.",
        )
        question_key = first_row.get_attribute("data-question-key")
        self.assertTrue(
            PersonalQuestionResponse.objects.filter(
                user=self.user,
                task=task,
                question_key=question_key,
                body="Voici ma réponse personnelle.",
            ).exists()
        )

        first_button.click()
        dialog.wait_for(state="visible")
        self.assertEqual(body.input_value(), "Voici ma réponse personnelle.")
        self.assert_no_horizontal_overflow()

    def test_question_editors_stay_locked_during_a_slow_save(self):
        task = Command()._import_sections(load_sections())["eo/tache-1"]
        self.page.goto(
            self.live_server_url
            + reverse(
                "study:task_detail",
                args=[task.part.slug, task.slug],
            )
        )
        rows = self.page.locator("[data-question-bank-question]")
        first_row = rows.nth(0)
        second_row = rows.nth(1)
        dialog = self.page.locator("[data-question-response-dialog]")
        body = dialog.locator("[data-question-response-body]")

        self.page.evaluate(
            """
            () => {
              const originalFetch = window.fetch.bind(window);
              window.fetch = (url, options) => {
                if (!String(url).includes("/reponse/")) {
                  return originalFetch(url, options);
                }
                return new Promise((resolve, reject) => {
                  window.__releaseQuestionResponseSave = () => {
                    originalFetch(url, options).then(resolve, reject);
                  };
                });
              };
            }
            """
        )

        first_row.locator("[data-question-response-edit]").click()
        body.fill("Réponse enregistrée lentement.")
        dialog.get_by_role("button", name="Enregistrer").click()
        self.page.wait_for_function(
            "() => typeof window.__releaseQuestionResponseSave === 'function'"
        )
        dialog.get_by_role("button", name="Annuler").click()
        second_button = second_row.locator("[data-question-response-edit]")
        self.assertTrue(second_button.is_disabled())

        self.page.evaluate("window.__releaseQuestionResponseSave()")
        first_row.locator(
            "[data-question-response-display]"
        ).get_by_text("Réponse enregistrée lentement.", exact=True).wait_for()
        self.page.wait_for_function(
            """
            () => Array.from(
              document.querySelectorAll("[data-question-response-edit]")
            ).every(button => !button.disabled)
            """
        )

        second_button.click()
        dialog.wait_for(state="visible")
        self.assertTrue(dialog.is_visible())
        self.assertEqual(body.input_value(), "")
        self.assertTrue(
            second_row.locator(
                "[data-question-response-preview]"
            ).evaluate("element => element.classList.contains('hidden')")
        )

    def test_ee_tache_three_overview_cards_have_bounded_hover_content(self):
        _, task = self._import_ee_tache_three_content()
        overview_url = reverse(
            "study:task_detail",
            args=[task.part.slug, task.slug],
        )

        self.page.set_viewport_size({"width": 1183, "height": 844})
        self.page.goto(self.live_server_url + overview_url)
        overview_entries = self.page.locator(
            "[data-task-choice]"
        )
        self.assertEqual(overview_entries.count(), 2)
        overview_entries.first.hover()
        self.assertEqual(
            overview_entries.first.evaluate(
                "entry => getComputedStyle(entry).textDecorationLine"
            ),
            "none",
        )
        self.assertEqual(
            len(
                self.page.locator(".home-destinations").evaluate(
                    "element => getComputedStyle(element)"
                    ".gridTemplateColumns.split(' ')"
                )
            ),
            2,
        )
        self.assert_no_horizontal_overflow()

    def test_subject_directory_links_keep_the_current_tab_and_history(self):
        self.theme.delete()
        call_command("import_content", stdout=StringIO())
        provision_user_study_data(self.user)
        for part, tache in (("ee", 1), ("ee", 2), ("ee", 3), ("eo", 2), ("eo", 3)):
            path = reverse("study:task_browse", args=[part, f"tache-{tache}"])
            directory = self.live_server_url + path + "?deduplicate=0"
            self.page.goto(directory)
            group = self.page.locator("[data-t1-table-theme]").first
            link = group.locator(".subject-table-row-link").first
            for mode, activate in (("Cartes", link.click), ("Tableau", lambda: link.press("Enter"))):
                with self.subTest(part=part, tache=tache, mode=mode):
                    self.page.get_by_role("button", name=mode, exact=True).click()
                    if not group.evaluate("element => element.open"):
                        group.locator(":scope > summary").click()
                    self.assert_opens_in_current_tab(activate, link.get_attribute("href"))
                    self.page.go_back()
                    expect(self.page).to_have_url(directory)

    def test_subject_collections_reuse_rows_and_controls_in_both_views(self):
        self.theme.delete()
        call_command("import_content", stdout=StringIO())
        provision_user_study_data(self.user)
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: { writeText: text => {
                window.__subjectCopy = text;
                return Promise.resolve();
              }},
            });
            """
        )
        for part, tache, count, source in (
            ("eo", 3, 167, "oral-subject-prompts"),
            ("eo", 2, 348, "tache-two-theme-prompts"),
            ("ee", 1, 138, None),
            ("ee", 2, 138, None),
            ("ee", 3, 138, None),
        ):
            with self.subTest(part=part, tache=tache):
                url = self.live_server_url + reverse(
                    "study:task_browse", args=[part, f"tache-{tache}"]
                ) + "?deduplicate=0"
                self.page.goto(url)
                rows = self.page.locator("[data-subject-collection-row]")
                self.assertEqual(rows.count(), count)
                progress_total = 164 if (part, tache) == ("eo", 2) else count
                expect(self.page.locator(
                    "[data-collection-progress-value]"
                )).to_have_text(f"0/{progress_total}")
                for width in (320, 390, 760, 900, 1183, 1292):
                    with self.subTest(header_width=width):
                        self.page.set_viewport_size({"width": width, "height": 844})
                        self.assert_compact_collection_toolbar()
                self.assertEqual(rows.locator("a").count(), count)
                self.assertEqual(rows.locator("[data-subject-retry-key]").count(), count)
                self.assertEqual(rows.get_by_role("checkbox").count(), count)
                self.assertEqual(
                    rows.locator("[data-prompt-copy]").count(),
                    count if source else 0,
                )
                self.assertEqual(
                    len(set(rows.locator("a").evaluate_all(
                        "links => links.map(link => link.href)"
                    ))),
                    count,
                )
                if part == "eo" and tache == 3:
                    expected_groups = {
                        reverse("study:response_detail", args=[part, "tache-3", pk]):
                        [family_slug, f"theme-{theme_slug}"]
                        for pk, family_slug, theme_slug in Prompt.objects.filter(
                            theme__task__part__slug=part,
                            theme__task__slug="tache-3",
                            is_active=True,
                        ).values_list("pk", "family__slug", "theme__slug")
                    }
                    actual_groups = rows.evaluate_all(
                        """rows => Object.fromEntries(rows.map(row => [
                          new URL(row.querySelector("a").href).pathname,
                          [row.closest("[data-subject-family-group]").dataset.subjectFamilyGroup,
                           row.closest("[data-t1-table-theme]").id],
                        ]))"""
                    )
                    self.assertEqual(actual_groups, expected_groups)
                    self.assertEqual(
                        self.page.locator("[data-subject-family-group]").count(), 41
                    )
                    self.assertEqual(
                        self.page.get_by_role("heading", name="Par famille de sujets").count(),
                        0,
                    )
                self.assertTrue(self.page.evaluate(
                    """
                    () => {
                      const ids = Array.from(document.querySelectorAll("[id]"),
                        element => element.id);
                      window.__subjectRows = Array.from(document.querySelectorAll(
                        "[data-subject-collection-row]"));
                      return ids.length === new Set(ids).size;
                    }
                    """
                ))
                payload = json.loads(
                    self.page.locator(f"#{source}").text_content()
                ) if source else None
                widths = (320, 390, 1183) if part == "eo" and tache == 3 else (390, 1183)
                for width in widths:
                    self.page.set_viewport_size({"width": width, "height": 844})
                    for mode, label in (("cards", "Cartes"), ("table", "Tableau")):
                        with self.subTest(width=width, mode=mode):
                            self.page.get_by_role("button", name=label, exact=True).click()
                            group = self.page.locator("[data-t1-table-theme]").first
                            if not group.evaluate("element => element.open"):
                                group.locator(":scope > summary").click()
                            if part == "eo" and tache == 3:
                                group.locator(":scope > summary").click()
                                self.assertFalse(group.evaluate("element => element.open"))
                                group.locator(":scope > summary").press("Enter")
                                self.assertTrue(group.evaluate("element => element.open"))
                                family = group.locator("[data-subject-family-group]").first
                                expect(family.locator("th[scope='rowgroup']")).to_be_visible()
                            self.assertTrue(self.page.evaluate(
                                """
                                () => window.__subjectRows.every((row, index) =>
                                  row === document.querySelectorAll(
                                    "[data-subject-collection-row]")[index])
                                """
                            ))
                            self.assertEqual(
                                self.page.evaluate("localStorage.getItem('collectionViewMode')"),
                                mode,
                            )
                            first_row = rows.first
                            self.assertEqual(
                                first_row.evaluate("row => getComputedStyle(row).display"),
                                "grid" if mode == "cards" else "table-row",
                            )
                            self.assertEqual(first_row.get_attribute("role"), "row")
                            self.assertTrue(first_row.get_by_role("checkbox").is_visible())
                            self.assertEqual(
                                first_row.locator(".t1-table__questions").is_visible(),
                                (part, tache) != ("ee", 2) and (mode == "cards" or width > 640),
                            )
                            self.assertTrue(rows.evaluate_all(
                                """
                                rows => rows.every(row => {
                                  const bounds = row.getBoundingClientRect();
                                  if (!bounds.width) return true;
                                  return Array.from(row.querySelectorAll("button, .progress-status"))
                                    .every(element => {
                                      const box = element.getBoundingClientRect();
                                      return box.left >= bounds.left && box.right <= bounds.right;
                                    });
                                })
                                """
                            ))
                            if mode == "table" and width > 640:
                                self.assertEqual(self.page.locator(
                                    ".collection-table-header--subject-directory > span"
                                ).evaluate_all(
                                    """labels => new Set(labels.map(element =>
                                      Math.round(element.getBoundingClientRect().top))).size"""
                                ), 1)
                            self.assertTrue(first_row.get_by_role("checkbox").locator("..").locator(
                                "input[name='csrfmiddlewaretoken']"
                            ).input_value())
                            if source:
                                copy = first_row.locator("[data-prompt-copy]")
                                key = copy.get_attribute("data-prompt-copy-key")
                                self.page.evaluate("window.__subjectCopy = null")
                                copy.click()
                                self.page.wait_for_function(
                                    "text => window.__subjectCopy === text",
                                    arg=payload[key],
                                )
                                self.assertEqual(self.page.url, url)
                                self.assertEqual(len(self.context.pages), 1)
                            self.assertIsNone(first_row.locator("a").get_attribute("target"))
                            self.assert_no_horizontal_overflow()

                self.page.reload()
                self.assertEqual(
                    self.page.locator("html").get_attribute("data-collection-view-mode"),
                    "table",
                )
                self.assertEqual(self.page.locator("[data-t1-table-theme][open]").count(), 0)
                self.page.get_by_role("button", name="Cartes", exact=True).click()
                self.assertEqual(
                    self.page.locator("[data-t1-table-theme][open]").count(),
                    {("eo", 3): 7, ("ee", 2): 3}.get((part, tache), 11),
                )
                row = rows.first
                id_attribute = (
                    "data-writing-sujet-progress-row" if part == "ee" and tache < 3
                    else "data-subject-progress-row"
                )
                subject_id = row.get_attribute(id_attribute)
                equivalents = self.page.locator(f'[{id_attribute}="{subject_id}"]')
                self.click_subject_marker(row.get_by_role("checkbox"))
                self.assertEqual(self.page.url, url)
                self.assertEqual(
                    equivalents.locator('button[aria-checked="true"]').count(),
                    equivalents.count(),
                )
                completed = 1 if (part, tache) == ("eo", 2) else equivalents.count()
                expect(self.page.locator(
                    "[data-collection-progress-value]"
                )).to_have_text(f"{completed}/{progress_total}")

        first_ee3_prompt = Prompt.objects.filter(
            theme__task__part__slug="ee", theme__task__slug="tache-3"
        ).select_related("theme__task__part").first()
        month = content.load_tache_two_subject_months()[0]
        batch = month.batches[0]
        other_directories = [
            reverse("study:task_phrases", args=[part, f"tache-{tache}"])
            for part, tache in (("eo", 2), ("eo", 3))
        ] + [
            reverse("study:task_subject_batch", args=[
                "eo", "tache-2", month.slug, batch.number,
            ]),
            theme_detail_url(first_ee3_prompt.theme),
        ]
        for path in other_directories:
            self.page.goto(self.live_server_url + path)
            expect(self.page.locator("[data-collection-progress-value]")).to_have_count(1)
            for width in (320, 390, 900, 1292):
                with self.subTest(path=path, width=width):
                    self.page.set_viewport_size({"width": width, "height": 844})
                    self.assert_compact_collection_toolbar()

    def test_oral_subthemes_are_static_row_groups_with_sorting_and_progress(self):
        first = self.first.response.prompts.get(is_canonical=True)
        second = self.second.response.prompts.get(is_canonical=True)
        second_family = factories.make_family("nested-second")
        second.family = second_family
        second.text = "Zulu : deuxième sujet"
        second.save(update_fields=["family", "text"])
        Prompt.objects.create(
            content_key="test:nested-family-alias",
            theme=self.theme,
            family=second_family,
            response=first.response,
            number=second.number + 100,
            text="Alpha : formulation partagée",
        )
        other_theme = factories.make_theme("nested-other", task=self.task)
        Prompt.objects.create(
            content_key="test:nested-theme-alias",
            theme=other_theme,
            family=first.family,
            response=first.response,
            number=1,
            text="Le sujet dans un autre thème",
        )
        url = self.live_server_url + reverse(
            "study:task_browse", args=["eo", "tache-3"]
        ) + "?deduplicate=0"
        self.page.goto(url)
        self.page.get_by_role("button", name="Tableau", exact=True).click()
        theme = self.page.locator(f"#theme-{self.theme.slug}")
        family = theme.locator(
            f'[data-subject-family-group="{first.family.slug}"]'
        )
        other_family = theme.locator(
            f'[data-subject-family-group="{second_family.slug}"]'
        )
        row = family.locator("[data-subject-collection-row]")
        expect(theme.locator("table")).to_have_count(1)
        expect(theme.locator("details")).to_have_count(0)
        theme.locator(":scope > summary").press("Enter")
        expect(row).to_be_visible()
        expect(other_family.locator("th[scope='rowgroup']")).to_be_visible()
        theme.locator(":scope > summary").click()
        self.assertFalse(row.is_visible())
        theme.locator(":scope > summary").click()
        expect(row).to_be_visible()

        self.page.get_by_role("button", name="Cartes", exact=True).click()
        expect(row).to_be_hidden()
        theme.locator(":scope > summary").click()
        expect(row).to_be_visible()
        self.page.get_by_role("button", name="Tableau", exact=True).click()
        expect(row).to_be_visible()

        titles = other_family.locator(".subject-table-row-link")
        original = titles.all_text_contents()
        theme.locator('[data-nested-table-sort="subject"]').click()
        self.assertEqual(titles.all_text_contents(), list(reversed(original)))
        expect(row).to_have_count(1)
        expect(self.page.locator("[data-subject-collection-row]")).to_have_count(4)

        self.click_subject_marker(row.get_by_role("checkbox"))
        expect(theme.locator(":scope > summary .progress-status")).to_have_text("1/2")
        expect(family.locator(".subject-subheading__progress")).to_contain_text("1/1")
        expect(other_family.locator(".subject-subheading__progress")).to_contain_text("1/2")
        expect(
            self.page.locator(f"#theme-{other_theme.slug} > summary .progress-status")
        ).to_have_text("1/1")
        self.assertTrue(theme.evaluate("element => element.open"))
        expect(row.get_by_role("checkbox")).to_be_checked()
        expect(row.locator(".progress-status")).to_have_text("Terminé")
        self.assert_no_horizontal_overflow()

    def test_filtered_directory_drops_empty_groups_and_updates_matching_counts(self):
        other = factories.make_theme("autre", order=2, task=self.task)
        factories.make_response(theme=other)
        second = self.second.response.prompts.get()
        second.family = factories.make_family("second")
        second.save(update_fields=["family"])
        self.page.set_viewport_size({"width": 320, "height": 700})
        self.page.goto(self.live_server_url + reverse(
            "study:task_browse", args=["eo", "tache-3"],
        ) + "?etat=new&tri=az")
        theme = self.page.locator(f"#theme-{self.theme.slug}")
        groups = self.page.locator("[data-t1-table-theme][open]")
        for mode in ("Tableau", "Cartes"):
            self.page.get_by_role("button", name=mode, exact=True).click()
            expect(groups).to_have_count(2)
            expect(theme.locator("th[scope=rowgroup]")).to_have_count(2)
            self.assert_no_horizontal_overflow()
        self.click_subject_marker(theme.get_by_role("checkbox").first)
        expect(theme.locator("th[scope=rowgroup]")).to_have_count(1)
        expect(theme.locator(".t1-theme__count")).to_have_text("1 sujet")
        expect(theme.locator("summary .progress-status")).to_have_text("0/1")
        self.click_subject_marker(theme.get_by_role("checkbox"))
        expect(theme).to_have_count(0)
        expect(groups).to_have_count(1)
        expect(self.page.locator("[data-subject-result-count]")).to_have_text("1 sujet")
        expect(self.page.locator("#theme-autre").get_by_role("checkbox")).to_be_focused()

    def test_eo3_picker_keeps_the_practice_themes_open_after_saving_a_marker(self):
        self.theme.delete()
        self._import_eo_tache_three_content()
        self.page.set_viewport_size({"width": 320, "height": 700})
        self.page.goto(self.live_server_url + reverse("study:task_browse", args=["eo", "tache-3"]))
        groups = self.page.locator("[data-t1-table-theme]")
        labels = groups.locator(".t1-theme__title").all_inner_texts()
        self.page.goto(self.live_server_url + reverse("study:eo3_topic_picker"))
        expect(groups.locator(".t1-theme__title")).to_have_text(labels)
        expect(groups.locator("[data-subject-family-group]")).to_have_count(61)
        group = groups.first
        group.locator("summary").click()
        expect(group.locator("th[scope=rowgroup]").first).to_be_visible()
        group.locator("[data-subject-retry-key] button").first.click()
        expect(self.page.locator(".oral-sujet-result-count")).to_contain_text("1 à refaire")
        expect(group.locator('[aria-pressed="true"]')).to_be_visible()
        expect(self.page.locator("[data-t1-table-theme][open]")).to_have_count(1)
        self.assert_no_horizontal_overflow()

    def test_shared_subject_table_keeps_sorting_and_completion(self):
        first = self.first.response.prompts.get(is_canonical=True)
        second = self.second.response.prompts.get(is_canonical=True)
        first.text = "Zulu : premier sujet"
        first.save(update_fields=["text"])
        second.text = "Alpha : deuxième sujet"
        second.family = first.family
        second.save(update_fields=["text", "family"])
        self.page.goto(self.live_server_url + reverse(
            "study:task_browse", args=["eo", "tache-3"],
        ) + "?deduplicate=0")
        self.page.get_by_role("button", name="Tableau", exact=True).click()
        theme = self.page.locator(f"#theme-{self.theme.slug}")
        family = theme.locator(
            f'[data-subject-family-group="{first.family.slug}"]',
        )
        theme.locator(":scope > summary").click()
        links = family.locator(".subject-table-row-link")
        expect(links).to_have_count(2)
        theme.locator('[data-nested-table-sort="subject"]').click()
        expect(links).to_have_text([second.text, first.text])
        row = family.locator(f'[data-subject-progress-row="{first.response_id}"]')
        self.click_subject_marker(row.get_by_role("checkbox"))
        expect(links).to_have_text([second.text, first.text])
        expect(row.get_by_role("checkbox")).to_be_checked()
        expect(row.locator(".progress-status")).to_have_text("Terminé")
        self.assert_no_horizontal_overflow()

    def test_oral_subject_actions_stay_compact_in_cards_and_table(self):
        self.theme.delete()
        call_command("import_content", stdout=StringIO())
        self.page.set_viewport_size({"width": 320, "height": 844})
        for task in ("tache-2", "tache-3"):
            self.page.goto(self.live_server_url + reverse("study:task_browse", args=["eo", task]))
            group = self.page.locator("[data-t1-table-theme]").first
            row = group.locator("[data-subject-collection-row]").first
            for mode in ("Cartes", "Tableau"):
                with self.subTest(task=task, mode=mode):
                    self.page.get_by_role("button", name=mode, exact=True).click()
                    if not group.evaluate("element => element.open"):
                        group.locator(":scope > summary").click()
                    shell = group.locator(".t1-table-shell").first.bounding_box()
                    self.assert_matching_actions(row.locator(".subject-retry button, [role=checkbox]"), 2)
                    for action in (
                        row.get_by_role("button", name=re.compile("^À refaire :")),
                        row.get_by_role("checkbox"),
                    ):
                        expect(action).to_be_visible()
                        box = action.bounding_box()
                        self.assertGreaterEqual(box["width"], 24)
                        self.assertLess(box["width"], 32)
                        self.assertAlmostEqual(box["height"], box["width"], delta=0.5)
                        self.assertGreaterEqual(box["x"], shell["x"] - 1)
                        self.assertLessEqual(box["x"] + box["width"], shell["x"] + shell["width"] + 1)
                    expect(row.locator(".subject-collection__arrow")).to_have_count(0)

    def test_eo2_compact_subject_cards_keep_questions_and_status_inside_rows(self):
        self._import_eo_tache_two_content()
        self.page.set_viewport_size({"width": 320, "height": 844})
        self.page.goto(self.live_server_url + reverse("study:task_browse", args=["eo", "tache-2"]))
        self.page.get_by_role("button", name="Cartes", exact=True).click()
        group = self.page.locator("[data-t1-table-theme]").first
        group.locator(":scope > summary").click()
        row = group.locator("[data-subject-collection-row]").first
        status = row.locator(".progress-status")
        questions = row.locator(".t1-table__questions")
        expect(status).to_have_text("À commencer")
        bounds = row.bounding_box()
        badge = status.bounding_box()
        self.assertGreaterEqual(badge["x"], bounds["x"] - 1)
        self.assertLessEqual(badge["x"] + badge["width"], bounds["x"] + bounds["width"] + 1)
        expect(questions).to_be_visible()
        expect(questions).to_have_text(re.compile(r"\d+ questions?"))

        self.page.get_by_role("button", name="Tableau", exact=True).click()
        if not group.evaluate("element => element.open"):
            group.locator(":scope > summary").click()
        expect(row.get_by_role("checkbox")).to_be_visible()
        expect(questions).to_be_hidden()
        self.assert_no_horizontal_overflow()

    def test_eo2_subject_filter_can_be_combined_reset_and_marked_to_retry(self):
        self._import_eo_tache_two_content()
        url = self.live_server_url + reverse("study:task_browse", args=["eo", "tache-2"])
        self.page.goto(url)
        form = self.page.locator(".oral-sujet-filters")
        apply = form.get_by_role("button", name="Appliquer les filtres", exact=True)
        expect(apply.locator('[data-icon="check"]')).to_be_visible()
        box = apply.bounding_box()
        self.assertAlmostEqual(box["width"], box["height"], delta=0.5)
        rows = self.page.locator("[data-subject-collection-row]")
        total = rows.count()
        form.get_by_role("button", name="Thème Tous les thèmes").click()
        form.get_by_role("listbox", name="Thème").get_by_role(
            "option", name=re.compile("^Logement"),
        ).click()
        expect(self.page).to_have_url(re.compile(rf"{re.escape(url)}\?.*\btheme=logement\b"))
        sort = form.get_by_role("button", name="Tri Ordre du catalogue")
        sort.press("ArrowDown")
        options = form.get_by_role("listbox", name="Tri")
        expect(options).to_be_focused()
        self.page.keyboard.press("ArrowDown")
        expect(options).to_have_attribute(
            "aria-activedescendant",
            options.get_by_role("option", name="Sujet : A → Z").get_attribute("id"),
        )
        self.page.keyboard.press("Enter")
        expect(self.page).to_have_url(re.compile(rf"{re.escape(url)}\?.*theme=logement.*tri=az"))
        expect(form.get_by_role("button", name="Tri Sujet : A → Z")).to_be_visible()
        selected_url = self.page.url
        count = rows.count()
        self.assertGreater(count, 1)
        self.assertLess(count, total)
        expect(self.page.locator(".oral-sujet-result-count")).to_have_text(f"{count} sujets")
        form.get_by_role("button", name="Statut Tous les statuts").click()
        form.get_by_role("option", name="Terminés", exact=True).click()
        expect(self.page).to_have_url(re.compile(rf"{re.escape(url)}\?.*etat=done"))
        expect(rows).to_have_count(0)
        expect(self.page.get_by_text("Aucun sujet ne correspond à ces filtres.")).to_be_visible()
        reset = form.get_by_role("link", name="Réinitialiser les filtres", exact=True)
        expect(reset.locator('[data-icon="reset"]')).to_be_visible()
        reset.press("Enter")
        expect(self.page).to_have_url(url)
        expect(rows).to_have_count(total)
        self.page.goto(selected_url)
        expect(rows).to_have_count(count)
        expect(form.locator('[name="theme"]')).to_have_value("logement")
        expect(form.locator('[name="tri"]')).to_have_value("az")

        retry = rows.first.locator("[data-subject-retry-key] button")
        subject = rows.first.locator(".subject-table-row-link").inner_text()
        self.click_subject_marker(retry)
        expect(retry).to_have_attribute("aria-pressed", "true")
        form.get_by_text("Statut", exact=True).click()
        form.get_by_role("listbox", name="Statut").get_by_role("option", name="À refaire").click()
        expect(self.page).to_have_url(re.compile(rf"{re.escape(url)}\?.*etat=retry"))
        expect(rows).to_have_count(1)
        expect(rows.locator(".subject-table-row-link")).to_have_text(subject)
        expect(form.get_by_role("button", name="Statut À refaire")).to_be_visible()
        retry_url = self.page.url
        self.assertEqual(parse_qs(urlsplit(retry_url).query)["etat"], ["retry"])
        self.click_subject_marker(rows.get_by_role("button", name=re.compile("^À refaire :")))
        expect(self.page.get_by_text("Aucun sujet à refaire ne correspond à ces filtres.")).to_be_visible()
        expect(rows).to_have_count(0)
        expect(self.page).to_have_url(retry_url)

    def test_writing_directory_filters_and_shared_control_shapes(self):
        self._import_ee_writing_content()
        url = self.live_server_url + reverse("study:task_browse", args=["ee", "tache-2"])
        self.page.goto(url + "?deduplicate=0")
        form = self.page.get_by_role("form", name="Filtrer et trier les sujets")
        status = form.get_by_role("button", name="Statut Tous les statuts")
        apply = form.get_by_role("button", name="Appliquer les filtres")
        search = self.page.get_by_role("search").get_by_role("button", name="Rechercher")

        def assert_square(control):
            box = control.bounding_box()
            self.assertAlmostEqual(box["width"], box["height"], delta=0.5)

        for width in (1183, 390):
            self.page.set_viewport_size({"width": width, "height": 844})
            expect(status).to_have_css("border-radius", "6px")
            expect(self.page.locator("#subject-directory-search")).to_have_css("border-radius", "6px")
            expect(apply).to_have_css("border-radius", "50%")
            assert_square(apply)
            if width == 390:
                assert_square(search)
                assert_square(self.page.get_by_role("button", name="Tableau", exact=True))
            self.assert_no_horizontal_overflow()

        status.click()
        form.get_by_role("option", name="À refaire").click()
        apply.click()
        expect(self.page.get_by_text("Aucun sujet à refaire ne correspond à ces filtres.")).to_be_visible()
        reset = form.get_by_role("link", name="Réinitialiser les filtres")
        assert_square(reset)
        for width in (390, 1183):
            self.page.set_viewport_size({"width": width, "height": 844})
            first = apply if width == 390 else form.get_by_role("button", name="Thème Tous les thèmes")
            frame, left, right = (control.bounding_box() for control in (form, first, reset))
            self.assertAlmostEqual(
                left["x"] - frame["x"],
                frame["x"] + frame["width"] - right["x"] - right["width"],
                delta=1,
            )
        reset.click()
        expect(self.page).to_have_url(url + "?deduplicate=0")
        search.click()
        assert_square(self.page.get_by_role("button", name="Chercher", exact=True))

        self.context.clear_cookies()
        self.page.goto(self.live_server_url + reverse("study:login"))
        expect(self.page.locator(".auth-panel")).to_have_css("border-radius", "8px")
        expect(self.page.locator("#id_pin")).to_have_css("border-radius", "6px")
        expect(self.page.get_by_role("button", name="Continuer")).to_have_css("border-radius", "999px")

    def test_ee2_replacement_themes_are_top_level_and_selectable_in_simulation(self):
        self._import_ee_writing_content()
        self.page.goto(self.live_server_url + reverse(
            "study:task_browse", args=["ee", "tache-2"],
        ))
        groups = self.page.locator(".t1-table-groups > details[data-t1-table-theme]")
        expect(groups).to_have_count(13)
        expect(groups.locator("summary").filter(has_text="Loisirs & culture")).to_have_count(0)
        for slug, count in (("sorties-evenements", 10), ("artistes-personnalites", 3), ("activites-participation", 3)):
            group = groups.and_(self.page.locator(f"#theme-{slug}"))
            group.locator("summary").click()
            expect(group.locator("[data-writing-sujet-progress-row]")).to_have_count(count)
            expect(group.locator("[data-subject-family-group]")).to_have_count(0)
            group.locator("summary").click()
        self.assert_no_horizontal_overflow()

        self.page.goto(self.live_server_url + reverse("study:ee2_subject_picker"))
        filters = self.page.get_by_role("form", name="Filtrer et trier les sujets")
        filters.get_by_role("button", name="Thème Tous les thèmes").click()
        options = filters.get_by_role("listbox", name="Thème")
        expect(options.get_by_role("option", name="Loisirs & culture")).to_have_count(0)
        expect(options.get_by_role("option", name="Sorties & événements culturels")).to_be_visible()
        expect(options.get_by_role("option", name="Artistes & personnalités")).to_be_visible()
        options.get_by_role("option", name="Activités & participation").click()
        expect(self.page).to_have_url(re.compile(r"[?&]theme=activites-participation(?:&|$)"))
        results = self.page.locator("[data-simulation-picker-results]")
        expect(results.locator("tbody tr")).to_have_count(3)
        expect(results.locator("th[scope='rowgroup']")).to_have_count(0)
        self.assert_no_horizontal_overflow()

        results.locator("tbody tr").last.get_by_role("link", name=re.compile("^Pratiquer :")).click()
        nav = self.page.get_by_role("navigation", name="Navigation entre les sujets")
        expect(nav.get_by_role("button")).to_contain_text("Sujet 3 sur 3")
        forward = nav.get_by_role("link", name="Thème suivant : Sport & santé · premier sujet")
        expect(forward).to_have_class(re.compile("prompt-nav__link--theme"))
        forward.click()
        expect(self.page).to_have_url(re.compile(re.escape(reverse("study:ee2_simulation")) + r"\?sujet_id=\d+$"))
        expect(nav.get_by_role("button")).to_contain_text("Sujet 1 sur ")
        expect(self.page.locator('.task-context [aria-current="page"]')).to_have_text("Sport & santé")
        self.assert_no_horizontal_overflow()

    def assert_matching_actions(self, actions, count):
        sizes = actions.evaluate_all(
            """buttons => buttons.map(button => {
              const hit = button.getBoundingClientRect();
              const circle = getComputedStyle(button, "::before");
              const glyph = button.querySelector("svg").getBoundingClientRect();
              const border = circle.boxSizing === "border-box" ? 0 : 2 * parseFloat(circle.borderWidth);
              return [
                hit.width, hit.height,
                (parseFloat(circle.width) + border) || hit.width,
                (parseFloat(circle.height) + border) || hit.height,
                glyph.width, glyph.height,
              ];
            })"""
        )
        self.assertEqual(len(sizes), count)
        self.assertEqual(sizes, [sizes[0]] * count)
        self.assertGreaterEqual(sizes[0][0], 24)
        self.assertEqual(sizes[0][:4], [sizes[0][0]] * 4)
        return sizes[0][0]

    def assert_written_subject_actions(self, row):
        expect(row.locator(".subject-collection__arrow")).to_have_count(0)
        self.assertLess(self.assert_matching_actions(row.locator("button"), 3), 32)
        cells = row.locator(":scope > td")
        actions = cells.nth(-2)
        buttons = actions.locator("button")
        expect(buttons).to_have_count(3)
        expect(buttons.nth(0)).to_have_accessible_name(re.compile("^À refaire :"))
        expect(buttons.nth(1)).to_have_accessible_name(re.compile("^Remettre ce sujet à commencer :"))
        expect(buttons.nth(2)).to_have_role("checkbox")
        status = cells.last.locator(".progress-status")
        expect(status).to_be_visible()
        self.assertTrue(actions.evaluate(
            """cell => {
              const bounds = cell.getBoundingClientRect();
              const shell = cell.closest(".t1-table-shell").getBoundingClientRect();
              const statusCell = cell.nextElementSibling;
              const status = statusCell.querySelector(".progress-status").getBoundingClientRect();
              if (status.right > Math.min(statusCell.getBoundingClientRect().right, shell.right) + 1) return false;
              return [...cell.querySelectorAll("button")].every(button => {
                const box = button.getBoundingClientRect();
                return box.left >= Math.max(bounds.left, shell.left) - 1
                    && box.right <= Math.min(bounds.right, shell.right, status.left) + 1;
              });
            }"""
        ))

    def test_ee2_directory_reset_updates_cards_table_and_shared_progress(self):
        task = self._import_ee_writing_content()[2]
        sujet = task.writing_sujets.get(slug="avril-combinaison-4")
        PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body="Mon texte à garder.")
        SubjectRetry.objects.create(user=self.user, sujet=sujet)
        browse_url = self.live_server_url + reverse("study:task_browse", args=["ee", task.slug])
        filters = {"theme": sujet.category, "deduplicate": "0", "tri": "az"}
        self.page.goto(browse_url + "?" + urlencode(filters))
        rows = self.page.locator(f'[data-writing-sujet-progress-row="{sujet.pk}"]')
        reset = rows.last.get_by_role("button", name=re.compile("^Remettre ce sujet à commencer :"))
        status = rows.locator(".progress-status")
        self.assertGreater(rows.count(), 1)

        for width in (320, 1183):
            self.page.set_viewport_size({"width": width, "height": 844})
            for mode in ("Cartes", "Tableau"):
                with self.subTest(width=width, mode=mode):
                    self.page.get_by_role("button", name=mode, exact=True).click()
                    expect(rows.locator(".t1-table__versions")).to_have_count(0)
                    self.assert_written_subject_actions(rows.last)
                    if mode == "Tableau":
                        table = rows.last.locator("xpath=ancestor::table[1]")
                        expect(table.get_by_role("columnheader")).to_have_text(["Sujet", "Actions", "État"])
                    self.assert_no_horizontal_overflow()

        self.page.get_by_role("button", name="Cartes", exact=True).click()
        expect(status.first).to_have_text("En cours")
        self.click_subject_marker(reset)
        expect(status).to_have_text(["À commencer"] * rows.count())
        expect(rows.locator('[data-subject-retry-key] button[aria-pressed="true"]')).to_have_count(rows.count())

        self.page.get_by_role("button", name="Tableau", exact=True).click()
        retry = rows.first.get_by_role("button", name=re.compile("^À refaire :"))
        self.click_subject_marker(retry)
        expect(rows.locator('[data-subject-retry-key] button[aria-pressed="false"]')).to_have_count(rows.count())
        self.click_subject_marker(rows.first.get_by_role("checkbox"))
        completed_count = rows.count()
        fraction = self.page.locator("[data-collection-progress-value]")
        expect(fraction).to_have_text(f"{completed_count}/138")
        self.page.goto(browse_url + "?" + urlencode({**filters, "etat": "done"}))
        expect(rows).to_have_count(completed_count)
        reset.press("Enter")
        expect(rows).to_have_count(0)
        expect(fraction).to_have_text("0/138")
        expect(self.page.locator("[data-subject-directory-search] input[type=search]")).to_be_focused()
        self.page.reload()
        expect(self.page.get_by_text("Aucun sujet ne correspond à ces filtres.")).to_be_visible()

    def test_writing_detail_progress_card_resets_status_without_removing_saved_response(self):
        part = factories.make_part("ee")
        for slug in ("tache-1", "tache-2"):
            with self.subTest(task=slug):
                task = factories.make_task(part, slug)
                sujet = factories.make_writing_sujet(task)
                personal = PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body="Mon texte à garder.")
                self.page.goto(self.live_server_url + reverse("study:writing_sujet_detail", args=["ee", slug, sujet.pk]))
                card = self.page.locator(".response-sidebar-card--status")
                expect(card.get_by_text("Progression du sujet")).to_be_visible()
                expect(card.locator(".progress-status")).to_have_text("En cours")
                expect(card.get_by_text("Commencée")).to_be_visible()
                expect(card.locator("[data-subject-retry-key] button")).to_be_visible()
                self.click_subject_marker(card.get_by_role("button", name=re.compile("^Remettre ce sujet à commencer :")))
                expect(card.locator(".progress-status")).to_have_text("À commencer")
                expect(card.get_by_text("Commencée")).to_have_count(0)
                expect(self.page.locator(".section-card--personal .t1-response__body")).to_contain_text(personal.body)
                self.click_subject_marker(card.get_by_role("checkbox"))
                expect(card.locator(".progress-status")).to_have_text("Terminé")
                self.assertTrue(PersonalWritingResponse.objects.filter(pk=personal.pk, body=personal.body).exists())

    def test_ee2_formulations_match_the_subject_directory_layout(self):
        self._import_ee_writing_content()
        subjects_url = reverse("study:task_browse", args=["ee", "tache-2"])
        formulations_url = reverse("study:ee_tache_two_formulations")
        for width in (1280, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            for url in (subjects_url, formulations_url):
                with self.subTest(width=width, url=url):
                    self.page.goto(self.live_server_url + url)
                    if url == subjects_url:
                        self.page.get_by_role("button", name="Tableau", exact=True).click()
                    header = self.page.locator(".directory-header")
                    nav = self.page.locator(".task-nav")
                    self.assertAlmostEqual(
                        header.bounding_box()["width"], nav.bounding_box()["width"], delta=1,
                    )
                    title = header.get_by_role("heading", level=1).bounding_box()
                    metrics = header.locator("dl").bounding_box()
                    columns = self.page.locator(".collection-table-header").first
                    search = self.page.get_by_role("search").get_by_role("button", name="Rechercher")
                    button = search.bounding_box()
                    self.assertLessEqual(button["height"], 34)
                    if width == 1280:
                        self.assertAlmostEqual(
                            title["y"] + title["height"] / 2,
                            metrics["y"] + metrics["height"] / 2,
                            delta=1,
                        )
                        expect(columns).to_be_visible()
                        expect(search.get_by_text("Rechercher")).to_be_visible()
                        if url == subjects_url:
                            self.page.get_by_role("button", name="Cartes", exact=True).click()
                    else:
                        expect(columns).to_be_hidden()
                        self.assertAlmostEqual(button["width"], button["height"], delta=0.5)
                    self.assert_no_horizontal_overflow()

        group = self.page.locator('[data-formulation-table="functions"] [data-formulation-subdivision]').first
        group.locator("summary").click()
        group.get_by_role("checkbox").first.click()
        expect(self.page.locator('[data-formulation-progress-completed="overall"]')).to_have_text("1")
        self.page.get_by_role("searchbox").fill("titre")
        self.page.get_by_role("search").get_by_role("button", name="Rechercher").click()
        expect(self.page).to_have_url(self.live_server_url + reverse(
            "study:ee_tache_two_formulation_search", query={"q": "titre"},
        ))

    def test_written_retry_filters_update_all_equivalent_rows_in_place(self):
        self._import_ee_writing_content()
        self._import_ee_tache_three_content()
        for tache in (2, 3):
            with self.subTest(tache=tache):
                url = self.live_server_url + reverse("study:task_browse", args=["ee", f"tache-{tache}"])
                self.page.set_viewport_size({"width": 320, "height": 700})
                self.page.goto(url + "?deduplicate=0&tri=za")
                rows = self.page.locator("[data-subject-collection-row]")
                markers = rows.locator("[data-subject-retry-key]")
                keys = markers.evaluate_all("forms => forms.map(form => form.dataset.subjectRetryKey)")
                key = next(key for key in keys if keys.count(key) > 1)
                cohort = rows.filter(has=self.page.locator(f'[data-subject-retry-key="{key}"]'))
                retry = cohort.locator("[data-subject-retry-key] button")
                for mode in ("Tableau", "Cartes"):
                    self.page.get_by_role("button", name=mode, exact=True).click()
                    expect(retry.first).to_be_visible()
                    self.assert_no_horizontal_overflow()
                expect(retry.first.locator('[data-icon="bookmark"]')).to_be_visible()
                expect(cohort.first.locator("button[aria-pressed]")).to_have_count(1)
                self.click_subject_marker(retry.first)
                expect(cohort.locator('[data-subject-retry-key] button[aria-pressed="true"]')).to_have_count(keys.count(key))
                expect(cohort.locator('[aria-checked="true"]')).to_have_count(0)

                form = self.page.get_by_role("form", name="Filtrer et trier les sujets")
                form.get_by_role("button", name="Statut Tous les statuts").click()
                form.get_by_role("option", name="À refaire", exact=True).click()
                expect(rows).to_have_count(keys.count(key))
                query = parse_qs(urlsplit(self.page.url).query)
                self.assertEqual((query["etat"], query["tri"]), (["retry"], ["za"]))
                self.click_subject_marker(retry.first)
                expect(rows).to_have_count(0)
                expect(self.page.locator("[data-subject-result-count]")).to_have_text(
                    "Aucun sujet à refaire ne correspond à ces filtres.",
                )
                self.page.reload()
                expect(rows).to_have_count(0)

    def assert_scrollable_dialog_layout(self, dialog, close):
        body = dialog.locator(".methodology-dialog__body")
        box = dialog.bounding_box()
        viewport = self.page.viewport_size
        self.assertGreaterEqual(box["x"], 0)
        self.assertGreaterEqual(box["y"], 0)
        self.assertLessEqual(box["x"] + box["width"], viewport["width"])
        self.assertLessEqual(box["y"] + box["height"], viewport["height"])
        self.assertTrue(body.evaluate(
            "element => element.scrollWidth <= element.clientWidth"
        ))
        self.assertTrue(body.evaluate(
            "element => element.scrollHeight > element.clientHeight"
        ))
        self.assertGreaterEqual(close.bounding_box()["width"], 44)
        self.assertGreaterEqual(close.bounding_box()["height"], 44)

    def assert_writing_methodology_layout(self):
        dialog = self.page.locator("#writing-methodology-dialog")
        close = dialog.get_by_role("button", name="Fermer la méthodologie")
        expect(dialog).to_have_css("border-radius", "18px")
        expect(close).to_have_css("border-radius", "50%")
        self.assert_scrollable_dialog_layout(dialog, close)
        self.assertEqual(dialog.locator("a").count(), 0)
        self.assertIsNone(dialog.evaluate(
            "element => element.closest('.memory-overview-hero')"
        ))

    def test_writing_methodology_opens_locally_and_restores_focus(self):
        self._import_ee_writing_content()
        self._import_ee_tache_three_content()
        self.page.emulate_media(reduced_motion="reduce")
        for tache in (1, 2, 3):
            for route in ("study:task_detail", "study:task_browse"):
                url = self.live_server_url + reverse(route, args=["ee", f"tache-{tache}"])
                for width in (1292, 390, 320):
                    with self.subTest(tache=tache, route=route, width=width):
                        self.page.set_viewport_size({"width": width, "height": 844})
                        self.page.goto(url)
                        self.assertNotIn("formation-tcfcanada", self.page.content())
                        self.assertNotIn("reussir-tcf", self.page.content())
                        trigger = self.page.get_by_role("button", name="Méthodologie", exact=True)
                        dialog = self.page.locator("#writing-methodology-dialog")
                        if route != "study:task_detail" or tache != 1:
                            expect(trigger).to_have_count(0)
                            expect(dialog).to_have_count(0)
                            continue
                        expect(dialog).to_be_hidden()
                        trigger.focus()
                        trigger.press("Enter")
                        expect(dialog).to_be_visible()
                        self.assertTrue(dialog.evaluate("element => element.matches(':modal')"))
                        expect(dialog).to_have_attribute("data-writing-methodology", str(tache))
                        expect(dialog.locator(".methodology-dialog__lead")).to_contain_text("60–120")
                        self.assert_writing_methodology_layout()
                        close = dialog.get_by_role("button", name="Fermer la méthodologie")
                        body = dialog.locator(".methodology-dialog__body")
                        expect(close).to_be_focused()
                        self.page.keyboard.press("Tab")
                        expect(body).to_be_focused()
                        background_scroll = self.page.evaluate("window.scrollY")
                        body.press("End")
                        self.page.wait_for_function(
                            "() => document.querySelector('.methodology-dialog__body').scrollTop > 0"
                        )
                        self.assertEqual(self.page.evaluate("window.scrollY"), background_scroll)
                        self.page.keyboard.press("Tab")
                        # Native dialogs allow browser chrome in the tab cycle, not background controls.
                        if not self.page.evaluate("document.hasFocus()"):
                            self.page.keyboard.press("Tab")
                        expect(close).to_be_focused()
                        close.press("Escape")
                        expect(dialog).to_be_hidden()
                        expect(trigger).to_be_focused()
                        trigger.click()
                        close.click()
                        expect(dialog).to_be_hidden()
                        expect(trigger).to_be_focused()
                        trigger.click()
                        self.page.mouse.click(2, 2)
                        expect(dialog).to_be_hidden()
                        expect(trigger).to_be_focused()
                        self.assertEqual(self.page.url, url)
                        self.assertEqual(len(self.context.pages), 1)

    def test_oral_directory_deep_links_and_deduplication_keep_navigation_and_progress(self):
        prompt = self.first.response.prompts.get(is_canonical=True)
        alias = Prompt.objects.create(
            content_key="test:oral-directory-alias",
            response=prompt.response,
            theme=self.theme,
            family=prompt.family,
            number=prompt.number + 100,
            text="Formulation réservée à cette recherche",
        )
        directory = reverse("study:task_browse", args=["eo", "tache-3"])
        family_path = f"{directory}#theme-{self.theme.slug}-family-{prompt.family.slug}"
        self.page.evaluate("localStorage.setItem('collectionViewMode', 'table')")
        self.page.goto(self.live_server_url + response_detail_url(self.first.response))
        self.page.locator(f'.detail-head a[href="{family_path}"]').click()
        self.page.wait_for_url(self.live_server_url + family_path)
        theme = self.page.locator(f"#theme-{self.theme.slug}")
        family = theme.locator("[data-subject-family-group]").first
        self.assertTrue(theme.evaluate("element => element.open"))
        expect(family.locator("th[scope='rowgroup']")).to_be_visible()
        expect(self.page.get_by_text("Voir cette famille dans tous les thèmes")).to_have_count(0)
        toggle = self.page.get_by_role("button", name="Dédupliquer", exact=True)
        expect(toggle).to_have_attribute("aria-pressed", "true")
        with self.page.expect_navigation():
            toggle.click()
        expect(toggle).to_have_attribute("aria-pressed", "false")
        expect(self.page.locator("[data-subject-collection-row]")).to_have_count(3)
        with self.page.expect_navigation():
            toggle.click()
        self.assertIn("deduplicate=1", self.page.url)
        expect(self.page.locator("[data-subject-collection-row]")).to_have_count(2)
        theme.locator(":scope > summary").click()
        row = family.locator(f'[data-subject-progress-row="{prompt.response_id}"]')
        self.click_subject_marker(row.get_by_role("checkbox"))
        self.assertIn("deduplicate=1", self.page.url)
        expect(theme.locator(":scope > summary .progress-status")).to_have_text("1/2")
        search = self.page.locator("[data-subject-directory-search]")
        search.locator("input[name='q']").fill(alias.text)
        with self.page.expect_navigation():
            search.locator("button[type='submit']").click()
        self.assertIn("deduplicate=1", self.page.url)
        result = self.page.locator(f'[data-subject-progress-row="{prompt.response_id}"]')
        expect(result).to_have_count(1)
        expect(result.locator(".progress-status")).to_have_text("Terminé")
        expect(result.locator("a.subject-row-hit-area")).to_have_attribute(
            "href", reverse("study:response_detail", args=["eo", "tache-3", alias.pk])
        )
        for removed_path in (
            f"/expression/orale/tache-3/themes/{self.theme.slug}/",
            f"/expression/orale/tache-3/familles/{prompt.family.slug}/",
        ):
            response = self.page.goto(self.live_server_url + removed_path)
            self.assertEqual(response.status, 404)
            self.assertIsNone(response.request.redirected_from)
            self.assertEqual(self.page.url, self.live_server_url + removed_path)
        self.assert_no_horizontal_overflow()

    def test_removed_oral_practice_url_is_missing_and_navigation_has_three_tabs(self):
        former_url = "/expression/orale/tache-3/revision/"
        directory = reverse("study:task_browse", args=["eo", "tache-3"])
        response = self.page.goto(self.live_server_url + former_url)
        self.assertEqual(response.status, 404)
        self.assertIsNone(response.request.redirected_from)
        self.assertEqual(self.page.url, self.live_server_url + former_url)
        self.page.goto(self.live_server_url + directory)
        self.assertEqual(self.page.url, self.live_server_url + directory)
        expect(self.page.get_by_role("heading", name="Sujets & réponses")).to_be_visible()
        nav = self.page.locator(".task-nav--eo-t3")
        self.assertEqual(
            [label.strip() for label in nav.locator("a").all_text_contents()],
            ["Vue d'ensemble", "Sujets", "Simulation"],
        )
        expect(self.page.locator(f'a[href="{former_url}"]')).to_have_count(0)
        header = self.page.locator(".directory-header")
        for width in (320, 390, 1183):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assertEqual(
                nav.locator("a").evaluate_all(
                    "links => new Set(links.map(link => Math.round(link.getBoundingClientRect().top))).size"
                ),
                1,
            )
            if width == 1183:
                title = header.get_by_role("heading", level=1).bounding_box()
                metrics = header.locator("dl").bounding_box()
                self.assertAlmostEqual(
                    title["y"] + title["height"] / 2, metrics["y"] + metrics["height"] / 2,
                    delta=1,
                )
            self.assert_no_horizontal_overflow()

    def test_subject_retry_is_red_and_shared_by_directory_detail_and_simulation(self):
        self.theme.delete()
        call_command("import_content", stdout=StringIO())
        provision_user_study_data(self.user)
        self.page.evaluate("localStorage.setItem('collectionViewMode', 'table')")
        for part, tache in (("eo", 3), ("ee", 3), ("eo", 2), ("ee", 1), ("ee", 2)):
            with self.subTest(part=part, tache=tache):
                directory_url = self.live_server_url + reverse(
                    "study:task_browse", args=[part, f"tache-{tache}"],
                )
                picker_url = self.live_server_url + reverse(
                    f"study:ee{tache}_subject_picker" if part == "ee" else f"study:eo{tache}_topic_picker",
                )
                self.page.goto(picker_url)
                publications = self.page.locator("[data-subject-retry-key]:not([data-subject-retry-key^='training:'])")
                key = publications.first.get_attribute("data-subject-retry-key")
                self.page.goto(directory_url)
                forms = self.page.locator(f'[data-subject-retry-key="{key}"]')
                form = forms.first
                form.evaluate("""form => {
                    for (let parent = form.parentElement; parent; parent = parent.parentElement) {
                        if (parent.tagName === "DETAILS") parent.open = true;
                    }
                }""")
                row = form.locator("xpath=ancestor::tr")
                detail_path = row.locator("a.subject-table-row-link").get_attribute("href")
                expect(row.locator(".prompt-copy-button")).to_have_count(0)
                status = row.locator(".progress-status").text_content()
                self.click_subject_marker(form.get_by_role("button"))
                expect(form.locator("button")).to_have_attribute("aria-pressed", "true")
                self.assertEqual(forms.locator('[aria-pressed="true"]').count(), forms.count())
                self.assertEqual(row.locator(".progress-status").text_content(), status)
                self.assertEqual(self.page.url, directory_url)
                self.assertEqual(len(self.context.pages), 1)
                expect(form.locator("button")).to_have_css("color", "rgb(213, 31, 53)")
                self.assertEqual(
                    form.locator("button").evaluate(
                        "button => getComputedStyle(button).getPropertyValue('--bookmark-fill').trim()"
                    ),
                    "currentColor",
                )
                self.page.goto(picker_url + "?etat=retry")
                expect(forms.get_by_role("button")).to_have_attribute("aria-pressed", "true")
                expect(forms.locator('[data-icon="bookmark"]')).to_be_visible()
                self.click_subject_marker(forms.get_by_role("button"))
                expect(forms).to_have_count(0)
                self.page.goto(directory_url + "?etat=retry")
                expect(forms).to_have_count(0)
                self.page.goto(self.live_server_url + detail_path)
                button = forms.get_by_role("button")
                expect(button).to_have_count(1)
                expect(button).to_have_attribute("aria-pressed", "false")
                target_type, target_id = key.split(":")
                self.assertFalse(SubjectRetry.objects.filter(
                    user=self.user, **{
                        "response_id" if target_type == "response" else "sujet_id": target_id,
                    },
                ).exists())
                for width in (320, 390, 1183):
                    self.page.set_viewport_size({"width": width, "height": 844})
                    self.assert_no_horizontal_overflow()
                self.page.set_viewport_size({"width": 390, "height": 844})
                button.focus()
                button.press("Space")
                expect(button).to_have_attribute("aria-pressed", "true")
                expect(button).to_be_enabled()
                expect(button).to_be_focused()
                self.page.goto(directory_url + "?etat=retry")
                expect(forms.get_by_role("button")).to_have_attribute("aria-pressed", "true")

    def test_equivalent_retry_buttons_share_pending_and_recover_from_server_errors(self):
        prompt = self.first.response.prompts.get(is_canonical=True)
        Prompt.objects.create(
            content_key="test:duplicate-retry", response=prompt.response,
            theme=self.theme, family=prompt.family, number=999,
            text="Autre formulation du même sujet.",
        )
        self.page.evaluate("localStorage.setItem('collectionViewMode', 'table')")
        url = self.live_server_url + reverse(
            "study:task_browse", args=["eo", "tache-3"],
        ) + "?deduplicate=0"
        self.page.goto(url)
        forms = self.page.locator(
            f'[data-subject-retry-key="response:{prompt.response_id}"]'
        )
        expect(forms).to_have_count(2)
        forms.first.evaluate("""form => {
            for (let parent = form.parentElement; parent; parent = parent.parentElement) {
                if (parent.tagName === "DETAILS") parent.open = true;
            }
        }""")
        requests = []
        pattern = "**" + forms.first.get_attribute("action")
        self.page.route(pattern, lambda route: requests.append(route))
        button = forms.first.locator("button")
        button.click()
        expect(forms.locator("button:disabled")).to_have_count(2)
        forms.last.evaluate("form => form.requestSubmit()")
        self.assertEqual(len(requests), 1)
        requests.pop().fulfill(status=403, json={"error": "Modification refusée."})
        toast = self.page.locator("[data-subject-progress-toast]")
        expect(toast).to_have_text("Modification refusée.")
        expect(forms.locator("button:disabled")).to_have_count(0)
        expect(button).to_be_focused()
        for payload in ("not-json", "{}"):
            button.click()
            requests.pop().fulfill(status=200, body=payload, content_type="application/json")
            expect(toast).to_have_text("La réponse du serveur est inattendue.")
            expect(forms.locator('[aria-pressed="true"]')).to_have_count(0)
            expect(forms.locator("[aria-busy]")).to_have_count(0)
        button.click()
        requests.pop().fulfill(status=200, json={
            "key": f"response:{prompt.response_id}", "retry": True,
        })
        expect(forms.locator('[aria-pressed="true"]')).to_have_count(2)
        expect(forms.locator('input[name="retry"][value="0"]')).to_have_count(2)
        expect(toast).to_be_hidden()
        self.assertEqual(self.page.url, url)
        self.assertEqual(len(self.context.pages), 1)
        self.page.unroute(pattern)

    def test_subject_completion_shares_pending_errors_and_writing_events(self):
        self.theme.delete()
        call_command("import_content", stdout=StringIO())
        provision_user_study_data(self.user)
        for part, tache, prefix, id_attribute, id_field, progress_field in (
            ("eo", 2, "subject", "data-subject-response-id", "response_id", "subject"),
            ("ee", 1, "writing-sujet", "data-writing-sujet-id", "sujet_id", "sujet"),
        ):
            with self.subTest(part=part):
                url = self.live_server_url + reverse(
                    "study:task_browse", args=[part, f"tache-{tache}"]
                ) + "?deduplicate=0"
                self.page.goto(url)
                form_selector = f"[data-{prefix}-completion-form]"
                subject_id = self.page.locator(form_selector).evaluate_all(
                    """
                    (forms, attribute) => forms.map(form => form.getAttribute(attribute))
                      .find((id, index, ids) => ids.indexOf(id) !== index)
                    """,
                    id_attribute,
                )
                self.assertIsNotNone(subject_id)
                forms = self.page.locator(
                    f'{form_selector}[{id_attribute}="{subject_id}"]'
                )
                group = forms.first.locator("xpath=ancestor::details[1]")
                if not group.evaluate("element => element.open"):
                    group.locator(":scope > summary").click()
                requests = []
                route_pattern = "**" + forms.first.get_attribute("action")
                self.page.route(route_pattern, lambda route: requests.append(route))
                forms.first.locator("button").click()
                self.page.wait_for_function(
                    """
                    selector => Array.from(document.querySelectorAll(selector))
                      .every(form => form.dataset.pending === "true"
                        && form.querySelector("button").disabled
                        && form.querySelector("button").getAttribute("aria-busy") === "true")
                    """,
                    arg=f'{form_selector}[{id_attribute}="{subject_id}"]',
                )
                forms.last.evaluate("form => form.requestSubmit()")
                self.assertEqual(len(requests), 1)
                requests.pop().fulfill(status=403, json={"error": "Progression refusée."})
                toast = self.page.locator("[data-subject-progress-toast]")
                expect(toast).to_have_text("Progression refusée.")
                self.assertEqual(forms.locator("button:disabled").count(), 0)
                self.assertEqual(forms.locator('[aria-checked="true"]').count(), 0)

                forms.first.locator("button").click()
                requests.pop().fulfill(status=200, body="not-json", content_type="text/html")
                expect(toast).to_have_text("La réponse du serveur est inattendue.")
                self.assertEqual(forms.locator("[aria-busy]").count(), 0)

                forms.first.locator("button").click()
                payload = {
                    id_field: int(subject_id),
                    "completed": True,
                    progress_field: {"status": "done", "label": "Terminé"},
                }
                requests.pop().fulfill(status=200, json=payload)
                expect(forms.locator("[aria-busy]")).to_have_count(0)
                expect(forms.first.locator("button")).to_have_attribute("aria-checked", "true")
                self.assertEqual(forms.locator('[aria-checked="true"]').count(), forms.count())
                self.assertEqual(forms.locator('input[name="completed"][value="0"]').count(), forms.count())
                self.assertFalse(toast.is_visible())
                self.assertEqual(self.page.url, url)
                self.assertEqual(len(self.context.pages), 1)
                if part == "ee":
                    payload["completed"] = False
                    payload[progress_field] = {"status": "active", "label": "En cours"}
                    self.page.evaluate(
                        """detail => document.dispatchEvent(new CustomEvent(
                          "heureux:writing-sujet-progress", { detail }))""",
                        payload,
                    )
                    self.assertEqual(forms.locator('[aria-checked="false"]').count(), forms.count())
                    progress_rows = self.page.locator(
                        f'[data-{prefix}-progress-row="{subject_id}"].is-status-active'
                    )
                    self.assertEqual(progress_rows.count(), forms.count())
                self.page.unroute(route_pattern)

    def test_subject_markers_save_independently_across_oral_and_written_directories(self):
        self.theme.delete()
        call_command("import_content", stdout=StringIO())
        provision_user_study_data(self.user)
        errors = []
        self.page.on("pageerror", lambda error: errors.append(str(error)))
        for part, tache in (("eo", 2), ("eo", 3), ("ee", 1), ("ee", 2), ("ee", 3)):
            with self.subTest(part=part, tache=tache):
                url = self.live_server_url + reverse("study:task_browse", args=[part, f"tache-{tache}"])
                selection = url + "?deduplicate=0&tri=reprendre"
                self.page.goto(selection)
                rows = self.page.locator("[data-subject-collection-row]")
                keys = rows.locator("[data-subject-retry-key]").evaluate_all(
                    "forms => forms.map(form => form.dataset.subjectRetryKey)"
                )
                shared = next(key for key in keys if keys.count(key) > 1)
                other = next(key for key in keys if key != shared)
                shared_rows = rows.filter(has=self.page.locator(f'[data-subject-retry-key="{shared}"]'))
                other_rows = rows.filter(has=self.page.locator(f'[data-subject-retry-key="{other}"]'))
                check = shared_rows.first.get_by_role("checkbox")
                retry = shared_rows.first.locator("[data-subject-retry-key] button")
                second = other_rows.first.get_by_role("checkbox")
                total = self.page.locator("[data-collection-progress-value]")
                denominator = total.inner_text().split("/")[1]
                requests = []
                paths = [button.evaluate("button => button.form.action") for button in (check, retry, second)]
                pattern = re.compile("^(?:" + "|".join(map(re.escape, paths)) + ")$")
                self.page.route(pattern, lambda route: requests.append(route))
                self.page.evaluate("window.sameSubjectDocument = true")
                check.click()
                retry.click()
                second.click()
                expect(check).to_be_checked()
                expect(retry).to_have_attribute("aria-pressed", "true")
                expect(second).to_be_checked()
                self.assertEqual(len(requests), 3)
                requests[1].continue_()
                expect(retry).to_be_enabled()
                expect(retry).not_to_be_focused()
                requests[2].fulfill(status=503, json={"error": "Réessayez."})
                expect(second).not_to_be_checked()
                expect(second).to_be_focused()
                requests[0].continue_()
                expect(check).to_be_enabled()
                expect(second).to_be_focused()
                self.page.unroute(pattern)
                completed = 1 if part == "eo" else keys.count(shared)
                expect(total).to_have_text(f"{completed}/{denominator}")
                expect(shared_rows.locator('[aria-checked="true"]')).to_have_count(keys.count(shared))
                expect(shared_rows.locator('[data-subject-retry-key] button[aria-pressed="true"]')).to_have_count(keys.count(shared))
                # En cours d’abord moves each completed publication to the end of its own group.
                self.assertTrue(shared_rows.evaluate_all("""rows => rows.every(row => {
                    const body = row.parentElement;
                    return rows.includes(body.lastElementChild) &&
                      (!body.hasAttribute("data-subject-family-group") ||
                       body.firstElementChild.matches(".subject-subheading"));
                })"""))
                self.assertTrue(self.page.evaluate("window.sameSubjectDocument === true"))
                self.assertEqual(self.page.url, selection)
                self.page.reload()
                expect(total).to_have_text(f"{completed}/{denominator}")
                expect(second).not_to_be_checked()
                # Unchecking completion leaves the retry markers intact.
                self.page.goto(url + "?deduplicate=0&etat=done")
                expect(rows).to_have_count(keys.count(shared))
                self.click_subject_marker(check)
                expect(rows).to_have_count(0)
                expect(total).to_have_text(f"0/{denominator}")
                self.page.goto(url + "?deduplicate=0&etat=retry")
                expect(rows).to_have_count(keys.count(shared))
                self.click_subject_marker(retry)
                expect(rows).to_have_count(0)
                expect(self.page.locator("[data-subject-result-count]")).to_have_text("Aucun sujet à refaire ne correspond à ces filtres.")
                self.page.reload()
                expect(rows).to_have_count(0)
        self.assertEqual(errors, [])

    def test_ee_tache_three_theme_directory_is_collapsible_and_responsive(self):
        _months, task = self._import_ee_tache_three_content()
        themes = content.load_ee_subject_themes(3)[0]
        overview_url = reverse(
            "study:task_detail",
            args=[task.part.slug, task.slug],
        )
        subjects_url = reverse(
            "study:task_browse",
            args=[task.part.slug, task.slug],
        )
        self.page.goto(self.live_server_url + overview_url)

        self.assertEqual(
            self.page.locator(
                "[data-task-choice]"
            ).count(),
            2,
        )
        self.assertEqual(
            self.page.locator("[data-collection-view-toggle]").count(),
            0,
        )

        self.page.goto(
            self.live_server_url + reverse("study:ee_formulations")
        )
        expect(self.page.locator('[data-formulation-table="themes"] [data-formulation-subdivision]')).to_have_count(len(themes))
        self.assert_no_horizontal_overflow()
        self.assert_ee3_subject_directory(subjects_url, themes)


    def open_vocabulary_lots(self, expected_count):
        disclosure = self.page.locator("[data-review-batches]")
        lots = disclosure.locator(".batch-card")
        expect(disclosure).not_to_have_attribute("open", "")
        expect(lots).to_have_count(expected_count)
        expect(lots.first).not_to_be_visible()
        disclosure.locator("summary").click()
        expect(lots.first).to_be_visible()
        expect(lots.locator(".batch-card__status, strong")).to_have_count(0)
        return lots

    def test_ee3_formulation_tables_are_native_and_do_not_start_srs(self):
        self._import_ee_tache_three_content()
        self.page.set_viewport_size({"width": 1292, "height": 844})
        self.page.goto(self.live_server_url + reverse(
            "study:ee_formulations",
        ))
        table_section = self.page.locator('[data-formulation-table="functions"]')
        categories = table_section.locator("[data-formulation-subdivision]")
        expect(table_section).to_be_visible()
        expect(categories).to_have_count(10)
        expect(categories.first).to_be_visible()
        expect(table_section.locator("summary")).to_have_count(10)
        categories.first.locator("summary").click()
        topics = categories.first.locator("[data-formulation-topic-row] a")
        expect(topics).to_have_count(4)
        expect(topics.first).to_have_attribute("lang", "en")
        expect(topics.first).to_have_text("Balance two aims in a title")
        for width in (1292, 1100, 1099, 900, 640, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
        sessions_before = ReviewSession.objects.filter(user=self.user).count()
        reviews_before = ReviewLog.objects.filter(user=self.user).count()
        self.assert_opens_new_tab(
            topics.first.click,
            urlsplit(topics.first.get_attribute("href")).path,
        )
        expect(self.page.locator(".formulation-list")).to_have_count(0)
        self.page.goto(self.live_server_url + reverse(
            "study:ee_formulation_function", args=["titres"],
        ))
        expect(self.page.get_by_role("link", name="Pratiquer cette subdivision")).to_have_count(0)
        first_lesson = self.page.locator(".formulation-list > li").first
        first_lesson.locator("summary").click()
        expect(first_lesson.locator("blockquote").first).to_be_visible()
        expect(self.page.locator("[data-flashcard-controls]")).to_have_count(0)
        self.assertEqual(ReviewSession.objects.filter(user=self.user).count(), sessions_before)
        self.assertEqual(ReviewLog.objects.filter(user=self.user).count(), reviews_before)

    def test_ee3_formulation_learning_works_without_javascript(self):
        self._import_ee_tache_three_content()
        context = self.browser.new_context(java_script_enabled=False, viewport={"width": 390, "height": 844})
        try:
            context.add_cookies(self.context.cookies())
            page = context.new_page()
            page.goto(
                self.live_server_url + reverse("study:ee_formulations")
            )
            expect(page.locator("[data-formulation-subdivision]")).to_have_count(21)
            subdivision = page.locator("[data-formulation-subdivision]").first
            subdivision.locator("summary").click()
            with context.expect_page() as popup:
                subdivision.locator(
                    "[data-formulation-topic-row] a"
                ).first.click()
            page = popup.value
            page.wait_for_load_state()
            expect(page.locator(".formulation-entry-lesson")).to_be_visible()
            expect(page.locator(".formulation-entry-focus__text")).to_be_visible()
            teaching = page.locator(".formulation-teaching")
            expect(teaching.get_by_text("Structure and grammar", exact=True)).to_be_visible()
            expect(teaching.locator('dd[lang="en"]', has_text="the verb's base form")).to_be_visible()
            expect(teaching.locator('blockquote[lang="fr"]').first).to_be_visible()
            learned = page.locator("[data-formulation-progress-button]")
            learned.click()
            expect(learned).to_have_attribute("aria-checked", "true")
            self.assertIn("#formulation-", page.url)
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        finally:
            context.close()

    def test_ee3_reference_examples_blur_french_and_english_independently(self):
        self._import_ee_tache_three_content()
        self.page.goto(self.live_server_url + reverse(
            "study:ee_formulation_function", args=["titres"],
        ))
        row = self.page.locator(".formulation-row").first
        row.locator("details > summary").click()
        controls = row.locator(".formulation-reference-recall")
        french_button = controls.get_by_role("button", name="Flouter le français", exact=True)
        english_button = controls.get_by_role("button", name="Flouter l’anglais", exact=True)
        french_cell = row.locator('[data-recall-cell="french"]').first
        english_cell = row.locator('[data-recall-cell="english"]').first
        french_content = french_cell.locator("[data-recall-content]")
        english_content = english_cell.locator("[data-recall-content]")

        expect(controls).to_be_visible()
        expect(controls.get_by_role("button")).to_have_text(["AN", "FR"])
        expect(french_button).to_have_attribute("aria-pressed", "false")
        expect(english_button).to_have_attribute("aria-pressed", "false")

        for width in (320, 1280):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
            for button in (english_button, french_button):
                box = button.bounding_box()
                self.assertGreaterEqual(box["height"], 24)
                self.assertLessEqual(box["height"], 30)
                self.assertGreaterEqual(box["width"], 24)
                self.assertLessEqual(box["width"], 34)

        for theme in ("light", "dark"):
            self.page.locator("html").evaluate(
                "(element, theme) => { element.dataset.theme = theme; }",
                theme,
            )
            for button, channel in ((english_button, 0), (french_button, 2)):
                color = button.evaluate("button => getComputedStyle(button).color")
                channels = [int(value) for value in re.findall(r"\d+", color)[:3]]
                self.assertEqual(channels[channel], max(channels))
                self.assertGreater(channels[channel] - min(channels), 35)

        french_button.press("Space")
        expect(french_button).to_have_attribute("aria-pressed", "true")
        expect(french_button).to_have_css("outline-style", "solid")
        self.assertNotEqual(
            french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        self.assertEqual(
            english_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        french_cell.click()
        self.assertEqual(
            french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )

        english_button.click()
        expect(french_button).to_have_attribute("aria-pressed", "false")
        expect(english_button).to_have_attribute("aria-pressed", "true")
        self.assertEqual(
            french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        self.assertNotEqual(
            english_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        english_cell.focus()
        self.page.keyboard.press("Space")
        self.assertEqual(
            english_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        self.page.set_viewport_size({"width": 320, "height": 844})
        expect(controls).to_be_visible()
        self.assert_no_horizontal_overflow()

    def assert_ee3_subject_directory(self, subjects_url, themes):
        self.page.goto(self.live_server_url + subjects_url)
        self.page.get_by_role("button", name="Tableau").click()

        self.assertEqual(
            self.page.locator("html").get_attribute(
                "data-collection-view-mode"
            ),
            "table",
        )
        self.assertEqual(
            self.page.locator("[data-t1-table-theme]").count(),
            len(themes),
        )
        self.assertEqual(
            self.page.locator(
                "[data-subject-collection] [data-ee-tache-three-subject-row]:visible"
            ).count(),
            0,
        )
        self.assertEqual(
            self.page.get_by_text("Par famille de sujets").count(),
            0,
        )
        first_theme = self.page.locator("[data-t1-table-theme]").first
        first_theme.locator("summary").click()
        self.assertEqual(
            first_theme.get_attribute("open"),
            "",
        )
        self.assertGreater(
            first_theme.locator(
                "[data-ee-tache-three-subject-row]:visible"
            ).count(),
            0,
        )
        first_table = first_theme.locator("[data-nested-sort-table]")
        first_rows = first_table.locator("[data-nested-sort-row]")
        original_titles = first_rows.locator(
            ".subject-table-row-link"
        ).all_inner_texts()
        subject_sort = first_table.locator(
            '[data-nested-table-sort="subject"]'
        )
        subject_sort.click()
        expected_titles = self.page.evaluate(
            """
            values => values.slice().sort(
              new Intl.Collator("fr", {
                sensitivity: "base",
                numeric: true,
              }).compare
            )
            """,
            original_titles,
        )
        self.assertEqual(
            first_rows.locator(".subject-table-row-link").all_inner_texts(),
            expected_titles,
        )
        self.assertEqual(
            subject_sort.locator("xpath=..").get_attribute("aria-sort"),
            "ascending",
        )
        self.assert_no_horizontal_overflow()

        for width in (320, 390, 1024):
            with self.subTest(width=width):
                self.page.set_viewport_size(
                    {"width": width, "height": 844}
                )
                self.assert_written_subject_actions(first_rows.first)
                self.assert_no_horizontal_overflow()
                if width == 390:
                    nav_rows = self.page.locator(
                        ".task-nav--ee-t3 a"
                    ).evaluate_all(
                        "links => new Set("
                        "links.map(link => Math.round("
                        "link.getBoundingClientRect().top"
                        "))).size"
                    )
                    self.assertEqual(nav_rows, 1)

        self.page.get_by_role("button", name="Cartes").click()
        self.assertEqual(
            self.page.locator("html").get_attribute(
                "data-collection-view-mode"
            ),
            "cards",
        )
        if first_theme.get_attribute("open") is None:
            first_theme.locator("summary").click()
        self.assert_written_subject_actions(first_rows.first)
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 1024, "height": 844})
        self.page.get_by_role("button", name="Tableau").click()
        first_theme = self.page.locator("[data-t1-table-theme]").first
        if first_theme.get_attribute("open") is None:
            first_theme.locator("summary").click()
        first_row = first_theme.locator(
            "[data-ee-tache-three-subject-row]:visible"
        ).first
        completion = first_row.locator(
            "[data-subject-completion-form] button"
        )
        response_id = first_row.get_attribute("data-subject-progress-row")
        progress_buttons = self.page.locator(
            f'[data-subject-progress-row="{response_id}"] '
            "[data-subject-completion-form] button"
        )
        expected_checked = progress_buttons.count()
        self.assertTrue(
            completion.evaluate(
                """
                button => Boolean(button.form.querySelector(
                  "input[name='csrfmiddlewaretoken']"
                ))
                """
            )
        )
        with self.page.expect_response(
            lambda response: "/progression/" in response.url
        ) as completion_response:
            completion.click()
        self.assertTrue(completion_response.value.ok)
        self.page.wait_for_function(
            """
            expected => document.querySelectorAll(
              '[data-subject-completion-form] '
              + 'button[aria-checked="true"]'
            ).length === expected
            """,
            arg=expected_checked,
        )
        self.assertEqual(self.page.url, self.live_server_url + subjects_url)
        self.assertEqual(
            self.page.locator(
                '[data-subject-completion-form] '
                'button[aria-checked="true"]'
            ).count(),
            expected_checked,
        )

        first_theme = self.page.locator("[data-t1-table-theme]").first
        if first_theme.get_attribute("open") is None:
            first_theme.locator("summary").click()
        first_row = first_theme.locator(
            "[data-ee-tache-three-subject-row]:visible"
        ).first
        subject_link = first_row.locator(".subject-table-row-link")
        detail_path = subject_link.get_attribute("href")
        self.assert_opens_in_current_tab(subject_link.click, detail_path)

    def test_ee2_formulations_put_useful_vocabulary_first_on_mobile(self):
        task = self._import_ee_writing_content()[2]
        overview = reverse("study:task_detail", args=[task.part.slug, task.slug])
        self.page.set_viewport_size({"width": 1280, "height": 844})
        self.page.goto(self.live_server_url + overview)
        self.page.locator('[data-task-choice="formulations"]').click()
        expect(self.page.get_by_role("heading", name="Fonctions d’écriture")).to_be_visible()
        topics = self.page.locator('[data-formulation-category="objet-titre"]')
        topics.locator("summary").click()
        self.assertIn("Objet :", topics.inner_text())
        self.assertIn("Blog or article", topics.inner_text())
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 320, "height": 844})
        themes = self.page.locator('[data-formulation-table="themes"] [data-formulation-subdivision]')
        expect(themes).to_have_count(3)
        for theme in themes.all():
            theme.locator("summary").click()
            expect(theme.locator("tbody tr").first.get_by_role("link")).to_have_text("Vocabulaire utile")
        self.assert_no_horizontal_overflow()

        vocabulary = themes.last.get_by_role("link", name="Vocabulaire utile")
        self.page = self.open_new_tab(vocabulary.click)
        expect(self.page.get_by_role("heading", name="Vocabulaire utile : Travail & vie professionnelle")).to_be_visible()
        self.assert_no_horizontal_overflow()
        row = self.page.locator("[data-formulation-language-row]").first
        usage = row.locator("td").nth(2)
        expect(usage).to_have_attribute("lang", "en")
        usage_cell = usage.locator("[data-recall-cell]")
        usage_text = usage_cell.locator("[data-recall-content]")
        french_text = row.locator('strong [data-recall-content]')
        meaning_cell = row.locator('[data-recall-cell="english"]')
        meaning_text = meaning_cell.locator("[data-recall-content]")
        controls = self.page.locator("[data-formulation-language-recall]")

        controls.locator('[data-recall-column="french"]').click()
        expect(usage_text).to_have_css("filter", "blur(5px)")
        expect(french_text).to_have_css("filter", "blur(5px)")
        expect(meaning_text).to_have_css("filter", "none")
        usage_cell.press("Enter")
        expect(usage_text).to_have_css("filter", "none")
        expect(french_text).to_have_css("filter", "none")

        controls.locator('[data-recall-column="english"]').click()
        expect(usage_text).to_have_css("filter", "blur(5px)")
        expect(meaning_text).to_have_css("filter", "blur(5px)")
        expect(french_text).to_have_css("filter", "none")
        meaning_cell.click()
        expect(usage_text).to_have_css("filter", "none")
        expect(meaning_text).to_have_css("filter", "none")

        completed = row.get_by_role("checkbox")
        completed.click()
        expect(completed).to_have_attribute("aria-checked", "true")
        self.page.reload()
        expect(completed).to_have_attribute("aria-checked", "true")
        row.get_by_role("link", name="Réponse").first.click()
        self.assertIn("/expression/ecrite/tache-2/", self.page.url)
        expect(self.page.get_by_role("button", name="Copier le sujet")).to_be_visible()

    def test_ee_writing_tables_reuse_scoped_sorting_on_mobile(self):
        tasks = self._import_ee_writing_content()
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {
                writeText: text => {
                  window.__eePracticePromptCopied = text;
                  return Promise.resolve();
                },
              },
            });
            """
        )

        for tache, task in tasks.items():
            with self.subTest(tache=tache):
                overview_url = reverse(
                    "study:task_detail",
                    args=[task.part.slug, task.slug],
                )
                subjects_url = reverse(
                    "study:task_browse",
                    args=[task.part.slug, task.slug],
                )
                self.page.set_viewport_size(
                    {"width": 1183, "height": 844}
                )
                self.page.goto(self.live_server_url + overview_url)
                prompt = self.page.get_by_role("button", name="Copy AI Practice Prompt")
                if tache == 1:
                    prompt.click()
                    self.page.wait_for_function(
                        "expected => window.__eePracticePromptCopied === expected",
                        arg=content.load_ee_ai_examiner_prompt(tache),
                    )
                    self.page.goto(self.live_server_url + reverse("study:ee_tache_one_formulations"))
                    expect(
                        self.page.locator(
                            '[data-formulation-table="themes"] '
                            "[data-formulation-subdivision]"
                        )
                    ).to_have_count(11)
                else:
                    expect(prompt).to_have_count(0)
                self.assert_no_horizontal_overflow()
                self.page.goto(self.live_server_url + subjects_url)
                if (
                    self.page.locator("html").get_attribute(
                        "data-collection-view-mode"
                    )
                    != "table"
                ):
                    self.page.get_by_role("button", name="Tableau").click()

                groups = self.page.locator("[data-t1-table-theme]")
                self.assertEqual(groups.count(), 11 if tache == 1 else 13)
                first_group = groups.first
                second_group = groups.nth(1)
                first_group.locator("summary").click()
                first_table = first_group.locator(
                    "[data-nested-sort-table]"
                )
                first_rows = first_table.locator("[data-nested-sort-row]")
                second_titles_before = second_group.locator(
                    "[data-nested-sort-row] .subject-table-row-link"
                ).all_inner_texts()
                original_titles = first_rows.locator(
                    ".subject-table-row-link"
                ).all_inner_texts()

                subject_sort = first_table.locator(
                    '[data-nested-table-sort="subject"]'
                )
                subject_sort.click()
                expected_titles = self.page.evaluate(
                    """
                    values => values.slice().sort(
                      new Intl.Collator("fr", {
                        sensitivity: "base",
                        numeric: true,
                      }).compare
                    )
                    """,
                    original_titles,
                )
                self.assertEqual(
                    first_rows.locator(
                        ".subject-table-row-link"
                    ).all_inner_texts(),
                    expected_titles,
                )
                self.assertEqual(
                    subject_sort.locator("xpath=..").get_attribute(
                        "aria-sort"
                    ),
                    "ascending",
                )

                first_rows.evaluate_all(
                    """
                    rows => rows.forEach(row => {
                      const status = row.querySelector(
                        "[data-writing-sujet-progress-status]"
                      );
                      status.classList.remove(
                        "progress-status--done",
                        "progress-status--active"
                      );
                      status.classList.add("progress-status--new");
                    })
                    """
                )
                progress_target = first_rows.last
                progress_target.evaluate(
                    """
                    row => {
                      row.dataset.sortTestTarget = "true";
                      const status = row.querySelector(
                        "[data-writing-sujet-progress-status]"
                      );
                      status.classList.remove("progress-status--new");
                      status.classList.add("progress-status--done");
                    }
                    """
                )
                progress_sort = first_table.locator(
                    '[data-nested-table-sort="progress"]'
                )
                progress_sort.click()
                self.assertEqual(
                    first_rows.first.get_attribute("data-sort-test-target"),
                    "true",
                )
                self.assertEqual(
                    progress_sort.locator("xpath=..").get_attribute(
                        "aria-sort"
                    ),
                    "descending",
                )
                self.assertEqual(
                    second_group.locator(
                        "[data-nested-sort-row] .subject-table-row-link"
                    ).all_inner_texts(),
                    second_titles_before,
                )

                self.page.set_viewport_size(
                    {"width": 320, "height": 700}
                )
                self.assertFalse(
                    first_group.locator(".t1-table-shell").evaluate(
                        "element => "
                        "element.scrollWidth > element.clientWidth"
                    )
                )
                self.assert_no_horizontal_overflow()

    def test_personalized_writing_rows_hide_redundant_tags_and_accent(self):
        tasks = self._import_ee_writing_content()
        for tache, task in tasks.items():
            canonical_slug = next(
                iter(content.ee_writing_canonical_slug_by_slug(tache).values())
            )
            sujet = task.writing_sujets.get(slug=canonical_slug)
            PersonalWritingResponse.objects.create(
                user=self.user, sujet=sujet, body="Viens déjeuner avec moi samedi.",
            )
            self.page.goto(
                self.live_server_url
                + reverse("study:task_browse", args=["ee", task.slug])
            )
            row = self.page.locator(
                f'[data-subject-collection-row][data-writing-sujet-progress-row="{sujet.pk}"].is-personalized'
            ).first
            group = row.locator(
                "xpath=ancestor::details[@data-t1-table-theme][1]"
            )
            expect(row).to_have_count(1)
            widths = (320, 640, 641, 1183) if tache == 1 else (390, 1183)
            for width in widths:
                self.page.set_viewport_size({"width": width, "height": 844})
                for mode in ("Cartes", "Tableau"):
                    self.page.get_by_role("button", name=mode, exact=True).click()
                    if not group.evaluate("element => element.open"):
                        group.locator("summary").click()
                    expect(row).to_be_visible()
                    expect(row.get_by_text("Personnalisé", exact=True)).to_have_count(0)
                    expect(
                        self.page.locator("[data-subject-collection-row]")
                        .get_by_text("publications liées")
                    ).to_have_count(0)
                    self.assertRegex(row.locator(".t1-table__subject-date").inner_text(), r"\b\d{4}\b")
                    if tache == 1:
                        self.assertRegex(row.locator(".t1-table__versions").inner_text(), r"\d+")
                        if mode == "Tableau":
                            headings = group.locator("thead th")
                            expect(headings.nth(1)).to_have_text("Versions")
                            expect(headings.nth(-2)).to_have_text("Actions")
                            expect(headings.nth(-2)).not_to_have_css("font-size", "0px")
                            expect(headings.last.locator('[data-nested-table-sort="progress"]')).to_be_visible()
                    else:
                        expect(row.locator(".t1-table__versions")).to_have_count(0)
                    self.assert_written_subject_actions(row)
                    expect(row.locator(".progress-status")).to_have_text("En cours")
                    expect(row).to_have_css("border-left-width", "0px")
                    expect(row).to_have_css("box-shadow", "none")
                    self.assert_no_horizontal_overflow()

    def test_writing_deduplication_preserves_first_publication_and_shared_progress(self):
        tasks = self._import_ee_writing_content()
        for tache, task in tasks.items():
            with self.subTest(tache=tache):
                mapping = content.ee_writing_canonical_slug_by_slug(tache)
                if tache == 1:
                    source = next(
                        sujet
                        for category in content.load_ee_writing_categories(1)
                        for sujet in category.sujets
                        if "Cédric" in sujet.prompt and "jardin" in sujet.prompt
                    )
                    canonical_slug = mapping[source.slug]
                else:
                    group = next(
                        group for group in content.load_ee_equivalent_groups(tache)
                        if len(group.members) > 1
                    )
                    canonical_slug = content.ee_writing_sujet_slug(group.canonical)
                sujet = task.writing_sujets.get(slug=canonical_slug)
                PersonalWritingResponse.objects.create(
                    user=self.user, sujet=sujet, body="Voici ma réponse.",
                )
                url = self.live_server_url + reverse(
                    "study:task_browse", args=["ee", task.slug],
                )
                self.page.goto(url)
                rows = self.page.locator(
                    f'[data-subject-collection-row]'
                    f'[data-writing-sujet-progress-row="{sujet.pk}"]'
                )
                toggle = self.page.get_by_role("button", name="Dédupliquer", exact=True)
                expect(toggle).to_have_attribute("aria-pressed", "true")
                expect(rows).to_have_count(1)
                with self.page.expect_navigation():
                    toggle.click()
                expect(toggle).to_have_attribute("aria-pressed", "false")
                publication_count = rows.count()
                self.assertGreater(publication_count, 1)
                first_href = rows.first.locator(
                    ".subject-table-row-link"
                ).get_attribute("href")
                self.assertEqual(parse_qs(urlsplit(first_href).query), {"deduplicate": ["0"]})
                first_href = urlsplit(first_href).path
                distinct = 63 if tache == 1 else 70
                for width in (390, 1183):
                    self.page.set_viewport_size({"width": width, "height": 844})
                    for mode in ("Cartes", "Tableau"):
                        self.page.get_by_role("button", name=mode, exact=True).click()
                        with self.page.expect_navigation():
                            toggle.click()
                        expect(toggle).to_have_attribute("aria-pressed", "true")
                        expect(rows).to_have_count(1)
                        expect(
                            self.page.locator("[data-subject-collection-row]")
                        ).to_have_count(distinct)
                        group = rows.locator(
                            "xpath=ancestor::details[@data-t1-table-theme][1]"
                        )
                        if not group.evaluate("element => element.open"):
                            group.locator("summary").click()
                        expect(rows).to_be_visible()
                        expect(rows.locator(".subject-table-row-link")).to_have_attribute(
                            "href", first_href,
                        )
                        expect(rows.locator(".progress-status")).to_have_text("En cours")
                        group_count = group.locator(
                            "[data-subject-collection-row]"
                        ).count()
                        expect(group.locator(".t1-theme__count")).to_have_text(
                            f"{group_count} sujet{'s' if group_count != 1 else ''}"
                        )
                        if tache == 1:
                            expect(rows.locator(".t1-table__subject-date")).to_have_text(
                                "Avril 2025",
                            )
                        if mode == "Tableau":
                            group.locator('[data-nested-table-sort="subject"]').click()
                            expect(rows).to_have_count(1)
                            expect(rows.locator(".subject-table-row-link")).to_have_attribute(
                                "href", first_href,
                            )
                        self.assert_no_horizontal_overflow()
                        with self.page.expect_navigation():
                            toggle.click()
                        expect(toggle).to_have_attribute("aria-pressed", "false")
                        expect(rows).to_have_count(publication_count)
                        expect(
                            self.page.locator("[data-subject-collection-row]")
                        ).to_have_count(138)

                with self.page.expect_navigation():
                    toggle.click()
                group = rows.locator(
                    "xpath=ancestor::details[@data-t1-table-theme][1]"
                )
                if not group.evaluate("element => element.open"):
                    group.locator("summary").click()
                self.click_subject_marker(rows.locator("[data-writing-sujet-completion-form] button"))
                expect(toggle).to_have_attribute("aria-pressed", "true")
                expect(rows).to_have_count(1)
                expect(rows.locator(".progress-status")).to_have_text("Terminé")
                with self.page.expect_navigation():
                    toggle.click()
                expect(rows.locator('button[aria-checked="true"]')).to_have_count(
                    publication_count,
                )
                with self.page.expect_navigation():
                    toggle.click()
                search = self.page.locator("[data-subject-directory-search]")
                search.get_by_role("searchbox").fill("vous")
                with self.page.expect_navigation():
                    search.get_by_role("button", name="Rechercher").click()
                expect(toggle).to_have_attribute("aria-pressed", "true")
                identifiers = self.page.locator(
                    "[data-writing-sujet-progress-row]"
                ).evaluate_all(
                    "rows => rows.map(row => row.dataset.writingSujetProgressRow)"
                )
                self.assertEqual(len(identifiers), 12)
                self.assertEqual(len(set(identifiers)), 12)
                with self.page.expect_navigation():
                    toggle.click()
                expect(toggle).to_have_attribute("aria-pressed", "false")
                expect(self.page.get_by_role("searchbox")).to_have_value("vous")
                with self.page.expect_navigation():
                    self.page.get_by_role("button", name="Chercher", exact=True).click()
                self.assertIn("deduplicate=0", self.page.url)
                expect(toggle).to_have_attribute("aria-pressed", "false")

    def test_writing_detail_counter_and_links_follow_deduplicated_selection(self):
        self._import_ee_writing_content()
        directory = reverse("study:task_browse", args=["ee", "tache-1"])
        for deduplicate, total in ((True, 9), (False, 20)):
            with self.subTest(deduplicate=deduplicate):
                self.page.goto(
                    self.live_server_url + directory + ("" if deduplicate else "?deduplicate=0")
                )
                group = self.page.locator("#theme-invitations")
                if not group.evaluate("element => element.open"):
                    group.locator("summary").click()
                links = group.locator(".subject-table-row-link")
                expect(links).to_have_count(total)
                expected_links = links.evaluate_all("links => links.map(link => link.getAttribute('href'))")
                self.assert_opens_in_current_tab(links.nth(5).click, expected_links[5])
                detail = self.page
                position = detail.locator(".prompt-nav__picker .custom-select__value").first
                previous_link = detail.locator('a[rel="prev"]').first
                next_link = detail.locator('a[rel="next"]').first
                expect(detail.locator(".prompt-nav--subject")).to_have_count(2)
                expect(position).to_have_text(f"Sujet 6 sur {total}")
                expect(previous_link).to_have_attribute("href", expected_links[4])
                expect(next_link).to_have_attribute("href", expected_links[6])
                next_link.click()
                expect(position).to_have_text(f"Sujet 7 sur {total}")
                previous_link.click()
                expect(position).to_have_text(f"Sujet 6 sur {total}")
                navigation = detail.locator(".prompt-nav--subject").first
                self.assertEqual(
                    navigation.locator("[data-subject-select]").evaluate(
                        "select => Array.from(select.options, option => option.value)",
                    ),
                    expected_links,
                )
                navigation.get_by_role(
                    "button", name="Choisir un sujet dans ce thème",
                ).click()
                navigation.get_by_role("option").nth(6).click()
                detail.wait_for_url(self.live_server_url + expected_links[6])
                expect(position).to_have_text(f"Sujet 7 sur {total}")
                detail.go_back()
                detail.wait_for_url(self.live_server_url + expected_links[5])
                expect(position).to_have_text(f"Sujet 6 sur {total}")
                detail.locator(".subject-page-back").click()
                expect(detail.get_by_role("button", name="Dédupliquer", exact=True)).to_have_attribute(
                    "aria-pressed", "true" if deduplicate else "false",
                )
                expect(detail.locator("#theme-invitations .subject-table-row-link")).to_have_count(total)

    def test_response_subject_directories_deduplicate_in_both_views(self):
        def directories():
            self.theme.delete()
            call_command("import_content", stdout=StringIO())
            provision_user_study_data(self.user)
            yield reverse("study:task_browse", args=["eo", "tache-3"])
            # Each importer replaces the active prompts; visit its task first.
            oral_task = self._import_eo_tache_two_content()
            yield reverse("study:task_browse", args=["eo", oral_task.slug])
            _months, written_task = self._import_ee_tache_three_content()
            yield reverse("study:task_browse", args=["ee", written_task.slug])
            theme = Prompt.objects.filter(
                theme__task=written_task, is_active=True,
            ).first().theme
            yield theme_detail_url(theme)

        for path in directories():
            with self.subTest(path=path):
                self.page.goto(self.live_server_url + path)
                rows = self.page.locator("[data-subject-progress-row]")
                toggle = self.page.get_by_role("button", name="Dédupliquer", exact=True)
                expect(toggle).to_have_attribute("aria-pressed", "true")
                default_identifiers = rows.evaluate_all(
                    "rows => rows.map(row => row.dataset.subjectProgressRow)"
                )
                self.assertEqual(len(default_identifiers), len(set(default_identifiers)))
                with self.page.expect_navigation():
                    toggle.click()
                expect(toggle).to_have_attribute("aria-pressed", "false")
                identifiers = rows.evaluate_all(
                    "rows => rows.map(row => row.dataset.subjectProgressRow)"
                )
                self.assertNotIn("None", identifiers)
                expected = list(dict.fromkeys(identifiers))
                self.assertEqual(default_identifiers, expected)
                if path == reverse("study:task_browse", args=["eo", "tache-3"]):
                    self.assertEqual(len(identifiers), 167)
                    self.assertEqual(len(expected), 131)
                with self.page.expect_navigation():
                    toggle.click()
                expect(toggle).to_have_attribute("aria-pressed", "true")
                self.assertEqual(
                    rows.evaluate_all(
                        "rows => rows.map(row => row.dataset.subjectProgressRow)"
                    ),
                    expected,
                )
                for width in (390, 1183):
                    self.page.set_viewport_size({"width": width, "height": 844})
                    for mode in ("Cartes", "Tableau"):
                        self.page.get_by_role("button", name=mode, exact=True).click()
                        expect(rows).to_have_count(len(expected))
                        self.assert_no_horizontal_overflow()
                with self.page.expect_navigation():
                    toggle.click()
                expect(toggle).to_have_attribute("aria-pressed", "false")
                expect(rows).to_have_count(len(identifiers))
                search = self.page.locator("[data-subject-directory-search]")
                if search.count():
                    search.get_by_role("searchbox").fill("vous")
                    with self.page.expect_navigation():
                        search.get_by_role("button", name="Rechercher").click()
                    self.assertIn("deduplicate=0", self.page.url)
                    expect(toggle).to_have_attribute("aria-pressed", "false")
                    with self.page.expect_navigation():
                        self.page.get_by_role("button", name="Chercher", exact=True).click()
                    self.assertIn("deduplicate=0", self.page.url)
                    expect(toggle).to_have_attribute("aria-pressed", "false")
                else:
                    with self.page.expect_navigation():
                        self.page.locator(".back-link a").click()
                    self.assertIn("deduplicate=0", self.page.url)
                    expect(toggle).to_have_attribute("aria-pressed", "false")

    def test_oral_current_response_has_no_version_panel_and_keeps_annotations(self):
        self._import_eo_tache_three_content()
        source = next(
            response for response in content.parse_responses()
            if len({prompt.model_content["body_hash"] for prompt in response.prompts}) > 1
        )
        prompt = Prompt.objects.select_related("theme__task__part", "response").get(
            content_key=source.prompts[-1].content_key,
        )
        url = prompt_detail_url(prompt)
        self.page.goto(self.live_server_url + url)
        expect(self.page.get_by_role("heading", name="Versions du sujet")).to_have_count(0)
        expect(self.page.get_by_role("link", name="Historique et versions conservées")).to_have_count(0)
        expect(self.page.locator('[data-prompt-copy-source="oral-response-copy"]')).to_have_count(0)
        expect(self.page.locator("#oral-response-copy")).to_have_count(0)
        self.assertNotIn("is-personalized", self.page.locator("body").get_attribute("class") or "")
        root = self.page.locator(".answer-columns[data-annotation-root]")
        expect(root).to_have_attribute("data-annotation-source-key", f"response:{prompt.content_key}:model")
        introduction = root.locator('[data-response-field="introduction"]')
        quote = introduction.text_content()
        self.save_current_prompt_highlight(introduction)
        self.page.reload()
        expect(introduction.locator("mark.user-highlight")).to_have_text(quote)
        PersonalResponse.objects.create(
            user=self.user, response=prompt.response,
            position="Changed beginning. " + quote,
        )
        self.page.goto(self.live_server_url + url)
        expect(self.page.locator("mark.user-highlight")).to_have_count(0)
        self.page.goto(
            self.live_server_url
            + reverse("study:task_notes", args=["eo", "tache-3"])
            + "?tab=highlights"
        )
        expect(self.page.get_by_text(quote, exact=True)).to_be_visible()

        task = self._import_eo_tache_two_content()
        single = next(group for group in content.parse_tache_two_responses() if len(group.prompts) == 1)
        prompt = Prompt.objects.select_related("theme__task__part").get(
            content_key=single.prompts[0].content_key, theme__task=task
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        expect(self.page.locator(".tache-two-question-section")).to_be_visible()
        expect(self.page.get_by_role("heading", name="Versions du sujet")).to_have_count(0)
        expect(self.page.get_by_role("link", name="Historique et versions conservées")).to_have_count(0)
        expect(self.page.locator('[data-prompt-copy-source="oral-response-copy"]')).to_have_count(0)
        expect(self.page.locator("#oral-response-copy")).to_have_count(0)
        expect(self.page.get_by_role("button", name="Copier la consigne")).to_be_visible()

    def test_eo3_adjacent_rewrites_preserve_browser_saved_sections_and_note_anchors(self):
        from study.catalogue import registry as catalogue
        from study.expression.eo.annotations import render_current_response

        self._import_eo_tache_three_content()
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="culture:p15",
        )
        models = catalogue.tache_three_public_models()
        model = models[prompt.response.semantic_group]
        before = model.response
        arguments = list(before.arguments)
        arguments[0] = replace(
            arguments[0],
            idea="A completely different first claim.",
            developpement="A new explanation replaces the first argument's development.",
            exemple="A different actor demonstrates a different result.",
            consequence="A revised consequence follows from the new example.",
        )
        arguments[1] = replace(
            arguments[1],
            developpement="A completely different development precedes the unchanged example.",
            consequence="A completely different consequence follows the unchanged example.",
        )
        after = replace(
            before, arguments=tuple(arguments),
            nuance="A new qualification replaces the context immediately before the conclusion.",
        )
        retained = (
            before.position_claire, before.arguments[1].exemple, before.conclusion,
        )
        removed_quote = before.arguments[0].exemple
        detail_path = prompt_detail_url(prompt)
        # The practice back shows only the Pistes, so only the sheet carries the answer.
        for surface, path in (("detail", detail_path),):
            with self.subTest(surface=surface):
                root = self.page.locator(
                    ".answer-columns[data-annotation-root]"
                    if surface == "detail" else "#card-back[data-annotation-root]"
                )

                def load_surface():
                    with self.page.expect_response(
                        lambda response: urlsplit(response.url).path
                        == reverse("study:annotations_for_source")
                    ) as loaded:
                        self.page.goto(self.live_server_url + path)
                    self.assertEqual(loaded.value.status, 200)
                    if surface == "back":
                        expect(self.page.locator("#card-front .prompt-text")).to_have_text(prompt.text)
                        self.page.locator("#reveal").click()
                    expect(root).to_be_visible()
                    return loaded.value.json()["highlights"]

                load_surface()
                source_key = (
                    f"response:{prompt.content_key}:model"
                    + (":back" if surface == "back" else "")
                )
                expect(root).to_have_attribute("data-annotation-source-key", source_key)
                target = root.locator("p, .spine-text").filter(has_text=before.conclusion)
                target.scroll_into_view_if_needed()
                self.select_prompt(target=target)
                self.page.locator("[data-note-selection]").click()
                panel = self.page.locator("[data-note-panel]")
                panel.locator("[data-note-body]").fill("Keep this conclusion note.")
                with self.page.expect_response(
                    lambda response: urlsplit(response.url).path
                    == reverse("study:annotation_create")
                ) as created:
                    panel.locator("[data-note-save-close]").click()
                self.assertEqual(created.value.status, 201)
                expect(panel).to_be_hidden()
                self.page.get_by_text(
                    "Note enregistrée et passage surligné.", exact=True,
                ).wait_for()
                for quote in (*retained[:2], removed_quote):
                    target = root.locator("p, .spine-text").filter(has_text=quote)
                    target.scroll_into_view_if_needed()
                    self.save_current_prompt_highlight(target=target)
                old_items = load_surface()
                marks = list(Annotation.objects.filter(
                    user=self.user, source_key=source_key, kind=AnnotationKind.HIGHLIGHT,
                ).order_by("pk"))
                self.assertEqual(len(marks), 4)
                self.assertEqual({mark.quote for mark in marks}, {*retained, removed_quote})
                self.assertEqual({item["id"] for item in old_items}, {mark.pk for mark in marks})
                note = Annotation.objects.get(
                    user=self.user, source_key=source_key, kind=AnnotationKind.NOTE,
                )
                self.assertEqual(note.quote, before.conclusion)
                self.assertEqual(note.body, "Keep this conclusion note.")
                ids = [mark.pk for mark in marks] + [note.pk]
                Annotation.objects.filter(pk__in=ids).update(
                    study_later=True, completed_at=timezone.now(),
                )
                metadata = (
                    "pk", "kind", "quote", "body", "title", "study_later", "completed_at",
                    "source_prompt_id", "source_path", "source_key", "created_at",
                )
                saved = list(Annotation.objects.filter(pk__in=ids).order_by("pk").values(*metadata))
                cards_before = list(Card.objects.filter(user=self.user).order_by("pk").values())
                with mock.patch.object(catalogue, "tache_three_public_models", return_value={
                    **models, model.group: replace(model, response=after),
                }):
                    returned = load_surface()
                    with self.subTest(returned_ids=True):
                        self.assertEqual(
                            {item["id"] for item in returned},
                            {mark.pk for mark in marks if mark.quote in retained},
                        )
                    for mark in marks:
                        with self.subTest(quote=mark.quote):
                            visible = root.locator(f'mark[data-highlight-id="{mark.pk}"]')
                            if mark.quote in retained:
                                expect(visible).to_have_text(mark.quote)
                            else:
                                expect(visible).to_have_count(0)
                    expect(root).to_have_attribute("data-annotation-source-key", source_key)
                    rendered = render_current_response(prompt, after, surface, self.user)
                    with self.subTest(note_anchor=True):
                        note.refresh_from_db()
                        self.assertEqual(
                            rendered.slice(note.start_offset, note.end_offset), note.quote,
                        )
                self.assertEqual(
                    list(Annotation.objects.filter(pk__in=ids).order_by("pk").values(*metadata)),
                    saved,
                )
                self.assertEqual(
                    list(Card.objects.filter(user=self.user).order_by("pk").values()),
                    cards_before,
                )

    def test_each_culture_model_keeps_unchanged_annotations_after_a_public_example_edit(self):
        self._assert_theme_models_preserve_public_example_edits({"culture"}, 31)

    def test_each_other_eo3_model_keeps_unchanged_annotations_after_a_public_example_edit(self):
        self._assert_theme_models_preserve_public_example_edits({
            "famille", "education", "sante", "technologie", "environnement", "economie",
        }, 100)

    def test_each_famille_model_keeps_unchanged_annotations_after_a_public_example_edit(self):
        self._assert_theme_models_preserve_public_example_edits(
            {"famille"}, 15, groups={"eo/tache-3/culture-p16"},
        )

    def test_culture_followups_keep_unchanged_annotations_after_a_public_example_edit(self):
        self._assert_theme_models_preserve_public_example_edits(
            set(), 6,
            groups={
                *(f"eo/tache-3/culture-p{number}" for number in (14, 15, 16, 19, 21)),
                "eo/tache-3/famille-p13",
            },
        )

    def test_culture_integration_keeps_unchanged_annotations_after_a_public_example_edit(self):
        self._assert_theme_models_preserve_public_example_edits(
            set(), 1, groups={"eo/tache-3/culture-p30"},
        )

    def test_culture_immigration_keeps_unchanged_annotations_after_a_public_example_edit(self):
        self._assert_theme_models_preserve_public_example_edits(
            set(), 1, groups={"eo/tache-3/culture-p35"},
        )

    def test_selected_culture_subthemes_preserve_unchanged_annotations_after_public_example_edits(self):
        self._assert_theme_models_preserve_public_example_edits(
            set(), 15,
            groups={
                *(f"eo/tache-3/culture-p{number}" for number in (
                    6, 20, 13, 12, 31, 18, 16, 2, 8, 7, 3, 4, 33, 34,
                )),
                "eo/tache-3/technologie-p12",
            },
        )

    def test_eo3_adjacent_rewrites_preserve_browser_saved_sections_and_note_anchors(self):
        from study.catalogue import registry as catalogue
        from study.expression.eo.annotations import render_current_response

        self._import_eo_tache_three_content()
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="culture:p15",
        )
        models = catalogue.tache_three_public_models()
        model = models[prompt.response.semantic_group]
        before = model.response
        arguments = list(before.arguments)
        arguments[0] = replace(
            arguments[0],
            idea="A completely different first claim.",
            developpement="A new explanation replaces the first argument's development.",
            exemple="A different actor demonstrates a different result.",
            consequence="A revised consequence follows from the new example.",
        )
        arguments[1] = replace(
            arguments[1],
            developpement="A completely different development precedes the unchanged example.",
            consequence="A completely different consequence follows the unchanged example.",
        )
        after = replace(
            before, arguments=tuple(arguments),
            nuance="A new qualification replaces the context immediately before the conclusion.",
        )
        retained = (
            before.position_claire, before.arguments[1].exemple, before.conclusion,
        )
        removed_quote = before.arguments[0].exemple
        detail_path = prompt_detail_url(prompt)
        # The practice back shows only the Pistes, so only the sheet carries the answer.
        for surface, path in (("detail", detail_path),):
            with self.subTest(surface=surface):
                root = self.page.locator(
                    ".answer-columns[data-annotation-root]"
                    if surface == "detail" else "#card-back[data-annotation-root]"
                )

                def load_surface():
                    with self.page.expect_response(
                        lambda response: urlsplit(response.url).path
                        == reverse("study:annotations_for_source")
                    ) as loaded:
                        self.page.goto(self.live_server_url + path)
                    self.assertEqual(loaded.value.status, 200)
                    if surface == "back":
                        expect(self.page.locator("#card-front .prompt-text")).to_have_text(prompt.text)
                        self.page.locator("#reveal").click()
                    expect(root).to_be_visible()
                    return loaded.value.json()["highlights"]

                load_surface()
                source_key = (
                    f"response:{prompt.content_key}:model"
                    + (":back" if surface == "back" else "")
                )
                expect(root).to_have_attribute("data-annotation-source-key", source_key)
                target = root.locator("p, .spine-text").filter(has_text=before.conclusion)
                target.scroll_into_view_if_needed()
                self.select_prompt(target=target)
                self.page.locator("[data-note-selection]").click()
                panel = self.page.locator("[data-note-panel]")
                panel.locator("[data-note-body]").fill("Keep this conclusion note.")
                with self.page.expect_response(
                    lambda response: urlsplit(response.url).path
                    == reverse("study:annotation_create")
                ) as created:
                    panel.locator("[data-note-save-close]").click()
                self.assertEqual(created.value.status, 201)
                expect(panel).to_be_hidden()
                self.page.get_by_text(
                    "Note enregistrée et passage surligné.", exact=True,
                ).wait_for()
                for quote in (*retained[:2], removed_quote):
                    target = root.locator("p, .spine-text").filter(has_text=quote)
                    target.scroll_into_view_if_needed()
                    self.save_current_prompt_highlight(target=target)
                old_items = load_surface()
                marks = list(Annotation.objects.filter(
                    user=self.user, source_key=source_key, kind=AnnotationKind.HIGHLIGHT,
                ).order_by("pk"))
                self.assertEqual(len(marks), 4)
                self.assertEqual({mark.quote for mark in marks}, {*retained, removed_quote})
                self.assertEqual({item["id"] for item in old_items}, {mark.pk for mark in marks})
                note = Annotation.objects.get(
                    user=self.user, source_key=source_key, kind=AnnotationKind.NOTE,
                )
                self.assertEqual(note.quote, before.conclusion)
                self.assertEqual(note.body, "Keep this conclusion note.")
                ids = [mark.pk for mark in marks] + [note.pk]
                Annotation.objects.filter(pk__in=ids).update(
                    study_later=True, completed_at=timezone.now(),
                )
                metadata = (
                    "pk", "kind", "quote", "body", "title", "study_later", "completed_at",
                    "source_prompt_id", "source_path", "source_key", "created_at",
                )
                saved = list(Annotation.objects.filter(pk__in=ids).order_by("pk").values(*metadata))
                cards_before = list(Card.objects.filter(user=self.user).order_by("pk").values())
                with mock.patch.object(catalogue, "tache_three_public_models", return_value={
                    **models, model.group: replace(model, response=after),
                }):
                    returned = load_surface()
                    with self.subTest(returned_ids=True):
                        self.assertEqual(
                            {item["id"] for item in returned},
                            {mark.pk for mark in marks if mark.quote in retained},
                        )
                    for mark in marks:
                        with self.subTest(quote=mark.quote):
                            visible = root.locator(f'mark[data-highlight-id="{mark.pk}"]')
                            if mark.quote in retained:
                                expect(visible).to_have_text(mark.quote)
                            else:
                                expect(visible).to_have_count(0)
                    expect(root).to_have_attribute("data-annotation-source-key", source_key)
                    rendered = render_current_response(prompt, after, surface, self.user)
                    with self.subTest(note_anchor=True):
                        note.refresh_from_db()
                        self.assertEqual(
                            rendered.slice(note.start_offset, note.end_offset), note.quote,
                        )
                self.assertEqual(
                    list(Annotation.objects.filter(pk__in=ids).order_by("pk").values(*metadata)),
                    saved,
                )
                self.assertEqual(
                    list(Card.objects.filter(user=self.user).order_by("pk").values()),
                    cards_before,
                )

    def _assert_theme_models_preserve_public_example_edits(self, themes, expected_count, *, groups=()):
        from study.catalogue import registry as catalogue

        self._import_eo_tache_three_content()
        models = catalogue.tache_three_models()
        selected = [
            model for model in models.values()
            if model.group.rsplit("/", 1)[1].split("-p", 1)[0] in themes
            or model.group in groups
        ]
        self.assertEqual(len(selected), expected_count)
        for model in selected:
            with self.subTest(group=model.group):
                theme = model.group.rsplit("/", 1)[1].split("-p", 1)[0]
                key = next(key for key, _ in model.source_prompts if key.startswith(theme + ":"))
                prompt = Prompt.objects.select_related("theme__task__part").get(content_key=key)
                url = prompt_detail_url(prompt)
                response = model.response
                parts = [
                    response.position_claire,
                    *(text for argument in response.arguments for text in (
                        argument.idea, argument.developpement, argument.exemple,
                        argument.consequence,
                    )),
                    response.nuance, response.conclusion,
                ]
                self.page.goto(self.live_server_url + url)
                root = self.page.locator(".answer-columns[data-annotation-root]")
                source_key = root.get_attribute("data-annotation-source-key")
                anchors = root.evaluate("""
                    (root, quotes) => {
                      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
                        acceptNode: node => node.parentElement.closest("[data-annotation-exclude]")
                          ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT
                      });
                      let text = "", node;
                      while ((node = walker.nextNode())) text += node.data;
                      return quotes.map(quote => {
                        const start = text.indexOf(quote);
                        return {
                            quote, start, end: start + quote.length,
                            prefix: text.slice(Math.max(0, start - 160), start),
                            suffix: text.slice(start + quote.length, start + quote.length + 160),
                        };
                      });
                    }
                """, parts)
                marks = []
                for index, anchor in enumerate(anchors):
                    self.assertGreaterEqual(anchor["start"], 0)
                    marks.append(Annotation.objects.create(
                        user=self.user, task=prompt.theme.task, source_prompt=prompt,
                        kind=AnnotationKind.HIGHLIGHT, source_path=url, source_key=source_key,
                        start_offset=anchor["start"], end_offset=anchor["end"],
                        quote=anchor["quote"], prefix=anchor["prefix"], suffix=anchor["suffix"],
                        body="Ma note conservée." if index == 14 else "",
                        title="À retenir" if index == 14 else "",
                    ))
                note = Annotation.objects.create(
                    user=self.user, task=prompt.theme.task, source_prompt=prompt,
                    kind=AnnotationKind.NOTE, source_path=url, source_key=source_key,
                    body=f"Ma note sur {model.group}.",
                )
                self.page.reload()
                expect(root.locator("mark.user-highlight")).to_have_count(15)
                edited = replace(
                    response,
                    arguments=(
                        replace(response.arguments[0], exemple=(
                            "Cet exemple de test remplace uniquement le premier exemple."
                        )),
                        *response.arguments[1:],
                    ),
                )
                with mock.patch(
                    "study.catalogue.registry.tache_three_models",
                    return_value={**models, model.group: replace(model, response=edited)},
                ):
                    self.page.reload()
                    expect(root).to_have_attribute("data-annotation-source-key", source_key)
                    expect(root.locator("mark.user-highlight")).to_have_count(14)
                    for index, mark in enumerate(marks):
                        if index != 3:
                            expect(root.locator(
                                f'mark.user-highlight[data-highlight-id="{mark.pk}"]'
                            )).to_have_text(mark.quote)
                    expect(root.locator(
                        f'mark.user-highlight[data-highlight-id="{marks[3].pk}"]'
                    )).to_have_count(0)
                for mark in marks:
                    saved = Annotation.objects.get(pk=mark.pk, user=self.user)
                    self.assertEqual((saved.quote, saved.body, saved.title), (
                        mark.quote, mark.body, mark.title,
                    ))
                note.refresh_from_db()
                self.assertEqual(note.body, f"Ma note sur {model.group}.")
                self.assertEqual(
                    Annotation.objects.filter(user=self.user, source_path=url).count(), 16,
                )

    def test_eo3_prompt_notes_preserve_existing_answer_and_sidebar_highlights(self):
        self._import_eo_tache_three_content()
        prompt = Prompt.objects.select_related("theme__task__part").get(content_key="culture:p1")
        url = prompt_detail_url(prompt)
        with (
            mock.patch("study.views.oral.prompt_note_for_response", return_value=None),
            mock.patch("study.catalogue.registry.tache_three_subject_plan", return_value=None),
        ):
            self.page.goto(self.live_server_url + url)
            expect(self.page.locator(".subject-hints")).to_have_count(0)
            roots = self.page.locator(".answer-columns[data-annotation-root], aside[data-annotation-root]")
            saved_roots = roots.evaluate_all("""
                roots => roots.map(root => {
                    const quote = (root.querySelector(".spine-text") || root.querySelector(".spine-label")).textContent;
                    const text = root.textContent;
                    const start = text.indexOf(quote);
                    return {
                        text, quote, start, end: start + quote.length,
                        key: root.dataset.annotationSourceKey,
                        prefix: text.slice(Math.max(0, start - 160), start),
                        suffix: text.slice(start + quote.length, start + quote.length + 160),
                    };
                })
            """)
        self.assertEqual(len(saved_roots), 2)
        for root in saved_roots:
            Annotation.objects.create(
                user=self.user, task=prompt.theme.task, kind=AnnotationKind.HIGHLIGHT,
                source_path=url, source_key=root["key"], quote=root["quote"],
                start_offset=root["start"], end_offset=root["end"],
                prefix=root["prefix"], suffix=root["suffix"],
            )
        with (
            mock.patch("study.views.oral.prompt_note_for_response", return_value=None),
            mock.patch("study.catalogue.registry.tache_three_subject_plan", return_value=None),
        ):
            self.page.reload()
            expect(self.page.locator("mark.user-highlight")).to_have_count(2)
            original_text = roots.evaluate_all("roots => roots.map(root => root.textContent)")
        self.page.reload()
        note = self.page.locator("details.eo3-prompt-note")
        expect(note).not_to_have_attribute("open", "")
        note.locator("summary").focus()
        self.page.keyboard.press("Enter")
        expect(note).to_have_attribute("open", "")
        expect(note.locator('p[lang="en"]')).to_be_visible()
        expect(self.page.get_by_role("link", name="Voir les pistes", exact=True)).to_have_count(0)
        expect(self.page.locator("mark.user-highlight")).to_have_count(2)
        self.assertEqual(roots.evaluate_all("roots => roots.map(root => root.textContent)"), original_text)
        self.assertTrue(note.evaluate(
            "note => note.closest('[data-annotation-root]') === null"
        ))
        plan = self.page.locator(".subject-hints--speaking")
        expect(plan).to_be_visible()
        self.assertTrue(plan.evaluate(
            "plan => plan.closest('[data-annotation-root]') === null"
        ))
        expect(plan.locator(".subject-hints__french")).to_have_count(9)
        expect(plan.locator(".subject-hints__english")).to_have_count(9)
        self.assertTrue(note.evaluate(
            "note => note.closest('[data-read-aloud-text]') === null"
        ))
        expect(self.page.get_by_role("link", name="Pratiquer cette réponse", exact=True)).to_be_visible()
        self.assert_no_horizontal_overflow()
        review_path = self.page.get_by_role(
            "link", name="Pratiquer cette réponse", exact=True,
        ).get_attribute("href")
        with mock.patch("study.expression.eo.tache_3.prompt_notes.prompt_note_for_response", return_value=None):
            with self.page.expect_response(
                lambda response: urlsplit(response.url).path == reverse("study:review_next")
            ) as initial_card_response:
                self.page.goto(self.live_server_url + review_path)
            self.assertEqual(initial_card_response.value.status, 200)
            self.page.locator("#card-front .prompt-text").wait_for()
            expect(self.page.locator("#card-front .prompt-text")).to_have_text(prompt.text)
            source_key = self.page.locator("#card-front").get_attribute("data-annotation-source-key")
            highlight_id = self.save_current_prompt_highlight()
        saved = Annotation.objects.get(pk=highlight_id, user=self.user)
        self.assertEqual(saved.quote, prompt.text)
        self.assertEqual(saved.source_path, review_path)
        self.assertEqual(saved.source_key, source_key)
        with (
            self.page.expect_response(
                lambda response: urlsplit(response.url).path == reverse("study:review_next")
            ) as restored_card_response,
            self.page.expect_response(
                lambda response: urlsplit(response.url).path == reverse("study:annotations_for_source")
            ) as restored_highlights_response,
        ):
            self.page.reload()
        self.assertEqual(restored_card_response.value.status, 200)
        self.assertFalse(restored_card_response.value.json()["done"])
        self.assertEqual(restored_highlights_response.value.status, 200)
        restored = restored_highlights_response.value.json()["highlights"]
        self.assertEqual(
            [(item["id"], item["source_key"], item["quote"]) for item in restored],
            [(highlight_id, source_key, prompt.text)],
        )
        front = self.page.locator("#card-front")
        expect(front).to_have_attribute("data-annotation-source-key", source_key)
        expect(front.locator(".prompt-text mark.user-highlight")).to_have_count(1)
        expect(front.locator(".prompt-text mark.user-highlight")).to_have_attribute(
            "data-highlight-id", str(highlight_id),
        )
        practice_note = front.locator("details.eo3-prompt-note")
        expect(practice_note).not_to_have_attribute("open", "")
        practice_note.locator("summary").click()
        expect(practice_note.locator('p[lang="en"]')).to_be_visible()
        self.assertTrue(practice_note.evaluate(
            "note => note.hasAttribute('data-annotation-exclude') && "
            "note.closest('[data-read-aloud-text]') === null"
        ))
        expect(front.locator(".subject-hints")).to_have_count(0)
        self.page.locator("#reveal").click()
        practice_plan = self.page.locator("#card-back .subject-hints--speaking")
        expect(practice_plan).to_be_visible()
        self.assertTrue(practice_plan.evaluate(
            "plan => plan.closest('[data-annotation-exclude]') !== null && "
            "plan.closest('[data-read-aloud-text]') === null"
        ))

    def test_public_eo2_and_eo3_edits_keep_mobile_annotations_on_unchanged_text(self):
        from study.catalogue import registry as catalogue
        from study.expression.eo.history import variant_annotation_key
        from study.expression.eo.annotations import render_current_response
        from study.expression.eo.tache_2.dialogues import dialogue_response

        for key in (
            "culture:p1", "famille:p2", "education:p1", "sante:p1",
            "technologie:p1", "environnement:p1", "economie:p1",
            "tache2:fevrier:batch-02:subject-07",
        ):
            with self.subTest(prompt=key):
                if key.startswith("tache2:"):
                    self._import_eo_tache_two_content()
                else:
                    self._import_eo_tache_three_content()
                prompt = Prompt.objects.select_related(
                    "response", "theme__task__part", "family",
                ).get(content_key=key)
                eo2 = key.startswith("tache2:")
                function = "tache_two_dialogues" if eo2 else "tache_three_models"
                items = getattr(catalogue, function)()
                item = items[key if eo2 else prompt.response.semantic_group]
                before = dialogue_response(item) if eo2 else item.response
                path = prompt_detail_url(prompt)
                with self.page.expect_response(
                    lambda response: urlsplit(response.url).path == reverse("study:annotations_for_source")
                ) as loaded:
                    self.page.goto(self.live_server_url + path)
                self.assertEqual(loaded.value.status, 200)
                expected_key = variant_annotation_key(prompt, before)
                root = self.page.locator(
                    f'[data-annotation-root][data-annotation-source-key="{expected_key}"]',
                )
                source_key = root.get_attribute("data-annotation-source-key")
                text = root.evaluate("""root => {
                    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
                        acceptNode: node => node.parentElement.closest('[data-annotation-exclude]')
                            ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT,
                    });
                    let text = '', node;
                    while ((node = walker.nextNode())) text += node.nodeValue;
                    return text;
                }""").encode("utf-16-le")
                quotes = (
                    [question.question for question in item.questions]
                    if eo2 else [
                        before.position_claire,
                        *(value for argument in before.arguments for value in (
                            argument.idea, argument.developpement, argument.exemple, argument.consequence,
                        )),
                        before.nuance, before.conclusion,
                    ]
                )
                marks = []
                for quote in quotes:
                    start = text.index(quote.encode("utf-16-le")) // 2
                    end = start + len(quote.encode("utf-16-le")) // 2
                    marks.append(Annotation.objects.create(
                        user=self.user, task=prompt.theme.task, kind=AnnotationKind.HIGHLIGHT,
                        source_path=path, source_key=source_key, quote=quote,
                        start_offset=start, end_offset=end,
                        prefix=text[max(0, start - 160) * 2:start * 2].decode("utf-16-le"),
                        suffix=text[end * 2:(end + 160) * 2].decode("utf-16-le"),
                        body="Keep this personal note.",
                    ))
                self.page.reload()
                for mark in marks:
                    expect(self.page.locator(f'mark[data-highlight-id="{mark.pk}"]')).to_have_text(mark.quote)
                review_path = (
                    reverse("study:review")
                    + f"?kind=spine&response={prompt.response_id}&prompt={prompt.pk}"
                )
                practice = []
                for surface, quote in (("front", prompt.text), ("back", before.conclusion)):
                    rendered = render_current_response(prompt, before, surface, self.user)
                    start = rendered.text.index(quote.encode("utf-16-le")) // 2
                    end = start + len(quote.encode("utf-16-le")) // 2
                    practice.append(Annotation.objects.create(
                        user=self.user, task=prompt.theme.task, kind=AnnotationKind.HIGHLIGHT,
                        source_path=review_path, source_key=source_key + ":" + surface,
                        quote=quote, start_offset=start, end_offset=end,
                        prefix=rendered.slice(max(0, start - 160), start),
                        suffix=rendered.slice(end, end + 160), body="Keep my practice note.",
                    ))
                if eo2:
                    questions = list(item.questions)
                    questions[0] = replace(questions[0], question="Une nouvelle question publiée, plus courte ?")
                    edited = replace(item, questions=tuple(questions))
                    replacements = {
                        member: edited if value.group == item.group else value
                        for member, value in items.items()
                    }
                    removed_quote = before.arguments[0].idea
                else:
                    arguments = list(before.arguments)
                    arguments[0] = replace(arguments[0], exemple="Un exemple entièrement remplacé.")
                    replacements = {
                        **items, item.group: replace(item, response=replace(before, arguments=tuple(arguments))),
                    }
                    removed_quote = before.arguments[0].exemple
                with mock.patch.object(catalogue, function, return_value=replacements):
                    self.page.goto(self.live_server_url + path)
                    expect(root).to_have_attribute("data-annotation-source-key", source_key)
                    for mark in marks:
                        visible = self.page.locator(f'mark[data-highlight-id="{mark.pk}"]')
                        if mark.quote == removed_quote:
                            expect(visible).to_have_count(0)
                        else:
                            expect(visible).to_have_text(mark.quote)
                    self.page.goto(self.live_server_url + review_path)
                    for surface, mark in zip(("front", "back"), practice):
                        visible = self.page.locator(f'#card-{surface} mark[data-highlight-id="{mark.pk}"]')
                        if surface == "back":
                            self.page.locator("#reveal").click()
                        if surface == "back" and not eo2:
                            # The EO3 back shows the Pistes; the saved highlight stays untouched.
                            expect(self.page.locator("#card-back .subject-hints--speaking")).to_be_visible()
                            expect(visible).to_have_count(0)
                        else:
                            expect(visible).to_have_text(mark.quote)
                        mark.refresh_from_db()
                        self.assertEqual(mark.source_key, source_key + ":" + surface)
                for mark in marks + practice:
                    mark.refresh_from_db()
                    self.assertEqual(mark.body, "Keep this personal note." if mark in marks else "Keep my practice note.")

    def test_eo3_position_stays_in_pistes_before_and_after_editing(self):
        from study.catalogue import registry as catalogue

        self._import_eo_tache_three_content()
        prompt = Prompt.objects.select_related(
            "response", "theme__task__part",
        ).get(content_key="culture:p1")
        model = catalogue.tache_three_models()[prompt.response.semantic_group].response
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        position = self.page.locator(".subject-hints__position [data-response-field=position]")
        answer = self.page.locator(".answer-columns")
        expect(position).to_have_text(model.position)
        expect(answer.locator("[data-response-field=position]")).to_have_count(0)
        expect(answer.locator(".spine-label").first).to_have_text("Introduction")
        position_id = self.save_current_prompt_highlight(target=position)
        introduction = answer.locator("[data-response-field=introduction]")
        introduction_id = self.save_current_prompt_highlight(target=introduction)
        mark = Annotation.objects.get(pk=position_id)
        self.assertEqual(mark.response_anchor["field"], "position")
        self.assertTrue(mark.source_key.endswith(":model:position"))
        self.page.reload()
        expect(position.locator(f'mark[data-highlight-id="{position_id}"]')).to_be_visible()

        self.page.locator("[data-response-edit]").click()
        expect(self.page.get_by_label("Position (Pistes)", exact=True)).to_have_value(model.position)
        self.page.locator("#id_argument_1_exemple").fill(
            "Mon exemple personnel, conservé uniquement dans ma réponse."
        )
        self.page.get_by_role("button", name="Enregistrer la réponse", exact=True).click()
        expect(position).to_have_text(model.position)
        expect(position.locator(f'mark[data-highlight-id="{position_id}"]')).to_be_visible()
        expect(introduction.locator(f'mark[data-highlight-id="{introduction_id}"]')).to_be_visible()
        expect(answer.locator("[data-response-field=position]")).to_have_count(0)
        expect(answer.locator(".spine-label").first).to_have_text("Introduction")

        self.page.locator("[data-response-edit]").click()
        private_position = "Mon opinion personnelle, affichée uniquement dans les Pistes."
        self.page.get_by_label("Position (Pistes)", exact=True).fill(private_position)
        self.page.get_by_role("button", name="Enregistrer la réponse", exact=True).click()
        expect(position).to_have_text(private_position)
        expect(position.locator(f'mark[data-highlight-id="{position_id}"]')).to_have_count(0)
        self.assertTrue(Annotation.objects.filter(pk=position_id, user=self.user).exists())
        expect(introduction.locator(f'mark[data-highlight-id="{introduction_id}"]')).to_be_visible()
        for width in (390, 1280):
            self.page.set_viewport_size({"width": width, "height": 844})
            expect(position).to_be_visible()
            expect(answer.locator("[data-response-field=position]")).to_have_count(0)
            self.assert_no_horizontal_overflow()
        self.assertNotIn(
            private_position,
            self.page.locator("#eo3-response-content").text_content(),
        )
        practice = self.page.get_by_role(
            "link", name="Pratiquer cette réponse", exact=True,
        ).get_attribute("href")
        self.page.goto(self.live_server_url + practice)
        self.page.locator("#reveal").click()
        position = self.page.locator("#card-back .subject-hints__position")
        expect(position.locator(".spine-text")).to_have_text(private_position)
        self.assertTrue(position.evaluate(
            "element => element.closest('[data-annotation-exclude]') !== null && "
            "element.closest('[data-read-aloud-text]') === null"
        ))
        self.assert_no_horizontal_overflow()

    def test_reviewed_eo3_learning_aids_match_on_detail_and_practice(self):
        from study.catalogue import registry as catalogue

        self._import_eo_tache_three_content()
        culture_keys = tuple(
            key
            for model in catalogue.tache_three_models().values()
            if model.group.startswith("eo/tache-3/culture-p")
            and int(model.group.rsplit("p", 1)[1]) >= 4
            for key, _ in model.source_prompts
        )
        self.assertEqual(len(culture_keys), 35)
        self._assert_eo3_learning_aids_match_on_detail_and_practice((
            *culture_keys,
            "famille:p5", "education:p13",
            "sante:p23", "technologie:p11", "environnement:p4", "economie:p14",
        ))

    def test_famille_learning_aids_match_on_detail_and_practice(self):
        keys = tuple(
            prompt.content_key
            for source in content.parse_responses()
            for prompt in source.prompts if prompt.theme == "Famille"
        )
        self.assertEqual(len(keys), 17)
        self._assert_eo3_learning_aids_match_on_detail_and_practice(keys)

    def test_culture_followup_learning_aids_match_on_detail_and_practice(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice((
            *(f"culture:p{number}" for number in (14, 15, 16, 19, 21)),
            "famille:p13",
        ))

    def test_culture_integration_learning_aids_match_on_detail_and_practice(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(("culture:p30",))

    def test_culture_immigration_learning_aids_match_on_detail_and_practice(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(("culture:p35",))

    def test_selected_culture_subthemes_and_equivalents_show_matching_bilingual_learning_aids(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice((
            *(f"culture:p{number}" for number in (
                6, 20, 13, 12, 31, 18, 23, 16, 2, 8, 7, 3, 4, 33, 34,
            )),
            "education:p8", "education:p11", "famille:p8", "economie:p5",
            "technologie:p12",
        ))

    def _assert_eo3_learning_aids_match_on_detail_and_practice(self, keys):
        from study.catalogue import registry as catalogue

        self._import_eo_tache_three_content()
        for key in keys:
            with self.subTest(prompt=key):
                prompt = Prompt.objects.select_related(
                    "response", "theme__task__part",
                ).get(content_key=key)
                identity = prompt.response.semantic_group
                note = catalogue.tache_three_prompt_notes()[identity]
                plan = catalogue.tache_three_subject_hints()[identity]
                cues = (
                    plan.introduction,
                    *(cue for argument in plan.arguments for cue in (
                        argument.point, argument.example,
                    )),
                    plan.nuance, plan.conclusion,
                )
                self.page.goto(self.live_server_url + prompt_detail_url(prompt))
                explanation = self.page.locator("details.eo3-prompt-note")
                explanation.locator("summary").click()
                expect(explanation.locator('p[lang="en"]')).to_have_text(note.note)
                hints = self.page.locator(".subject-hints--speaking")
                position = catalogue.tache_three_models()[identity].response.position
                expect(hints.locator(".subject-hints__position [data-response-field=position]")).to_have_text(position)
                expect(self.page.locator(".answer-columns [data-response-field=position]")).to_have_count(0)
                for language in ("french", "english"):
                    expect(hints.locator(f".subject-hints__{language}")).to_have_text(
                        [getattr(cue, language) for cue in cues],
                    )
                self.assert_no_horizontal_overflow()
                practice = self.page.get_by_role(
                    "link", name="Pratiquer cette réponse", exact=True,
                ).get_attribute("href")
                self.page.goto(self.live_server_url + practice)
                front = self.page.locator("#card-front")
                expect(front.locator(".prompt-text")).to_have_text(prompt.text)
                explanation = front.locator("details.eo3-prompt-note")
                explanation.locator("summary").click()
                expect(explanation.locator('p[lang="en"]')).to_have_text(note.note)
                expect(front.locator(".subject-hints")).to_have_count(0)
                self.page.locator("#reveal").click()
                hints = self.page.locator("#card-back .subject-hints--speaking")
                expect(hints.locator(".subject-hints__position .spine-text")).to_have_text(position)
                for language in ("french", "english"):
                    expect(hints.locator(f".subject-hints__{language}")).to_have_text(
                        [getattr(cue, language) for cue in cues],
                    )
                self.assert_no_horizontal_overflow()

    def test_equivalent_eo3_prompt_notes_work_without_javascript_on_mobile(self):
        self._import_eo_tache_three_content()
        context = self.browser.new_context(
            java_script_enabled=False,
            storage_state=self.context.storage_state(),
            viewport={"width": 1280, "height": 850},
        )
        try:
            page = context.new_page()
            original = None
            for key in ("culture:p3", "economie:p5"):
                prompt = Prompt.objects.select_related("theme__task__part").get(content_key=key)
                page.goto(self.live_server_url + prompt_detail_url(prompt) + "?deduplicate=0")
                note = page.locator("details.eo3-prompt-note")
                expect(note).to_be_visible()
                expect(note).not_to_have_attribute("open", "")
                note.locator("summary").click()
                expect(note.locator('p[lang="en"]')).to_be_visible()
                if original is None:
                    original = note.inner_text()
                else:
                    self.assertEqual(note.inner_text(), original)
                for width in (320, 390, 1280):
                    page.set_viewport_size({"width": width, "height": 850})
                    if width <= 760:
                        expect(page.locator("[data-nav-links]")).to_be_hidden()
                    note.locator("summary").click()
                    expect(note).not_to_have_attribute("open", "")
                    note.locator("summary").click()
                    expect(note.locator('p[lang="en"]')).to_be_in_viewport()
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"),
                        page.evaluate("window.innerWidth") + 1,
                    )
                    plan = page.locator(".subject-hints--speaking")
                    expect(plan).to_be_visible()
                    expect(plan.locator(".subject-hints__french")).to_have_count(9)
                    expect(plan.locator(".subject-hints__english")).to_have_count(9)
                expect(page.get_by_role("heading", name="Versions du sujet")).to_have_count(0)
        finally:
            context.close()

    def test_eo3_pistes_hide_linked_expressions_without_losing_their_learning_data(self):
        self._import_eo_tache_three_content()
        prompt = Prompt.objects.select_related("theme__task__part").get(content_key="culture:p1")
        phrase = factories.make_phrase()
        phrase.source_prompts.add(prompt)
        card = factories.make_phrase_card(user=self.user, phrase=phrase, reps=4)
        url = prompt_detail_url(prompt)
        with mock.patch("study.catalogue.registry.tache_three_subject_plan", return_value=None):
            self.page.goto(self.live_server_url + url)
            legacy = self.page.locator(".response-sidebar-card--phrases [data-annotation-root]")
            expect(legacy).to_be_visible()
            anchor = legacy.evaluate("""root => {
                const quote = root.querySelector("[data-recall-content]").textContent;
                const text = root.textContent;
                const start = text.indexOf(quote);
                return { quote, text, start, end: start + quote.length,
                  key: root.dataset.annotationSourceKey,
                  prefix: text.slice(Math.max(0, start - 160), start),
                  suffix: text.slice(start + quote.length, start + quote.length + 160) };
            }""")
        marks = [
            Annotation.objects.create(
                user=self.user, task=prompt.theme.task, kind=kind,
                source_path=url, source_key=anchor["key"], quote=anchor["quote"],
                start_offset=anchor["start"], end_offset=anchor["end"],
                prefix=anchor["prefix"], suffix=anchor["suffix"],
                body="Keep my expression note." if kind == AnnotationKind.NOTE else "",
            )
            for kind in (AnnotationKind.NOTE, AnnotationKind.HIGHLIGHT)
        ]
        mark_ids = [mark.pk for mark in marks]
        before_marks = list(Annotation.objects.filter(pk__in=mark_ids).values())
        before_card = list(Card.objects.filter(pk=card.pk).values())
        self.page.reload()
        expect(self.page.locator(".response-sidebar-card--phrases")).to_be_hidden()
        expect(self.page.locator(".subject-hints--speaking")).to_be_visible()
        expect(self.page.locator("details.eo3-prompt-note")).to_be_visible()
        expect(legacy.locator("mark.user-highlight")).to_have_count(1)
        self.assertEqual(legacy.text_content(), anchor["text"])
        self.assertEqual(list(Annotation.objects.filter(pk__in=mark_ids).values()), before_marks)
        self.assertEqual(list(Card.objects.filter(pk=card.pk).values()), before_card)
        phrase.refresh_from_db()
        self.assertEqual(phrase.expression, anchor["quote"])
        self.assertTrue(phrase.source_prompts.filter(pk=prompt.pk).exists())
        self.assert_no_horizontal_overflow()

    def test_eo3_sidebar_highlight_survives_removed_progress_help(self):
        self._import_eo_tache_three_content()
        prompt = Prompt.objects.select_related("theme__task__part").get(content_key="culture:p1")
        phrase = factories.make_phrase(tier=PhraseTier.SUBJECT)
        phrase.source_prompts.add(prompt)
        url = prompt_detail_url(prompt)
        self.page.goto(self.live_server_url + url)
        sidebar = self.page.locator("aside[data-annotation-root]")
        saved = sidebar.evaluate("""root => {
            const help = document.createElement("p");
            help.className = "subject-progress-control__help";
            help.textContent = "La pratique et le vocabulaire gardent le statut « En cours » jusqu’à votre validation.";
            root.querySelector(".subject-progress-control").after(help);
            const quote = root.querySelector(".response-sidebar-card--vocabulary .spine-label").textContent.trim();
            const text = root.textContent;
            const start = text.indexOf(quote);
            return {
                quote, start, end: start + quote.length,
                key: root.dataset.annotationSourceKey,
                prefix: text.slice(Math.max(0, start - 160), start),
                suffix: text.slice(start + quote.length, start + quote.length + 160),
            };
        }""")
        mark = Annotation.objects.create(
            user=self.user, task=prompt.theme.task, kind=AnnotationKind.HIGHLIGHT,
            source_path=url, source_key=saved["key"], quote=saved["quote"],
            start_offset=saved["start"], end_offset=saved["end"],
            prefix=saved["prefix"], suffix=saved["suffix"],
        )
        self.page.reload()
        expect(sidebar.locator(".subject-progress-control__help")).to_have_count(0)
        expect(sidebar.locator("mark.user-highlight")).to_have_text(saved["quote"])
        self.assertLess(sidebar.evaluate("(root, quote) => root.textContent.indexOf(quote)", saved["quote"]), saved["start"])
        mark.refresh_from_db()
        self.assertEqual(mark.start_offset, saved["start"])
        self.assertEqual(mark.source_key, saved["key"])
        self.assert_progress_before_pistes(self.page)
        hints_box = self.page.locator(".subject-hints").bounding_box()
        vocabulary_box = sidebar.locator(".response-sidebar-card--vocabulary").bounding_box()
        self.assertGreaterEqual(vocabulary_box["y"], hints_box["y"] + hints_box["height"])

    def test_ee_tache_one_rows_navigate_without_completion_click_through(self):
        ee_part = factories.make_part("ee")
        writing_task = factories.make_task(ee_part, "tache-1")
        sujet = factories.make_writing_sujet(
            writing_task,
            slug="invitation-chateau",
            category="invitations",
            category_label="Invitations",
            prompt="Invitez Cédric au château.",
            versions=("Bonjour Cédric, venez visiter le château.",),
        )
        subjects_path = reverse(
            "study:task_browse",
            args=["ee", "tache-1"],
        )
        detail_path = reverse(
            "study:writing_sujet_detail",
            args=["ee", "tache-1", sujet.pk],
        )

        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {
                writeText: text => {
                  window.__eeSubjectCopy = text;
                  return Promise.resolve();
                },
              },
            });
            """
        )
        self.page.set_viewport_size({"width": 1183, "height": 844})
        self.page.goto(self.live_server_url + subjects_path)
        completed_count = self.page.locator("[data-subject-completed-count]")
        self.page.get_by_role("button", name="Cartes", exact=True).click()
        card_group = self.page.locator(
            f'[data-t1-table-theme]:has(a[href="{detail_path}"])'
        )
        card_group.locator("summary").click()
        card_row = self.page.locator(
            f'[data-subject-collection-row]:has(a[href="{detail_path}"])'
        ).first
        completion = card_row.locator(
            "[data-writing-sujet-completion-form] button"
        )
        with self.page.expect_response(
            lambda response: "/progression/" in response.url
        ) as completion_response:
            completion.click()
        self.assertTrue(completion_response.value.ok)
        expect(completed_count).to_have_text("1")
        self.page.wait_for_function(
            """
            () => document.querySelectorAll(
              '[data-writing-sujet-completion-form] '
              + 'button[aria-checked="true"]'
            ).length === 1
            """
        )
        self.assertEqual(self.page.url, self.live_server_url + subjects_path)
        self.assertEqual(
            self.page.locator(
                '[data-writing-sujet-completion-form] '
                'button[aria-checked="true"]'
            ).count(),
            1,
        )

        card_row = self.page.locator(
            f'[data-subject-collection-row]:has(a[href="{detail_path}"])'
        ).first
        status = card_row.locator(".progress-status").bounding_box()
        self.assert_opens_in_current_tab(
            lambda: self.page.mouse.click(
                status["x"] + status["width"] / 2,
                status["y"] + status["height"] / 2,
            ),
            detail_path,
        )

        self.page.goto(self.live_server_url + subjects_path)
        self.page.get_by_role("button", name="Tableau").click()
        table_group = self.page.locator(
            f'[data-t1-table-theme]:has(a[href="{detail_path}"])'
        )
        self.assertFalse(table_group.evaluate("group => group.open"))
        table_group.locator("summary").click()
        table_row = table_group.locator(
            f'[data-t1-table-subject]:has(a.subject-table-row-link[href="{detail_path}"])'
        )
        completion = table_row.locator(
            "[data-writing-sujet-completion-form] button"
        )
        with self.page.expect_response(
            lambda response: "/progression/" in response.url
        ) as completion_response:
            completion.click()
        self.assertTrue(completion_response.value.ok)
        expect(completed_count).to_have_text("0")
        self.page.wait_for_function(
            """
            () => document.querySelectorAll(
              '[data-writing-sujet-completion-form] '
              + 'button[aria-checked="true"]'
            ).length === 0
            """
        )
        self.assertEqual(self.page.url, self.live_server_url + subjects_path)
        self.assertEqual(
            self.page.locator(
                '[data-writing-sujet-completion-form] '
                'button[aria-checked="true"]'
            ).count(),
            0,
        )

        table_group = self.page.locator(
            f'[data-t1-table-theme]:has(a[href="{detail_path}"])'
        )
        if not table_group.evaluate("group => group.open"):
            table_group.locator("summary").click()
        table_row = table_group.locator(
            f'[data-t1-table-subject]:has(a.subject-table-row-link[href="{detail_path}"])'
        )
        content_cell = table_row.locator("td").nth(1).bounding_box()
        self.assert_opens_in_current_tab(
            lambda: self.page.mouse.click(
                content_cell["x"] + content_cell["width"] / 2,
                content_cell["y"] + content_cell["height"] / 2,
            ),
            detail_path,
        )

        subject_payload = json.loads(
            self.page.locator("#ee-writing-subject-content").text_content()
        )
        copy_buttons = self.page.locator(
            ".ee-subject-consigne [data-prompt-copy]"
        )
        self.assertEqual(copy_buttons.count(), 1)
        copy_buttons.click()
        self.page.wait_for_function(
            "expected => window.__eeSubjectCopy === expected",
            arg=subject_payload,
        )
        self.assert_no_horizontal_overflow()
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.assert_no_horizontal_overflow()
        self.page.set_viewport_size({"width": 1183, "height": 844})

        response_body = self.page.locator(
            f'[data-annotation-source-key="writing-sujet:{sujet.pk}:model-1"]'
        )
        response_body.evaluate(
            """
            element => {
              const range = document.createRange();
              range.selectNodeContents(element);
              const selection = window.getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
              document.dispatchEvent(new Event("selectionchange"));
            }
            """
        )
        highlight_button = self.page.locator("[data-highlight-selection]")
        highlight_button.wait_for(state="visible")
        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ) as highlight_response:
            highlight_button.click()
        self.assertIn(highlight_response.value.status, (200, 201))
        self.page.locator(
            f'[data-writing-sujet-progress-status="{sujet.pk}"]',
            has_text="En cours",
        ).wait_for()

    def test_primary_navigation_is_structured_on_mobile_and_desktop(self):
        self.page.set_viewport_size({"width": 320, "height": 568})
        toggle = self.page.get_by_role("button", name="Ouvrir le menu")

        toggle.click()

        navigation = self.page.locator("#primary-navigation")
        navigation.get_by_text("Apprendre", exact=True).wait_for()
        navigation.get_by_text("Mes outils", exact=True).wait_for()
        expect(navigation.locator(".nav__primary-link .nav__item-label")).to_have_text(
            ["Accueil", "Apprendre", "Compréhension", "Expression", "Notes", "Simulation"]
        )
        expect(navigation.get_by_role("link", name="Apprendre", exact=True)).to_have_attribute(
            "href", reverse("study:learn")
        )
        self.assertEqual(
            navigation.get_by_role(
                "link",
                name="Accueil",
                exact=True,
            ).get_attribute("aria-current"),
            "page",
        )
        mobile_active_style = navigation.get_by_role(
            "link",
            name="Accueil",
            exact=True,
        ).evaluate(
            """
            element => {
              const style = getComputedStyle(element);
              return {
                background: style.backgroundColor,
                borderLeftWidth: style.borderLeftWidth,
                borderRadius: style.borderRadius,
              };
            }
            """
        )
        self.assertEqual(mobile_active_style["background"], "rgba(0, 0, 0, 0)")
        self.assertEqual(mobile_active_style["borderLeftWidth"], "3px")
        self.assertEqual(mobile_active_style["borderRadius"], "0px"        )
        navigation.get_by_text("Vue d'ensemble", exact=True).wait_for()
        navigation.get_by_text("Notes et surlignages", exact=True).wait_for()
        simulation = navigation.get_by_role("link", name="Simulation", exact=True)
        expect(simulation).to_have_attribute("href", reverse("study:simulation"))
        profile = navigation.locator("[data-nav-more]")
        stats = profile.get_by_role("link", name="Stats", exact=True)
        expect(navigation.get_by_role("link", name="Stats", exact=True)).to_have_count(0)
        profile.locator("summary").press("Enter")
        expect(stats).to_be_visible()
        expect(stats).to_have_attribute("href", reverse("study:stats"))
        profile.locator("summary").press("Enter")
        self.assert_no_horizontal_overflow()

        self.page.keyboard.press("Escape")
        navigation.wait_for(state="hidden")
        self.assertEqual(toggle.get_attribute("aria-expanded"), "false")

        for width in (761, 800, 900, 901, 1024):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 768})
                navigation.get_by_role(
                    "link",
                    name="Notes",
                    exact=True,
                ).wait_for()
                self.assertFalse(toggle.is_visible())
                self.assert_no_horizontal_overflow()
        desktop_active_style = navigation.get_by_role(
            "link",
            name="Accueil",
            exact=True,
        ).evaluate(
            """
            element => {
              const style = getComputedStyle(element);
              return {
                background: style.backgroundColor,
                borderBottomWidth: style.borderBottomWidth,
                borderRadius: style.borderRadius,
              };
            }
            """
        )
        self.assertEqual(desktop_active_style["background"], "rgba(0, 0, 0, 0)")
        self.assertEqual(desktop_active_style["borderBottomWidth"], "2px")
        self.assertEqual(desktop_active_style["borderRadius"], "0px")
        simulation.click()
        expect(simulation).to_have_attribute("aria-current", "page")
        profile.locator("summary").click()
        stats.click()
        expect(self.page).to_have_url(self.live_server_url + reverse("study:stats"))
        profile.locator("summary").click()
        expect(stats).to_have_attribute("aria-current", "page")

    def test_display_controls_center_layout_beside_theme_grid_and_only_fill_selected_options(self):
        controls = self.page.locator(".display-controls")

        def fills(pressed):
            return set(controls.get_by_role("button", pressed=pressed).evaluate_all("""buttons => buttons.map(button => {
                const icon = getComputedStyle(button.querySelector("svg")).backgroundColor;
                return icon === "rgba(0, 0, 0, 0)" ? getComputedStyle(button).backgroundColor : icon;
            })"""))

        for width in (320, 1024):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 768})
                toggle = self.page.get_by_role("button", name="Ouvrir le menu")
                if toggle.is_visible():
                    toggle.click()
                self.page.locator("[data-nav-more] summary").click()
                panel = controls.bounding_box()
                appearance, layout = controls.get_by_role("group").evaluate_all("""groups => groups.map(group =>
                    Array.from(group.children, button => button.getBoundingClientRect().toJSON())
                )""")
                self.assertEqual(len({button["left"] for button in appearance}), 2)
                self.assertEqual(len({button["top"] for button in appearance}), 2)
                self.assertEqual(len({button["left"] for button in layout}), 3)
                self.assertGreaterEqual(appearance[0]["left"], panel["x"])
                self.assertLessEqual(layout[-1]["right"], panel["x"] + panel["width"])
                self.assertLess(
                    max(button["right"] for button in appearance),
                    min(button["left"] for button in layout),
                )
                middle = (appearance[0]["top"] + appearance[-1]["bottom"]) / 2
                for button in layout:
                    self.assertAlmostEqual((button["top"] + button["bottom"]) / 2, middle, delta=1)

                active, inactive = fills(True), fills(False)
                self.assertEqual(len(active), 1)
                self.assertEqual(len(inactive), 1)
                self.assertNotEqual(active, inactive)

    def test_account_appearance_follows_the_browser_across_pages_and_tabs(self):
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.get_by_role("button", name="Ouvrir le menu").click()
        account = self.page.locator("[data-nav-more] summary")
        account.click()
        choices = self.page.get_by_role("group", name="Apparence")
        selected = choices.get_by_role("button", pressed=True)
        expect(selected).to_have_accessible_name("Clair")
        choices.get_by_role("button", name="Sombre", exact=True).press("Enter")
        expect(selected).to_have_accessible_name("Sombre")
        expect(self.page.locator("html")).to_have_attribute("data-theme", "dark")
        choices.get_by_role("button", name="Liseuse", exact=True).click()
        expect(selected).to_have_accessible_name("Liseuse")
        expect(selected.locator('[data-icon="book-open"]')).to_be_visible()
        choices.get_by_role("button", name="Liseuse sombre").tap()
        expect(selected).to_have_accessible_name("Liseuse sombre")
        expect(selected.locator('[data-icon="book-moon"]')).to_be_visible()
        expect(selected).to_have_css("box-shadow", "none")
        expect(selected).to_have_css("background-color", "rgb(255, 255, 255)")
        expect(self.page.get_by_role("button", name="Réglages de lecture")).to_be_visible()
        self.assertTrue(self.page.locator(".display-controls [aria-pressed]").evaluate_all("""buttons =>
          buttons.every(button => {
            const {width, height} = button.getBoundingClientRect();
            return width === height && width >= 44 && getComputedStyle(button).borderRadius === "50%"
              && !button.innerText.trim() && button.querySelectorAll("svg").length === 1 && button.title;
          })
        """))
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 1024, "height": 768})
        self.page.goto(self.live_server_url + reverse("study:notes_overview"))
        expect(self.page.locator("body")).to_have_css("background-color", "rgb(0, 0, 0)")
        expect(self.page.locator("body")).to_have_css("color", "rgb(255, 255, 255)")
        expect(self.page.locator('meta[name="theme-color"]')).to_have_attribute("content", "#000000")
        account.click()
        expect(selected).to_have_accessible_name("Liseuse sombre")
        offline = self.context.new_page()
        offline.goto(self.live_server_url + reverse("offline"))
        expect(offline.locator("html")).to_have_attribute("data-theme", "reader-dark")
        choices.get_by_role("button", name="Liseuse", exact=True).click()
        expect(offline.locator("html")).to_have_attribute("data-theme", "reader")
        expect(offline.locator("body")).to_have_css("background-color", "rgb(255, 255, 255)")
        expect(offline.locator("body")).to_have_css("color", "rgb(0, 0, 0)")
        choices.get_by_role("button", name="Clair").click()
        expect(offline.locator("html")).to_have_attribute("data-theme", "light")
        self.page.reload()
        account.click()
        expect(selected).to_have_accessible_name("Clair")

    def test_reading_layout_is_saved_and_synced_separately_from_appearance(self):
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.get_by_role("button", name="Ouvrir le menu").click()
        account = self.page.locator("[data-nav-more] summary")
        account.click()
        layout = self.page.get_by_role("group", name="Mise en page")
        selected = layout.get_by_role("button", pressed=True)
        expect(selected).to_have_accessible_name("Auto")
        self.page.get_by_role("button", name="Liseuse", exact=True).click()
        layout.get_by_role("button", name="Mobile").press("Enter")
        expect(selected).to_have_accessible_name("Mobile")
        expect(selected.locator('[data-icon="smartphone"]')).to_be_visible()
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 1024, "height": 1366})
        lesson = load_course_catalog().lessons[0]
        self.page.goto(self.live_server_url + reverse("study:course_lesson", args=[lesson.slug]))
        account.click()
        expect(selected).to_have_accessible_name("Mobile")
        article = self.page.locator(".learn-lesson-content")
        overview = self.page.locator(".course-reading-intro")
        compact, intro = article.bounding_box(), overview.bounding_box()
        self.assertGreaterEqual(compact["y"], intro["y"] + intro["height"])

        other = self.context.new_page()
        other.set_viewport_size(self.page.viewport_size)
        other.goto(self.live_server_url + reverse("study:dashboard"))
        other.locator("[data-nav-more] summary").click()
        other.get_by_role("button", name="Tablette", exact=True).click()
        expect(selected).to_have_accessible_name("Tablette")
        expect(self.page.locator("html")).to_have_attribute("data-theme", "reader")
        wide, intro = article.bounding_box(), overview.bounding_box()
        self.assertGreater(wide["width"], compact["width"])
        self.assertGreaterEqual(wide["y"], intro["y"] + intro["height"])
        self.assert_no_horizontal_overflow()
        layout.get_by_role("button", name="Auto").click()
        normal = article.bounding_box()
        self.assertGreater(overview.bounding_box()["x"], normal["x"] + normal["width"])
        expect(other.locator("html")).to_have_attribute("data-layout", "auto")

    def test_saved_rotation_override_no_longer_turns_or_crops_the_page(self):
        self.page.evaluate("""() => {
          localStorage.setItem("orientation", "landscape");
          localStorage.setItem("layout", "tablet");
          localStorage.setItem("theme", "reader");
        }""")
        self.page.add_init_script("""
            window.rotationRequests = [];
            Object.defineProperty(screen, "orientation", {value: {
              lock: async value => rotationRequests.push(value),
              unlock: () => rotationRequests.push("unlock")
            }});
        """)
        self.page.set_viewport_size({"width": 930, "height": 1240})
        lesson = load_course_catalog().lessons[0]
        self.page.goto(self.live_server_url + reverse("study:course_lesson", args=[lesson.slug]))
        self.page.locator("[data-nav-more] summary").click()
        expect(self.page.get_by_role("group", name="Orientation")).to_have_count(0)
        expect(self.page.get_by_role("button", name="Tablette", pressed=True)).to_be_visible()
        self.page.keyboard.press("Escape")
        self.assertIsNone(self.page.evaluate("localStorage.getItem('orientation')"))
        for width, height in ((930, 1240), (1240, 930), (390, 844)):
            self.page.set_viewport_size({"width": width, "height": height})
            expect(self.page.locator("html")).to_have_css("transform", "none")
            self.assertAlmostEqual(self.page.locator("header.nav").bounding_box()["width"], width, delta=1)
            self.assert_no_horizontal_overflow()
        self.assertEqual(self.page.evaluate("rotationRequests"), [])

    def test_reader_settings_resize_text_not_controls_and_remember_the_choice(self):
        self.page.set_viewport_size({"width": 320, "height": 568})
        sujet = factories.make_writing_sujet()
        self.page.goto(self.live_server_url + reverse(
            "study:writing_sujet_detail", args=["ee", "tache-1", sujet.pk],
        ))
        toggle = self.page.locator("[data-nav-toggle]")
        account = self.page.locator("[data-nav-more] summary")
        toggle.click()
        account.click()
        settings = self.page.get_by_role("button", name="Réglages de lecture", exact=True)
        expect(settings).to_be_hidden()
        self.page.get_by_role("button", name="Liseuse", exact=True).click()
        text = self.page.locator(".t1-response__body p").first
        typography = """el => {
          const style = getComputedStyle(el), size = parseFloat(style.fontSize);
          return [size, parseFloat(style.lineHeight) / size];
        }"""
        normal, spacing = text.evaluate(typography)
        height = toggle.bounding_box()["height"]
        settings.tap()
        dialog = self.page.get_by_role("dialog", name="Réglages de lecture")
        expect(dialog).to_be_in_viewport(ratio=0.99)
        dialog.get_by_role("button", name="Très grand").tap()
        dialog.get_by_role("button", name="Aéré").tap()
        dialog.get_by_role("button", name="Désactivé").tap()
        dialog.get_by_role("button", name="Fermer les réglages de lecture").tap()
        expect(toggle).to_be_focused()
        enlarged, leading = text.evaluate(typography)
        self.assertGreater(enlarged, normal)
        self.assertGreater(leading, spacing)
        self.assertEqual(toggle.bounding_box()["height"], height)
        self.assert_no_horizontal_overflow()
        self.page.reload()
        self.assertEqual(text.evaluate(typography), [enlarged, leading])
        self.page.touchscreen.tap(314, 340)
        self.assertEqual(self.page.evaluate("scrollY"), 0)

    def test_reader_edge_taps_and_paragraph_resume_preserve_selection_and_deep_links(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        response = "\n\n".join(f"Étape {i} : on reprend notre balade au bord de la mer." for i in range(32))
        sujet = factories.make_writing_sujet(task, order=1, versions=(response,))
        other = factories.make_writing_sujet(task, order=2, versions=(response,))
        urls = [self.live_server_url + reverse(
            "study:writing_sujet_detail", args=["ee", task.slug, item.pk],
        ) for item in (sujet, other)]
        self.page.goto(urls[0])
        self.page.touchscreen.tap(382, 420)
        self.assertEqual(self.page.evaluate("scrollY"), 0)
        self.page.evaluate("localStorage.setItem('theme', 'reader')")
        self.page.reload()
        self.page.touchscreen.tap(382, 420)
        step = self.page.evaluate("scrollY")
        self.assertGreater(step, 600)
        self.assertLess(step, 844 - self.page.locator("header.nav").bounding_box()["height"])
        self.page.touchscreen.tap(195, 420)
        self.assertEqual(self.page.evaluate("scrollY"), step)
        self.page.touchscreen.tap(8, 420)
        self.assertEqual(self.page.evaluate("scrollY"), 0)

        paragraph = self.page.locator(".t1-response__body p").nth(14)
        paragraph.evaluate("""p => new Promise(resolve => {
          window.addEventListener("scroll", () => resolve(), {once: true});
          scrollBy(0, p.getBoundingClientRect().top - document.querySelector("header.nav").offsetHeight - 12);
        })""")
        before = self.page.evaluate("scrollY")
        paragraph.evaluate("p => getSelection().selectAllChildren(p)")
        self.page.touchscreen.tap(382, 420)
        self.assertEqual(self.page.evaluate("scrollY"), before)
        self.page.goto(urls[1])
        self.assertEqual(self.page.evaluate("scrollY"), 0)
        self.page.set_viewport_size({"width": 540, "height": 720})
        self.page.goto(urls[0] + "#ee-writing-subject-title")
        expect(self.page.locator("#ee-writing-subject-title")).to_be_in_viewport()
        self.page.goto(urls[1])
        self.page.goto(urls[0])
        expect(paragraph).to_be_in_viewport()
        top = self.page.locator("header.nav").bounding_box()["height"]
        self.assertGreaterEqual(paragraph.bounding_box()["y"], top)
        self.assertLess(paragraph.bounding_box()["y"], top + 40)

    def test_account_avatar_stays_circular_across_themes_and_responsive_layouts(self):
        for width in (320, 390, 760, 761, 1183):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.page.goto(self.live_server_url + "/")
            toggle = self.page.get_by_role("button", name="Ouvrir le menu")
            if toggle.is_visible():
                toggle.click()
            avatar = self.page.locator(".nav__avatar")
            summary = self.page.locator(".nav__more > summary")
            expect(avatar).to_be_visible()
            expect(avatar).to_have_text("B")
            for theme in ("light", "dark", "reader", "reader-dark"):
                self.page.evaluate(
                    "theme => { document.documentElement.dataset.theme = theme; }", theme,
                )
                for opened in (False, True):
                    with self.subTest(width=width, theme=theme, opened=opened):
                        if opened:
                            summary.click()
                        styles = avatar.evaluate(
                            """element => {
                              const style = getComputedStyle(element);
                              const {width, height} = element.getBoundingClientRect();
                              return {
                                width, height, color: style.color,
                                radii: [
                                  style.borderTopLeftRadius, style.borderTopRightRadius,
                                  style.borderBottomRightRadius, style.borderBottomLeftRadius,
                                ].map(radius => radius.endsWith("%")
                                  ? parseFloat(radius) * width / 100 : parseFloat(radius)),
                              };
                            }"""
                        )
                        self.assertGreater(styles["width"], 0)
                        self.assertAlmostEqual(styles["width"], styles["height"], delta=0.01)
                        expected_ink = "rgb(0, 0, 0)" if theme == "reader-dark" else "rgb(255, 255, 255)"
                        self.assertEqual(styles["color"], expected_ink)
                        for radius in styles["radii"]:
                            self.assertGreaterEqual(radius, styles["width"] / 2)
                        if opened:
                            expect(self.page.locator(".nav__menu").get_by_role(
                                "link", name="Réglages", exact=True,
                            )).to_be_visible()
                    if opened:
                        summary.click()
                self.assert_no_horizontal_overflow()

    @override_settings(DEBUG=False)
    def test_unknown_url_uses_custom_not_found_page(self):
        self.page.set_viewport_size({"width": 320, "height": 568})

        response = self.page.goto(
            self.live_server_url + "/chemin-introuvable/"
        )

        self.assertEqual(response.status, 404)
        self.page.get_by_role(
            "heading",
            name="Cette page n’existe pas",
        ).wait_for()
        self.page.locator(
            '.not-found-page__icon .ui-icon[data-icon="compass"]'
        ).wait_for()
        self.page.get_by_role(
            "link",
            name="Retour à l’accueil",
        ).wait_for()
        self.assert_no_horizontal_overflow()

    def test_dynamic_content_icons_load_from_the_svg_sprite(self):
        self.page.goto(
            self.live_server_url
            + reverse(
                "study:task_detail",
                args=[self.part.slug, self.task.slug],
            )
        )

        icon = self.page.locator(".title-with-icon__glyph .ui-icon")
        icon.wait_for()
        use = icon.locator("use")
        self.assertTrue(
            use.get_attribute("href").endswith(
                f"#icon-{self.task.icon}"
            )
        )
        self.assertTrue(
            use.evaluate(
                """
                element => {
                  const box = element.getBBox();
                  return box.width > 0 && box.height > 0;
                }
                """
            )
        )
        self.assertEqual(icon.get_attribute("data-icon"), self.task.icon)
        self.assertNotEqual(
            icon.evaluate("element => getComputedStyle(element).color"),
            self.page.locator(
                ".title-with-icon > span:last-child"
            ).evaluate("element => getComputedStyle(element).color"),
        )
        self.assertEqual(
            self.page.locator(".task-hero").evaluate(
                "element => getComputedStyle(element).backgroundColor"
            ),
            "rgba(0, 0, 0, 0)",
        )
        self.assertEqual(
            self.page.locator(".task-nav a.is-active").evaluate(
                "element => getComputedStyle(element).backgroundColor"
            ),
            "rgba(0, 0, 0, 0)",
        )
        self.assertEqual(
            self.page.locator(".task-nav a.is-active").evaluate(
                "element => getComputedStyle(element).borderBottomWidth"
            ),
            "3px",
        )

    def test_work_school_models_and_equivalents_show_matching_questions_notes_and_pistes(self):
        from study.tests.test_tache_two_work_school_review import REVIEWED_GROUPS

        self.assert_reviewed_eo2_models_render(REVIEWED_GROUPS, 47)

    def test_friend_study_career_question_matches_on_detail_practice_and_pistes(self):
        self.assert_reviewed_eo2_models_render({"friend-planned-canadian-studies"}, 1)

    def test_student_survey_commute_and_two_leisure_questions_match_on_detail_and_practice(self):
        self.assert_reviewed_eo2_models_render({"french-class-survey-francophone-student"}, 1)

    def test_university_session_extent_question_matches_on_detail_practice_and_pistes(self):
        self.assert_reviewed_eo2_models_render({"calgary-university-adult-language-courses"}, 1)

    def test_work_comparison_closing_matches_all_four_subjects_and_practice(self):
        self.assert_reviewed_eo2_models_render({"canadian-work-hours-home-country-comparison"}, 4)

    def test_daily_duties_question_matches_both_subjects_and_practice(self):
        self.assert_reviewed_eo2_models_render({"former-colleague-new-job-to-change-employment"}, 2)

    def open_eo2_language_fixture(self, *, prepared=True):
        from pathlib import Path
        import tempfile
        from study.tests.test_eo2_question_languages import fixture_manifest
        from study.expression.eo.tache_2.languages import empty_manifest

        self._import_eo_tache_two_content()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / "questions.en.json"
        path.write_text(json.dumps(fixture_manifest() if prepared else empty_manifest(), ensure_ascii=False))
        self.enterContext(override_settings(EO2_QUESTION_TRANSLATIONS_PATH=path))
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="tache2:avril:batch-01:subject-05",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        return prompt

    def test_eo2_leisure_themes_show_saved_english_on_detail_and_practice(self):
        from unittest.mock import patch
        from study.catalogue import registry as catalogue
        from study.expression.eo.tache_2.languages import fingerprint, manifest

        self._import_eo_tache_two_content()
        requested = {
            "voyages", "sport", "arts-loisirs", "fetes", "escapades-tourisme",
            "culture-medias", "spectacles-festivals", "loisirs-clubs-jeux",
        }
        _, themes = catalogue.tache_two_subject_themes()
        saved = manifest()["groups"]
        seen = set()
        with patch("study.translations.service.urllib.request.urlopen") as provider:
            for key, dialogue in catalogue.tache_two_dialogues().items():
                if themes[key] not in requested or themes[key] in seen:
                    continue
                seen.add(themes[key])
                with self.subTest(theme=themes[key]):
                    prompt = Prompt.objects.select_related("theme__task__part").get(content_key=key)
                    expected = [
                        saved[dialogue.group][fingerprint(question.question)]["english"]
                        for question in dialogue.questions
                    ]
                    self.page.goto(self.live_server_url + prompt_detail_url(prompt))
                    root = self.page.locator("[data-eo2-language]")
                    expect(root).to_have_attribute("data-eo2-language-ready", "true")
                    root.get_by_role("button", name="Français", exact=True).click()
                    expect(root.locator("[data-eo2-french]:visible")).to_have_count(8)
                    root.get_by_role("button", name="Anglais", exact=True).click()
                    expect(root.locator("[data-eo2-english]:visible")).to_have_text(expected)
                    self.page.goto(self.live_server_url + review_url({
                        "part": "eo", "task": "tache-2", "kind": "spine",
                        "response": prompt.response_id, "prompt": prompt.pk,
                    }))
                    self.page.wait_for_load_state("networkidle")
                    self.page.locator("#reveal").click()
                    back = self.page.locator("#card-back")
                    expect(back.locator("[data-eo2-english]:visible")).to_have_text(expected)
        provider.assert_not_called()
        self.assertEqual(seen, requested)

    def test_eo2_global_and_question_language_pills_remember_only_the_global_choice(self):
        prompt = self.open_eo2_language_fixture()
        root = self.page.locator("[data-eo2-language]")
        controls = root.locator("[data-eo2-language-controls]")
        numbers = root.locator("[data-eo2-question-toggle]")
        expect(numbers.first.locator("span")).to_have_text(["FR", "AN"])
        root.locator(".eo2-dialogue__number").first.click()
        expect(controls.get_by_role("button")).to_have_text(["AN", "FR"])
        expect(root.locator("[data-eo2-french]:visible")).to_have_count(8)
        expect(root.locator("[data-eo2-english]:visible")).to_have_count(0)
        expect(root.locator("[data-eo2-language-status]")).to_be_hidden()
        before = list(Card.objects.filter(user=self.user, response=prompt.response).values())
        numbers.first.click()
        expect(root.locator("[data-eo2-english]:visible")).to_have_count(1)
        expect(root.locator("[data-eo2-french]:visible")).to_have_count(7)
        numbers.first.click()
        expect(root.locator("[data-eo2-french]:visible")).to_have_count(8)
        controls.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo2-english]:visible")).to_have_count(8)
        expect(root.locator("[data-eo2-language-status]")).to_be_hidden()
        numbers.nth(2).focus()
        numbers.nth(2).press("Space")
        expect(root.locator("[data-eo2-english]:visible")).to_have_count(7)
        expect(root.locator("[data-eo2-language-status]")).to_contain_text("Personnalisé")
        expect(root.locator("[data-eo2-language-status]")).to_be_visible()
        self.assertEqual(list(Card.objects.filter(user=self.user, response=prompt.response).values()), before)
        self.assertFalse(Annotation.objects.filter(user=self.user).exists())
        self.page.reload()
        expect(root.locator("[data-eo2-english]:visible")).to_have_count(8)
        self.page.goto(self.live_server_url + review_url({
            "part": "eo", "task": "tache-2", "kind": "spine",
            "response": prompt.response_id, "prompt": prompt.pk,
        }))
        self.page.wait_for_load_state("networkidle")
        self.page.locator("#reveal").click()
        back = self.page.locator("#card-back")
        expect(back).to_be_visible()
        expect(back.locator("[data-eo2-language]")).to_have_attribute("data-eo2-language-ready", "true")
        expect(back.locator("[data-eo2-english]:visible")).to_have_count(8)
        button = back.locator("[data-eo2-question-toggle]").first
        button.focus()
        button.press("Enter")
        expect(back).to_be_visible()
        expect(back.locator("[data-eo2-french]:visible")).to_have_count(1)
        back.get_by_role("button", name="Français", exact=True).click()
        expect(back.locator("[data-eo2-french]:visible")).to_have_count(8)
        self.assert_no_horizontal_overflow()

    def test_eo2_language_control_waits_for_a_progressively_inserted_dialogue(self):
        self.open_eo2_language_fixture()
        self.page.evaluate("""() => {
          const original = document.querySelector("[data-eo2-language]");
          const html = original.innerHTML;
          localStorage.setItem("heureux.eo2.questionLanguage", "en");
          window.dispatchEvent(new StorageEvent("storage", {
            key: "heureux.eo2.questionLanguage", newValue: "en"
          }));
          const root = document.createElement("div");
          root.dataset.eo2Language = "";
          root.dataset.eo2LanguageReady = "true";
          root.dataset.eo2LanguageTotal = "8";
          root.dataset.languageProgressiveTest = "";
          document.getElementById("main").append(root);
          setTimeout(() => {
            const fragment = document.createElement("div");
            fragment.innerHTML = html;
            fragment.querySelector("[data-eo2-language-controls]").hidden = true;
            const pending = Array.from(fragment.querySelectorAll("[data-tache-two-question]")).slice(1);
            pending.forEach(row => row.remove());
            root.innerHTML = fragment.innerHTML;
            setTimeout(() => {
              const list = root.querySelector(".eo2-dialogue__questions");
              pending.forEach(row => list.append(row));
            }, 25);
          }, 25);
        }""")
        root = self.page.locator("[data-language-progressive-test]")
        expect(root.locator("[data-eo2-language-controls]")).to_be_visible()
        expect(root.locator("[data-eo2-english]:visible")).to_have_count(8)

    def test_eo2_unprepared_translations_keep_french_and_explain_disabled_controls(self):
        self.open_eo2_language_fixture(prepared=False)
        root = self.page.locator("[data-eo2-language]")
        expect(root.locator("[data-eo2-french]:visible")).to_have_count(8)
        expect(root.locator("[data-eo2-english]")).to_have_count(0)
        expect(root.get_by_role("button", name="Anglais", exact=True)).to_be_disabled()
        expect(root.locator("[data-eo2-question-toggle]:disabled")).to_have_count(8)
        expect(root.locator("[data-eo2-language-status]")).to_contain_text("indisponible")
        expect(root.locator("[data-eo2-language-status]")).to_be_visible()
        self.page.evaluate('localStorage.setItem("heureux.eo2.questionLanguage", "en")')
        self.page.reload()
        expect(root.locator("[data-eo2-french]:visible")).to_have_count(8)
        expect(root.get_by_role("button", name="Français", exact=True)).to_have_attribute("aria-pressed", "true")

    def test_eo2_french_multi_question_selection_excludes_hidden_english(self):
        self.open_eo2_language_fixture()
        root = self.page.locator("[data-eo2-language]")
        first = root.locator("[data-eo2-french]").nth(0).text_content()
        second = root.locator("[data-eo2-french]").nth(1).text_content()
        root.evaluate("""root => {
          const questions = root.querySelectorAll("[data-eo2-french]");
          const range = document.createRange();
          range.setStart(questions[0], 0);
          range.setEnd(questions[1], questions[1].childNodes.length);
          const selection = getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          document.dispatchEvent(new Event("selectionchange"));
        }""")
        self.page.locator("[data-highlight-selection]").click()
        expect(root.locator("mark.user-highlight").first).to_be_visible()
        mark = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        self.assertIn(first, mark.quote)
        self.assertIn(second, mark.quote)
        self.assertNotIn("English test-only", mark.quote)
        self.assertNotIn("FRAN", mark.quote)

    def test_eo2_language_controls_without_javascript_leave_french_readable(self):
        prompt = self.open_eo2_language_fixture()
        context = self.browser.new_context(java_script_enabled=False, service_workers="block")
        try:
            context.add_cookies(self.context.cookies())
            page = context.new_page()
            page.goto(self.live_server_url + prompt_detail_url(prompt))
            root = page.locator("[data-eo2-language]")
            expect(root.locator("[data-eo2-french]:visible")).to_have_count(8)
            expect(root.locator("[data-eo2-english]:visible")).to_have_count(0)
            expect(root.locator("[data-eo2-language-controls]")).to_be_hidden()
        finally:
            context.close()

    def test_eo2_english_view_keeps_canonical_french_highlights_and_saved_notes(self):
        self.open_eo2_language_fixture()
        root = self.page.locator(".tache-two-question-section")
        canonical_text = """root => {
          const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
            acceptNode: node => node.parentElement.closest("[data-annotation-exclude]")
              ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT
          });
          let text = "", node;
          while ((node = walker.nextNode())) text += node.data;
          return text;
        }"""
        before = root.evaluate(canonical_text)
        question = root.locator("[data-eo2-french]").first
        quote = question.text_content()
        question.evaluate("""node => {
          const range = document.createRange();
          range.selectNodeContents(node);
          const selection = getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          document.dispatchEvent(new Event("selectionchange"));
        }""")
        self.page.locator("[data-highlight-selection]").click()
        expect(question.locator("mark.user-highlight")).to_have_text(quote)
        mark = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        mark.body = "Keep this French question note."
        mark.study_later = True
        mark.save(update_fields=["body", "study_later"])
        saved = Annotation.objects.filter(pk=mark.pk).values().get()
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo2-english]:visible")).to_have_count(8)
        expect(question.locator("mark.user-highlight")).to_be_hidden()
        self.assertEqual(root.evaluate(canonical_text), before)
        root.get_by_role("button", name="Français", exact=True).click()
        expect(question.locator(f'mark[data-highlight-id="{mark.pk}"]')).to_have_text(quote)
        self.page.reload()
        expect(question.locator(f'mark[data-highlight-id="{mark.pk}"]')).to_have_text(quote)
        self.assertEqual(Annotation.objects.filter(pk=mark.pk).values().get(), saved)
        self.assertEqual(root.evaluate(canonical_text), before)

    def test_eo2_prepared_catalogue_displays_real_saved_translations(self):
        from study.catalogue import registry as catalogue
        from study.expression.eo.tache_2.languages import fingerprint, manifest

        data = manifest()
        if not data["groups"]:
            self.skipTest("DeepL translations have not been prepared.")
        self._import_eo_tache_two_content()
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="tache2:avril:batch-01:subject-05",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator("[data-eo2-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        dialogue = catalogue.tache_two_dialogues()[prompt.content_key]
        expected = [
            data["groups"][dialogue.group][fingerprint(question.question)]["english"]
            for question in dialogue.questions
        ]
        expect(root.locator("[data-eo2-english]:visible")).to_have_text(expected)
        expect(root.locator("[data-eo2-french]:visible")).to_have_count(0)
        self.assert_no_horizontal_overflow()

    def test_eo2_read_control_is_compact_and_reads_or_reports_failure_clearly(self):
        from study.tests.french_audio_browser_tests import LOCAL_SPEECH

        self.context.add_init_script(LOCAL_SPEECH)
        self.open_eo2_language_fixture()
        read = self.page.locator(".tache-two-question-section__tools [data-read-aloud]")
        expect(read).to_have_count(1)
        expect(read).to_be_enabled()
        expect(self.page.locator(".answer-columns > [data-read-aloud]")).to_have_count(0)
        for width in (390, 1280):
            self.page.set_viewport_size({"width": width, "height": 900})
            box = read.bounding_box()
            self.assertLessEqual(box["width"], 40)
            self.assertAlmostEqual(box["width"], box["height"], delta=1)
            self.assert_no_horizontal_overflow()
        read.click()
        self.assertGreater(self.page.evaluate("__spoken.length"), 0)
        expect(read).to_have_attribute("aria-pressed", "true")
        read.click()
        expect(read).to_have_attribute("aria-pressed", "false")
        self.page.evaluate("() => speechSynthesis.speak = () => { throw new Error('test speech failure'); }")
        read.click()
        expect(self.page.locator("[data-narrator]")).to_be_visible()
        expect(self.page.locator("[data-narrator-status]")).to_contain_text("Lecture indisponible")
        self.page.evaluate("""() => speechSynthesis.speak = utterance => {
          window.__spoken.push({text: utterance.text});
        }""")
        count = self.page.evaluate("__spoken.length")
        read.click()
        self.assertGreater(self.page.evaluate("__spoken.length"), count)
        expect(read).to_have_attribute("aria-pressed", "true")

    def test_eo2_english_display_keeps_french_audio_and_does_not_send_translation_requests(self):
        from study.catalogue import registry as catalogue
        from study.tests.french_audio_browser_tests import LOCAL_SPEECH

        self.context.add_init_script(LOCAL_SPEECH)
        prompt = self.open_eo2_language_fixture()
        root = self.page.locator("[data-eo2-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        with mock.patch("study.translations.service.urllib.request.urlopen") as provider:
            self.page.get_by_role("button", name="Lire les questions en français", exact=True).click()
            self.page.evaluate("""() => {
              for (let i = 0; i < 100; i++) {
                const count = __utterances.length;
                const utterance = __utterances[count - 1];
                if (!utterance || !utterance.onend) break;
                utterance.onend();
                if (__utterances.length === count) break;
              }
            }""")
            spoken = " ".join(self.page.evaluate("__spoken.map(item => item.text)"))
            first = catalogue.tache_two_dialogues()[prompt.content_key].questions[0].question
            self.assertIn(first, spoken)
            self.assertEqual(spoken.count(first), 1)
            self.assertNotIn("English test-only", spoken)
            provider.assert_not_called()
        root.locator("[data-eo2-english]").first.evaluate("""node => {
          const range = document.createRange();
          range.selectNodeContents(node);
          const selection = getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          document.dispatchEvent(new Event("selectionchange"));
        }""")
        expect(self.page.locator("[data-selection-translate]")).to_be_visible()
        expect(self.page.locator("[data-highlight-selection]")).to_be_visible()

    def test_eo2_private_edits_and_outside_themes_never_get_unmatched_english(self):
        from dataclasses import asdict
        from study.catalogue import registry as catalogue
        from study.expression.eo.tache_2.dialogues import dialogue_response

        prompt = self.open_eo2_language_fixture()
        values = asdict(dialogue_response(catalogue.tache_two_dialogues()[prompt.content_key]))
        values.pop("is_personal")
        values["arguments"] = list(values["arguments"])
        values["arguments"][0]["idea"] = "Ma question privée non publiée ?"
        PersonalResponse.objects.create(
            user=self.user, response=prompt.response, source_prompt=prompt, **values,
        )
        self.page.reload()
        root = self.page.locator("[data-eo2-language]")
        expect(root.get_by_role("button", name="Anglais", exact=True)).to_be_disabled()
        expect(root.locator("[data-eo2-question-toggle]").first).to_be_disabled()
        expect(root.locator("[data-eo2-question-toggle]").nth(1)).to_be_enabled()
        expect(root.locator("[data-eo2-language-status]")).to_contain_text("indisponible")
        self.assertFalse(root.locator("[data-eo2-english]").filter(
            has_text="Ma question privée",
        ).count())
        _, mapping = catalogue.tache_two_subject_themes()
        key = next(key for key, theme in mapping.items() if theme == "transports")
        other = Prompt.objects.select_related("theme__task__part").get(content_key=key)
        self.page.goto(self.live_server_url + prompt_detail_url(other))
        expect(self.page.locator("[data-eo2-language]")).to_have_count(0)

    def test_transport_travel_models_and_equivalents_show_matching_questions_notes_and_pistes(self):
        from study.tests.transport_travel_review_fixtures import REVIEWED_GROUPS

        self.assert_reviewed_eo2_models_render(REVIEWED_GROUPS, 58)

    def other_subject_picker_pages(self):
        self._import_eo_tache_two_content()
        yield "eo2", reverse(
            "study:task_subject_detail",
            args=["eo", "tache-2", "janvier", 1, 1],
        )
        for tache, task in self._import_ee_writing_content().items():
            sujet = task.writing_sujets.filter(is_active=True).order_by("order", "pk").first()
            yield f"ee{tache}", reverse(
                "study:writing_sujet_detail", args=["ee", task.slug, sujet.pk],
            )
        _, task = self._import_ee_tache_three_content()
        prompt = Prompt.objects.filter(
            theme__task=task, is_active=True, response__is_active=True,
        ).select_related("theme__task__part").order_by("theme__order", "number", "pk").first()
        yield "ee3", prompt_detail_url(prompt)

    def test_other_subject_pickers_navigate_restore_history_and_keep_publication_mode(self):
        for scope, path in self.other_subject_picker_pages():
            for query in ("", "?deduplicate=0"):
                with self.subTest(scope=scope, query=query):
                    source_url = self.live_server_url + path + query
                    self.page.goto(source_url)
                    selects = self.page.locator("[data-subject-select]")
                    expect(selects).to_have_count(2)
                    options = selects.first.evaluate(
                        "select => Array.from(select.options, option => "
                        "({url: option.value, label: option.text}))",
                    )
                    selected_index = selects.first.evaluate("select => select.selectedIndex")
                    self.assertGreater(len(options), 1)
                    target_index = (selected_index + 1) % len(options)
                    target = options[target_index]
                    source_label = f"Sujet {selected_index + 1} sur {len(options)}"
                    for row in (0, 1):
                        navigation = self.page.locator(".prompt-nav--subject").nth(row)
                        button = navigation.get_by_role(
                            "button", name="Choisir un sujet dans ce thème",
                        )
                        button.click()
                        menu = navigation.get_by_role("listbox")
                        expect(menu.get_by_role("option")).to_have_text(
                            [option["label"] for option in options],
                        )
                        expect(menu.get_by_role("group")).to_have_count(0)
                        self.page.keyboard.press("Escape")
                        expect(button).to_be_focused()
                        button.press("ArrowDown")
                        self.page.keyboard.press("Tab")
                        expect(menu).to_be_hidden()
                        button.click()
                        menu.get_by_role("option").nth(selected_index).click()
                        self.assertEqual(self.page.url, source_url)
                        if row == 0:
                            button.click()
                            menu.get_by_role("option").nth(target_index).click()
                        else:
                            button.press("ArrowDown")
                            self.page.keyboard.press("Home")
                            for _ in range(target_index):
                                self.page.keyboard.press("ArrowDown")
                            self.page.keyboard.press("Enter")
                        self.page.wait_for_url(self.live_server_url + target["url"])
                        expect(
                            self.page.locator(".prompt-nav__picker .custom-select__value"),
                        ).to_have_text([
                            f"Sujet {target_index + 1} sur {len(options)}",
                        ] * 2)
                        self.assertEqual(len(self.context.pages), 1)
                        self.page.go_back()
                        self.page.wait_for_url(source_url)
                        expect(
                            self.page.locator(".prompt-nav__picker .custom-select__value"),
                        ).to_have_text([source_label] * 2)
                        self.assertEqual(selects.evaluate_all(
                            "selects => selects.map(select => select.selectedIndex)",
                        ), [selected_index] * 2)

    def test_other_subject_pickers_fit_mobile_desktop_and_both_navigation_rows(self):
        for scope, path in self.other_subject_picker_pages():
            for width in (320, 1183):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.page.goto(self.live_server_url + path)
                for row in (0, 1):
                    with self.subTest(scope=scope, width=width, row=row):
                        navigation = self.page.locator(".prompt-nav--subject").nth(row)
                        button = navigation.get_by_role(
                            "button", name="Choisir un sujet dans ce thème",
                        )
                        button.click()
                        menu = navigation.get_by_role("listbox")
                        expect(menu).to_be_visible()
                        box = menu.bounding_box()
                        self.assertGreaterEqual(box["x"], 0)
                        self.assertLessEqual(box["x"] + box["width"], width)
                        self.assertGreaterEqual(box["y"], 0)
                        self.assertLessEqual(box["y"] + box["height"], 845)
                        self.assert_no_horizontal_overflow()
                        self.page.keyboard.press("Escape")
                        expect(button).to_be_focused()
                        expect(menu).to_be_hidden()

    def open_eo3_subject_picker(self):
        first = self.first.response.prompts.get(is_canonical=True)
        middle = self.second.response.prompts.get(is_canonical=True)
        later_family = factories.make_family("picker-later")
        later_family.order = first.family.order + 1
        later_family.save(update_fields=["order"])
        last = factories.make_response(
            theme=self.theme, family=later_family,
        ).prompts.get(is_canonical=True)
        questions = (
            "Les traditions font-elles partie de notre identité ?",
            "Les repas partagés permettent-ils de mieux comprendre une culture ?",
            "Faut-il voyager pour découvrir d'autres cultures, ou peut-on aussi "
            "les découvrir grâce aux livres, aux rencontres et aux échanges à distance ?",
        )
        for number, (prompt, question) in enumerate(zip((first, middle, last), questions), 1):
            prompt.number = number
            prompt.text = question
            prompt.save(update_fields=["number", "text"])
        other_theme = factories.make_theme("picker-other-theme", task=self.task)
        factories.make_response(theme=other_theme)
        inactive = factories.make_response(theme=self.theme)
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        self.page.goto(self.live_server_url + prompt_detail_url(middle))
        expect(self.page.locator("[data-subject-select]")).to_have_count(2)
        return first, middle, last

    def test_reader_keeps_subject_and_test_navigation_flat(self):
        self.page.set_viewport_size({"width": 930, "height": 1240})
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        sujets = [factories.make_writing_sujet(task, order=n) for n in (1, 2, 3)]
        tests = [factories.make_comprehension_test(number=n) for n in (1, 2, 3)]
        black, white = "rgb(0, 0, 0)", "rgb(255, 255, 255)"
        for path in (
            reverse("study:writing_sujet_detail", args=["ee", task.slug, sujets[1].pk]),
            reverse("study:comprehension_test", args=[tests[1].slug]),
        ):
            self.page.goto(self.live_server_url + path)
            row = self.page.locator(".prompt-nav").first
            picker = row.get_by_role("button")
            for theme, ink, paper in (("reader", black, white), ("reader-dark", white, black)):
                with self.subTest(path=path, theme=theme):
                    self.page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
                    self.assertGreaterEqual(row.evaluate(
                        "el => el.getBoundingClientRect().top - el.previousElementSibling.getBoundingClientRect().bottom",
                    ), 8)
                    for control in (row.locator('[rel="prev"]'), picker, row.locator('[rel="next"]')):
                        control.hover()
                        expect(control).to_have_css("background-color", paper)
                        expect(control).to_have_css("border-top", f"1px solid {ink}")
                        expect(control).to_have_css("transform", "none")
                        expect(control).to_have_css("box-shadow", "none")
                    self.page.keyboard.press("Tab")
                    for control in (picker, self.page.locator("main :is(.icon-button, .btn):visible").first):
                        control.focus()
                        expect(control).to_have_css("outline-style", "solid")
                        expect(control).to_have_css("box-shadow", "none")

    def test_eo3_subject_picker_groups_subthemes_and_navigates_in_the_same_tab(self):
        first, middle, last = self.open_eo3_subject_picker()
        navigation = self.page.locator(".prompt-nav--subject").first
        button = navigation.get_by_role("button", name="Choisir un sujet dans ce thème")
        expect(button).to_have_accessible_name("Choisir un sujet dans ce thème Sujet 2 sur 3")
        button.tap()
        menu = navigation.get_by_role("listbox", name="Choisir un sujet dans ce thème")
        expect(menu).to_be_visible()
        expect(menu.get_by_role("option")).to_have_text([
            f"Sujet {number} · {prompt.text}"
            for number, prompt in enumerate((first, middle, last), 1)
        ])
        expect(menu.get_by_role("group", name=first.family.name)).to_have_count(1)
        expect(menu.get_by_role("group", name=last.family.name)).to_have_count(1)
        expect(menu.locator('[aria-selected="true"]')).to_have_text(f"Sujet 2 · {middle.text}")

        menu.get_by_role("option", name=f"Sujet 3 · {last.text}", exact=True).tap()

        self.page.wait_for_url(self.live_server_url + prompt_detail_url(last))
        expect(self.page.locator("h1.detail-prompt")).to_have_text(last.text)
        expect(self.page.locator(".prompt-nav__picker .custom-select__value")).to_have_text(
            ["Sujet 3 sur 3", "Sujet 3 sur 3"],
        )
        self.assertEqual(len(self.context.pages), 1)

    def test_eo3_subject_picker_keyboard_preserves_publication_opt_out(self):
        first, middle, last = self.open_eo3_subject_picker()
        alias = Prompt.objects.create(
            content_key="test-prompt:picker-alias",
            response=middle.response,
            theme=self.theme,
            family=last.family,
            number=4,
            text="Une autre consigne pour le même sujet ?",
        )
        original_url = self.live_server_url + prompt_detail_url(alias) + "?deduplicate=0"
        self.page.goto(original_url)
        navigation = self.page.locator(".prompt-nav--subject").first
        button = navigation.get_by_role("button", name="Choisir un sujet dans ce thème")
        button.focus()
        self.page.keyboard.press("ArrowDown")
        expect(navigation.get_by_role("option")).to_have_count(4)
        self.page.keyboard.press("Escape")
        expect(button).to_be_focused()
        expect(button).to_have_attribute("aria-expanded", "false")
        button.press("ArrowDown")
        self.page.keyboard.press("Tab")
        expect(button).to_have_attribute("aria-expanded", "false")
        expect(navigation.get_by_role("listbox")).to_be_hidden()
        button.press("Enter")
        self.page.keyboard.press("End")
        self.page.keyboard.press("Enter")
        self.assertEqual(self.page.url, original_url)
        button.press("Enter")
        self.page.keyboard.press("ArrowUp")
        self.assertEqual(self.page.url, original_url)

        self.page.keyboard.press("Enter")

        self.page.wait_for_url(
            self.live_server_url + prompt_detail_url(last) + "?deduplicate=0",
        )
        expect(self.page.locator("h1.detail-prompt")).to_have_text(last.text)

    def test_eo3_subject_picker_fits_mobile_and_desktop_and_opens_up_at_the_bottom(self):
        self.open_eo3_subject_picker()
        for width in (320, 1183):
            self.page.set_viewport_size({"width": width, "height": 844})
            for row in (0, 1):
                with self.subTest(width=width, row=row):
                    navigation = self.page.locator(".prompt-nav--subject").nth(row)
                    button = navigation.get_by_role(
                        "button", name="Choisir un sujet dans ce thème",
                    )
                    boxes = [control.bounding_box() for control in (
                        navigation.locator('a[rel="prev"]'), button, navigation.locator('a[rel="next"]'),
                    )]
                    centers = [box["y"] + box["height"] / 2 for box in boxes]
                    self.assertLessEqual(max(centers) - min(centers), 1, f"Navigation wraps at {width}px: {boxes}")
                    for left, right in zip(boxes, boxes[1:]):
                        self.assertLessEqual(left["x"] + left["width"], right["x"])
                    button.click()
                    menu = navigation.get_by_role("listbox")
                    expect(menu).to_be_visible()
                    box = menu.bounding_box()
                    self.assertGreaterEqual(box["x"], 0)
                    self.assertLessEqual(box["x"] + box["width"], width)
                    self.assertGreaterEqual(box["y"], 0)
                    self.assertLessEqual(box["y"] + box["height"], 845)
                    self.assert_no_horizontal_overflow()
                    self.page.keyboard.press("Escape")
                    expect(button).to_be_focused()
                    expect(menu).to_be_hidden()

    def test_eo3_subject_picker_restores_both_rows_after_back_navigation(self):
        first, middle, last = self.open_eo3_subject_picker()
        source_url = self.page.url
        destination = self.live_server_url + prompt_detail_url(last)
        for row in (0, 1):
            for attempt in range(2):
                with self.subTest(row=row, attempt=attempt):
                    navigation = self.page.locator(".prompt-nav--subject").nth(row)
                    navigation.get_by_role(
                        "button", name="Choisir un sujet dans ce thème",
                    ).click()
                    navigation.get_by_role(
                        "option", name=f"Sujet 3 · {last.text}", exact=True,
                    ).click()
                    self.page.wait_for_url(destination)
                    self.page.go_back()
                    self.page.wait_for_url(source_url)
                    expect(self.page.locator("h1.detail-prompt")).to_have_text(middle.text)
                    expect(
                        self.page.locator(".prompt-nav__picker .custom-select__value"),
                    ).to_have_text(["Sujet 2 sur 3", "Sujet 2 sur 3"])
        self.page.evaluate("""() => {
          window.__subjectPickerChanges = 0;
          document.querySelectorAll("[data-subject-select]").forEach(select => {
            select.selectedIndex = 2;
            const wrapper = select.closest(".custom-select");
            wrapper.querySelector(".custom-select__value").textContent = "Stale subject";
            wrapper.querySelectorAll("[role='option']").forEach((option, index) => {
              option.setAttribute("aria-selected", index === 2 ? "true" : "false");
            });
            select.addEventListener("change", () => { window.__subjectPickerChanges++; });
          });
          window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true}));
        }""")
        self.assertEqual(self.page.url, source_url)
        self.assertEqual(self.page.evaluate("window.__subjectPickerChanges"), 0)
        self.assertEqual(self.page.locator("[data-subject-select]").evaluate_all(
            "selects => selects.map(select => select.selectedIndex)",
        ), [1, 1])
        expect(self.page.locator(".prompt-nav__picker .custom-select__value")).to_have_text(
            ["Sujet 2 sur 3", "Sujet 2 sur 3"],
        )
        expect(self.page.locator(
            '.prompt-nav__picker [role="option"][aria-selected="true"]',
        )).to_have_text([f"Sujet 2 · {middle.text}", f"Sujet 2 · {middle.text}"])

    def open_eo3_language_response(self, key="culture:p30"):
        self._import_eo_tache_three_content()
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(content_key=key)
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        expect(self.page.locator("[data-eo3-language-controls]")).to_be_visible()
        return prompt

    def select_language_range(self, root, first, last):
        root.evaluate("""(root, selectors) => {
          const first = root.querySelector(selectors[0]);
          const last = root.querySelector(selectors[1]);
          const range = document.createRange();
          range.setStart(first, 0);
          range.setEnd(last, last.childNodes.length);
          const selection = getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          document.dispatchEvent(new Event("selectionchange"));
        }""", [first, last])

    def test_eo3_french_block_boundary_selection_keeps_all_annotation_tools(self):
        self.context.add_init_script("""
          Object.defineProperty(navigator, "clipboard", {
            configurable: true, value: {writeText: text => {
              window.__copiedResponse = text;
              return Promise.resolve();
            }}
          });
        """)
        self.open_eo3_language_response("culture:p16")
        root = self.page.locator("[data-eo3-language]")
        french = root.locator("[data-eo3-french$='-exemple']").last
        quote = french.text_content()
        french.evaluate("""node => {
          const english = node.nextElementSibling;
          if (!english.matches("[data-eo3-english][hidden]")) {
            throw new Error("Expected the hidden English counterpart.");
          }
          const range = document.createRange();
          range.setStartBefore(node);
          range.setEndAfter(english);
          const selection = getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          document.dispatchEvent(new Event("selectionchange"));
        }""")
        expect(self.page.locator("[data-copy-selection]")).to_be_visible()
        expect(self.page.locator("[data-note-selection]")).to_be_visible()
        expect(self.page.locator("[data-translate-note-selection]")).to_be_visible()
        self.page.locator("[data-copy-selection]").click()
        self.page.wait_for_function(
            "expected => window.__copiedResponse === expected", arg=quote,
        )
        self.page.locator("[data-highlight-selection]").click()
        expect(french.locator("mark.user-highlight")).to_have_text(quote)
        saved = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        self.assertEqual(saved.quote, quote)
        self.assertFalse(saved.source_key.startswith("english:"))

    def test_eo2_english_selection_offers_its_own_persistent_highlight(self):
        self.open_eo2_language_fixture()
        root = self.page.locator("[data-eo2-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        english = root.locator("[data-eo2-english]").first
        quote = english.text_content()
        self.select_prompt(target=english)
        expect(self.page.locator("[data-note-selection]")).to_be_hidden()
        expect(self.page.locator("[data-translate-note-selection]")).to_be_hidden()
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_text(quote)
        saved = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        self.assertEqual(saved.quote, quote)
        self.assertTrue(saved.source_key.startswith("english:eo2:"))
        self.assertEqual(saved.response_anchor, {})
        self.page.reload()
        expect(english.locator(f'mark[data-highlight-id="{saved.pk}"]')).to_have_text(quote)
        root.get_by_role("button", name="Français", exact=True).click()
        expect(root.locator("[data-eo2-french] mark.user-highlight")).to_have_count(0)
        root.get_by_role("button", name="Anglais", exact=True).click()
        self.select_prompt(target=english)
        expect(self.page.locator("[data-highlight-selection]")).to_have_attribute(
            "aria-label", "Unhighlight selected text",
        )
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_count(0)
        self.assertFalse(Annotation.objects.filter(pk=saved.pk).exists())

    def test_eo2_english_pointer_selection_can_be_highlighted_without_translating(self):
        self.open_eo2_language_fixture()
        root = self.page.locator("[data-eo2-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        english = root.locator("[data-eo2-english]").first
        english.scroll_into_view_if_needed()
        box = english.bounding_box()
        y = box["y"] + min(12, box["height"] / 2)
        with mock.patch("study.views.notes._deepl_translation") as provider:
            self.page.mouse.move(box["x"] + 4, y)
            self.page.mouse.down()
            self.page.mouse.move(box["x"] + min(box["width"] - 8, 190), y, steps=8)
            self.page.mouse.up()
            expect(self.page.locator("[data-highlight-selection]")).to_be_visible()
            selected = self.page.evaluate("getSelection().toString().trim()")
            self.assertTrue(selected)
            self.page.locator("[data-highlight-selection]").click()
            expect(english.locator("mark.user-highlight")).to_have_text(selected)
            self.assertEqual(Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT).quote, selected)
            provider.assert_not_called()

    def test_eo2_english_range_spans_questions_without_including_hidden_french(self):
        self.open_eo2_language_fixture()
        root = self.page.locator("[data-eo2-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        first = "[data-tache-two-question]:nth-child(1) [data-eo2-english]"
        last = "[data-tache-two-question]:nth-child(2) [data-eo2-english]"
        expected = " ".join((root.locator(first).text_content(), root.locator(last).text_content()))
        self.select_prompt(start=0, end=18, target=root.locator(first))
        self.page.locator("[data-highlight-selection]").click()
        expect(root.locator(first).locator("mark.user-highlight")).to_have_count(1)
        previous = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        self.select_language_range(root, first, last)
        self.page.locator("[data-highlight-selection]").click()
        expect(root.locator("[data-eo2-english] mark.user-highlight")).to_have_count(2)
        saved = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        self.assertEqual(saved.pk, previous.pk)
        self.assertEqual(" ".join(saved.quote.split()), expected)
        self.assertTrue(saved.source_key.startswith("english:eo2:"))
        expect(root.locator("[data-eo2-french] mark.user-highlight")).to_have_count(0)
        self.page.reload()
        expect(root.locator("[data-eo2-english] mark.user-highlight")).to_have_count(2)

    def test_eo3_english_range_spans_blocks_without_including_hidden_french(self):
        self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        first = '[data-eo3-english="argument-1-developpement"]'
        last = '[data-eo3-english="argument-1-exemple"]'
        expected = " ".join((root.locator(first).text_content(), root.locator(last).text_content()))
        self.select_prompt(start=0, end=18, target=root.locator(first))
        self.page.locator("[data-highlight-selection]").click()
        expect(root.locator(first).locator("mark.user-highlight")).to_have_count(1)
        previous = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        self.select_language_range(root, first, last)
        self.page.locator("[data-highlight-selection]").click()
        expect(root.locator("[data-eo3-english] mark.user-highlight")).to_have_count(2)
        saved = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        self.assertEqual(saved.pk, previous.pk)
        self.assertEqual(" ".join(saved.quote.split()), expected)
        self.assertTrue(saved.source_key.startswith("english:eo3:"))
        expect(root.locator("[data-eo3-french] mark.user-highlight")).to_have_count(0)
        self.page.reload()
        expect(root.locator("[data-eo3-english] mark.user-highlight")).to_have_count(2)

    def test_eo3_mixed_visible_languages_cannot_reuse_a_previous_french_selection(self):
        self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        self.select_prompt(target=root.locator('[data-eo3-french="introduction"]'))
        root.locator('[data-eo3-section-toggle="argument-1-developpement"]').click()
        self.select_language_range(
            root, '[data-eo3-english="argument-1-developpement"]',
            '[data-eo3-french="argument-1-exemple"]',
        )
        expect(self.page.locator("[data-copy-selection]")).to_be_visible()
        expect(self.page.locator("[data-highlight-selection]")).to_be_hidden()
        expect(self.page.locator("[data-note-selection]")).to_be_hidden()
        expect(self.page.locator("[data-translate-note-only-selection]")).to_be_hidden()
        expect(self.page.locator("[data-translate-note-selection]")).to_be_hidden()
        self.assertIsNone(self.page.evaluate("window.HeureuxNotes.captureSelection()"))
        for shortcut in ("h", "n", "s", "d"):
            self.page.keyboard.press(shortcut)
        self.assertFalse(Annotation.objects.exists())

    def test_eo3_english_highlight_reply_preserves_a_new_french_selection(self):
        self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        english = root.locator('[data-eo3-english="argument-1-exemple"]')
        quote = english.text_content()[:32].strip()
        self.hold_direct_note_reply(kind="highlight")
        self.select_prompt(start=0, end=32, target=english)
        self.page.locator("[data-highlight-selection]").click()
        self.page.wait_for_function("() => typeof window.__releaseDirectNoteReply === 'function'")
        root.get_by_role("button", name="Français", exact=True).click()
        french = root.locator('[data-eo3-french="argument-2-developpement"]')
        self.select_prompt(start=0, end=28, target=french)
        selected = self.page.evaluate("getSelection().toString()")
        self.page.evaluate("window.__releaseDirectNoteReply()")
        expect(self.page.locator("[data-annotation-toast]")).to_have_text("Passage surligné.")
        self.assertEqual(self.page.evaluate("getSelection().toString()"), selected)
        expect(root.locator("[data-eo3-french] mark.user-highlight")).to_have_count(0)
        saved = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        self.assertEqual(saved.quote, quote)
        self.assertTrue(saved.source_key.startswith("english:eo3:"))
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(english.locator(f'mark[data-highlight-id="{saved.pk}"]')).to_have_text(quote)

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="The saved French passage.")
    def test_eo3_english_selection_survives_a_background_french_translation_note(self, provider):
        self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        french = root.locator('[data-eo3-french="argument-1-exemple"]')
        quote = french.text_content()
        self.hold_direct_note_reply()
        self.select_prompt(target=french)
        self.page.locator("[data-translate-note-selection]").click()
        self.page.wait_for_function("() => typeof window.__releaseDirectNoteReply === 'function'")
        root.get_by_role("button", name="Anglais", exact=True).click()
        english = root.locator('[data-eo3-english="argument-2-exemple"]')
        self.select_prompt(start=0, end=28, target=english)
        selected = self.page.evaluate("getSelection().toString()")
        self.page.evaluate("window.__releaseDirectNoteReply()")
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné.",
        )
        self.assertEqual(self.page.evaluate("getSelection().toString()"), selected)
        expect(self.page.locator("[data-translate-note-selection]")).to_be_hidden()
        expect(self.page.locator("[data-highlight-selection]")).to_be_visible()
        expect(french.locator("mark.user-highlight")).to_have_text(quote)
        expect(french.locator("mark.user-highlight")).to_be_hidden()
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_text(selected.strip())
        translated = Annotation.objects.get(
            kind=AnnotationKind.HIGHLIGHT, source_key__startswith="english:eo3:",
        )
        self.assertEqual(translated.quote, selected.strip())
        self.assertEqual(Annotation.objects.get(kind=AnnotationKind.NOTE).quote, quote)
        provider.assert_called_once_with(quote, "test:fx")

    def test_eo3_english_highlight_does_not_move_to_a_revised_translation(self):
        from study.expression.eo.tache_3.languages import fingerprint, manifest, public_fields, scoped_models

        prompt = self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        english = root.locator('[data-eo3-english="introduction"]')
        self.select_prompt(target=english)
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_count(1)
        saved = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        before = Annotation.objects.filter(pk=saved.pk).values().get()
        original_key = root.get_attribute("data-annotation-english-source-key")
        model = scoped_models()[prompt.response.semantic_group]
        data = manifest()
        rows = dict(data["groups"][model.group])
        digest = fingerprint(public_fields(model)["introduction"])
        rows[digest] = {**rows[digest], "english": "Updated English version: " + rows[digest]["english"]}
        updated = {**data, "groups": {**data["groups"], model.group: rows}}
        with mock.patch("study.expression.eo.tache_3.languages.manifest", return_value=updated):
            self.page.reload()
            expect(english).to_contain_text("Updated English version:")
            self.assertNotEqual(root.get_attribute("data-annotation-english-source-key"), original_key)
            expect(root.locator("mark.user-highlight")).to_have_count(0)
            self.assertEqual(Annotation.objects.filter(pk=saved.pk).values().get(), before)
        self.page.reload()
        expect(english.locator(f'mark[data-highlight-id="{saved.pk}"]')).to_be_visible()

    def test_eo3_global_argument_and_subsection_language_choices_have_the_right_scope_and_persistence(self):
        self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        expect(root.locator("[data-eo3-language-option]")).to_have_text(["AN", "FR"])
        requests = []
        self.page.on("request", lambda request: requests.append(request.url) if (
            "deepl" in request.url or "/translate/" in request.url
        ) else None)
        expect(root.locator("[data-eo3-french]:visible")).to_have_count(15)
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(0)
        number = root.locator('[data-eo3-argument-toggle="1"]')
        expect(number.locator("span")).to_have_text(["FR", "AN"])
        root.locator(".arg__number").first.click()
        root.get_by_text("Introduction", exact=True).first.click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(0)
        number.click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(4)
        expect(number).to_have_attribute("aria-pressed", "true")
        heading = root.locator('[data-eo3-section-toggle="argument-1-exemple"]')
        heading.click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(3)
        expect(number).to_have_attribute("aria-pressed", "mixed")
        heading.press("Enter")
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(4)
        number.press("Space")
        expect(root.locator("[data-eo3-french]:visible")).to_have_count(15)
        root.locator('[data-eo3-section-toggle="introduction"]').click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(1)
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        self.assertEqual(self.page.evaluate("localStorage.getItem('heureux.eo3.responseLanguage')"), "en")
        self.assertIsNone(self.page.evaluate("localStorage.getItem('heureux.eo2.questionLanguage')"))
        self.page.reload()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        root.get_by_role("button", name="Français", exact=True).click()
        root.locator('[data-eo3-section-toggle="nuance"]').click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(1)
        self.page.reload()
        expect(root.locator("[data-eo3-french]:visible")).to_have_count(15)
        self.assertEqual(requests, [])
        root.get_by_role("button", name="Anglais", exact=True).click()
        for width in (320, 390, 768, 1280):
            self.page.set_viewport_size({"width": width, "height": 850})
            self.assert_no_horizontal_overflow()

    def test_eo3_english_keeps_canonical_french_highlights_notes_copy_and_read_aloud_text(self):
        prompt = self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        canonical = """root => {
          const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
            acceptNode: node => node.parentElement.closest("[data-annotation-exclude]")
              ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT
          });
          let text = "", node;
          while ((node = walker.nextNode())) text += node.data;
          return text;
        }"""
        before = root.evaluate(canonical)
        copied = json.loads(self.page.locator("#eo3-response-content").text_content())
        self.assertEqual(root.get_attribute("data-read-aloud-value"), copied)
        french = root.locator('[data-eo3-french="argument-1-exemple"]')
        quote = french.text_content()
        french.evaluate("""node => {
          const range = document.createRange(); range.selectNodeContents(node);
          const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range);
          document.dispatchEvent(new Event("selectionchange"));
        }""")
        self.page.locator("[data-highlight-selection]").click()
        expect(french.locator("mark.user-highlight")).to_have_text(quote)
        mark = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        mark.body = "Keep my French EO3 example note."
        mark.study_later = True
        mark.save(update_fields=["body", "study_later"])
        saved = Annotation.objects.filter(pk=mark.pk).values().get()
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(french.locator("mark.user-highlight")).to_be_hidden()
        self.assertEqual(root.evaluate(canonical), before)
        self.assertEqual(root.get_attribute("data-read-aloud-value"), copied)
        self.assertEqual(json.loads(self.page.locator("#eo3-response-content").text_content()), copied)
        english = root.locator('[data-eo3-english="argument-1-exemple"]')
        english.evaluate("""node => {
          const range = document.createRange(); range.selectNodeContents(node);
          const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range);
          document.dispatchEvent(new Event("selectionchange"));
        }""")
        expect(self.page.locator("[data-highlight-selection]")).to_be_visible()
        expect(self.page.locator("[data-note-selection]")).to_be_hidden()
        expect(self.page.locator("[data-translate-note-selection]")).to_be_hidden()
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_text(english.text_content())
        translated = Annotation.objects.get(
            user=self.user, kind=AnnotationKind.HIGHLIGHT,
            source_key__startswith="english:eo3:",
        )
        self.assertEqual(translated.quote, english.text_content())
        self.assertEqual(translated.response_anchor, {})
        self.assertIsNone(self.page.evaluate("window.HeureuxNotes.captureSelection()"))
        root.get_by_role("button", name="Français", exact=True).click()
        expect(french.locator(f'mark[data-highlight-id="{mark.pk}"]')).to_have_text(quote)
        self.page.reload()
        expect(french.locator(f'mark[data-highlight-id="{mark.pk}"]')).to_have_text(quote)
        self.assertEqual(Annotation.objects.filter(pk=mark.pk).values().get(), saved)
        self.assertEqual(root.evaluate(canonical), before)
        root.get_by_role("button", name="Anglais", exact=True).click()
        self.page.reload()
        expect(english.locator(f'mark[data-highlight-id="{translated.pk}"]')).to_be_visible()
        self.select_prompt(target=english)
        expect(self.page.locator("[data-highlight-selection]")).to_have_attribute(
            "aria-label", "Unhighlight selected text",
        )
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_count(0)
        self.assertFalse(Annotation.objects.filter(pk=translated.pk).exists())
        self.assertEqual(Annotation.objects.filter(pk=mark.pk).values().get(), saved)
        self.assertEqual(prompt.response.semantic_group, "eo/tache-3/culture-p30")

    def test_eo3_language_keeps_pistes_first_practice_and_returns_to_the_preferred_full_response(self):
        prompt = self.open_eo3_language_response()
        self.page.locator("[data-eo3-language]").get_by_role("button", name="Anglais", exact=True).click()
        self.page.goto(self.live_server_url + review_url({
            "part": "eo", "task": "tache-3", "kind": "spine",
            "response": prompt.response_id, "prompt": prompt.pk,
        }))
        expect(self.page.locator("#card-front details.eo3-prompt-note")).to_be_visible()
        self.page.locator("#reveal").click()
        back = self.page.locator("#card-back")
        expect(back.locator(".subject-hints--speaking")).to_be_visible()
        expect(back.locator("[data-eo3-language]")).to_have_count(0)
        expect(back.locator("[data-response-field]")).to_have_count(0)
        back.get_by_role("link", name="Ouvrir la fiche").click()
        expect(self.page.locator("[data-eo3-english]:visible")).to_have_count(15)

    def test_eo3_private_text_is_not_given_unmatched_english(self):
        from study.catalogue import registry as catalogue

        prompt = self.open_eo3_language_response()
        response = catalogue.tache_three_models()[prompt.response.semantic_group].response
        fields = asdict(response)
        fields.pop("is_personal")
        fields["arguments"] = list(fields["arguments"])
        fields["arguments"][0]["exemple"] = "Mon exemple personnel, absent de tous les modèles publics."
        PersonalResponse.objects.create(
            user=self.user, response=prompt.response, source_prompt=prompt, **fields,
        )
        self.page.reload()
        root = self.page.locator("[data-eo3-language]")
        expect(root.get_by_role("button", name="Anglais", exact=True)).to_be_disabled()
        expect(root.locator('[data-eo3-section-toggle="argument-1-exemple"]')).to_be_disabled()
        expect(root.locator('[data-eo3-argument-toggle="1"]')).to_be_disabled()
        expect(root.locator('[data-eo3-argument-toggle="2"]')).to_be_enabled()
        expect(root.locator("[data-eo3-french]:visible")).to_have_count(15)
        expect(root.locator('[data-eo3-english="argument-1-exemple"]')).to_have_count(0)
        expect(root.locator("[data-eo3-language-status]")).to_contain_text("modifiées")
        root.locator('[data-eo3-section-toggle="argument-2-exemple"]').click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(1)
        expect(root.locator('[data-eo3-french="argument-1-exemple"]')).to_have_text(fields["arguments"][0]["exemple"])
        english = root.locator('[data-eo3-english="argument-2-exemple"]')
        self.select_prompt(target=english)
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_text(english.text_content())
        saved = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        before = Annotation.objects.filter(pk=saved.pk).values().get()
        root.locator('[data-eo3-section-toggle="introduction"]').click()
        self.select_prompt(target=english)
        expect(self.page.locator("[data-highlight-selection]")).to_have_attribute(
            "aria-label", "Unhighlight selected text",
        )
        self.page.reload()
        root.locator('[data-eo3-section-toggle="argument-2-exemple"]').click()
        expect(english.locator(f'mark[data-highlight-id="{saved.pk}"]')).to_be_visible()
        self.assertEqual(Annotation.objects.filter(pk=saved.pk).values().get(), before)

    def test_eo3_languages_without_javascript_leave_only_french_readable(self):
        prompt = self.open_eo3_language_response()
        context = self.browser.new_context(java_script_enabled=False, service_workers="block")
        try:
            context.add_cookies(self.context.cookies())
            page = context.new_page()
            page.goto(self.live_server_url + prompt_detail_url(prompt))
            root = page.locator("[data-eo3-language]")
            expect(root.locator("[data-eo3-french]:visible")).to_have_count(15)
            expect(root.locator("[data-eo3-english]:visible")).to_have_count(0)
            expect(root.locator("[data-eo3-language-controls]")).to_be_hidden()
        finally:
            context.close()

    def test_eo3_language_controls_initialize_on_a_newly_inserted_response(self):
        self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        english = root.locator('[data-eo3-english="introduction"]')
        self.select_prompt(target=english)
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_count(1)
        saved = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        root.evaluate("""node => {
          const copy = node.cloneNode(true);
          copy.querySelectorAll("[data-user-highlight]").forEach(mark => {
            mark.replaceWith(...Array.from(mark.childNodes));
          });
          node.replaceWith(copy);
        }""")
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        expect(english.locator(f'mark[data-highlight-id="{saved.pk}"]')).to_be_visible()
        root.locator('[data-eo3-argument-toggle="3"]').click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(11)
        expect(root.locator('[data-eo3-french^="argument-3-"]:visible')).to_have_count(4)

    def test_eo3_argument_language_toggles_use_stable_ids_and_current_translations(self):
        self.open_eo3_language_response("culture:p15")
        root = self.page.locator("[data-eo3-language]")
        third = root.locator('[data-eo3-argument-toggle="5"]')
        expect(root.locator(".arg__number").nth(2)).to_have_text("3")
        expect(third).to_have_attribute("aria-label", "Afficher l'argument 3 en anglais")
        third.click()
        expect(root.locator('[data-eo3-english^="argument-5-"]:visible')).to_have_count(4)
        root.locator('[data-eo3-section-toggle="argument-5-exemple"]').click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(3)
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        english = root.locator('[data-eo3-english="introduction"]')
        self.select_prompt(target=english)
        self.page.locator("[data-highlight-selection]").click()
        expect(english.locator("mark.user-highlight")).to_have_text(english.text_content())
        saved = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        self.assertTrue(saved.source_key.startswith("english:eo3:"))
        self.page.reload()
        expect(english.locator(f'mark[data-highlight-id="{saved.pk}"]')).to_be_visible()
        expect(root.locator('[data-eo3-english="argument-1-exemple"]')).to_contain_text("Senegal")
        expect(root.locator('[data-eo3-english="argument-2-exemple"]')).to_contain_text("Portugal")

    def test_friendship_hospital_help_and_first_step_render_in_current_english(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(("famille:p9",))
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="famille:p9",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        help_ = root.locator('[data-eo3-english="argument-1-developpement"]')
        expect(help_).to_contain_text("tasks still need to be done")
        expect(help_).to_contain_text("we have less energy")
        expect(help_).to_contain_text("take some of the burden off us")
        expect(help_).not_to_contain_text("driving")
        expect(root.locator('[data-eo3-english="argument-1-exemple"]')).to_contain_text(
            "follow-up appointment at the hospital",
        )
        expect(root.locator('[data-eo3-english="argument-3-developpement"]')).to_contain_text(
            "to persevere despite the difficulties",
        )
        expect(root.locator('[data-eo3-english="argument-3-developpement"]')).to_contain_text(
            "without making the decision for us",
        )
        expect(root.locator('[data-eo3-english="argument-3-exemple"]')).to_contain_text(
            "They practise every week",
        )
        expect(root.locator('[data-eo3-english="argument-3-exemple"]')).to_contain_text(
            "their first concert",
        )
        self.assert_no_horizontal_overflow()

    def test_family_affinity_bridge_renders_in_current_english(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(("famille:p10",))
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="famille:p10",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        development = root.locator('[data-eo3-english="argument-1-developpement"]')
        expect(development).to_contain_text("For certain activities")
        expect(development).to_contain_text("may therefore prefer the company of a friend")
        expect(root.locator('[data-eo3-english="nuance"]')).to_contain_text(
            "Sharing the same hobbies is not enough to define a friendship",
        )
        self.assert_no_horizontal_overflow()

    def test_personal_advice_comparison_renders_in_current_english(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(("famille:p3",))
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="famille:p3",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        development = root.locator('[data-eo3-english="argument-2-developpement"]')
        expect(development).to_contain_text("compare several options to find one that suits us")
        expect(development).to_contain_text("not automatically on their age")
        expect(development).not_to_contain_text("suits us best")
        expect(root.locator('[data-eo3-english="argument-2-exemple"]')).to_contain_text(
            "two schools",
        )
        self.assert_no_horizontal_overflow()

    def test_local_support_contact_renders_in_current_english(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(("famille:p5",))
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="famille:p5",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        development = root.locator('[data-eo3-english="argument-2-developpement"]')
        expect(development).to_contain_text("other support locally")
        expect(development).to_contain_text("who to call when something unexpected happens")
        expect(development).not_to_contain_text("emergency")
        expect(root.locator('[data-eo3-english="argument-2-exemple"]')).to_contain_text(
            "has already been authorised to collect their child",
        )
        self.assert_no_horizontal_overflow()

    def test_grade_reward_equivalents_render_current_english_effort_consequence(self):
        keys = ("famille:p6", "famille:p15")
        self._assert_eo3_learning_aids_match_on_detail_and_practice(keys)
        for key in keys:
            prompt = Prompt.objects.select_related("response", "theme__task__part").get(
                content_key=key,
            )
            self.page.goto(self.live_server_url + prompt_detail_url(prompt))
            root = self.page.locator("[data-eo3-language]")
            root.get_by_role("button", name="Anglais", exact=True).click()
            expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
            consequence = root.locator('[data-eo3-english="argument-2-consequence"]')
            expect(consequence).to_contain_text("may therefore feel")
            expect(consequence).to_contain_text("their efforts are not recognised")
            expect(consequence).to_contain_text("despite their progress")
            self.assert_no_horizontal_overflow()

    def test_family_work_example_identifies_coworkers_in_current_english(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(("famille:p7",))
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="famille:p7",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        example = root.locator('[data-eo3-english="argument-2-exemple"]')
        expect(example).to_contain_text("A brother and his sister work together.")
        expect(example).to_contain_text("At a family meal, he criticises her for a late delivery.")
        expect(example).to_contain_text("Their mother takes his side.")
        expect(example).to_contain_text("relations become strained")
        self.assert_no_horizontal_overflow()

    def test_living_alone_example_keeps_rest_broader_than_sleep_in_current_english(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(("famille:p11",))
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="famille:p11",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        example = root.locator('[data-eo3-english="argument-1-exemple"]')
        expect(example).to_contain_text("prepare a simple meal and then rest.")
        expect(example).not_to_contain_text("go to bed")
        self.assert_no_horizontal_overflow()

    def test_family_language_bridge_and_football_render_in_current_english(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(
            ("famille:p13", "culture:p14"),
        )
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="famille:p13",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        development = root.locator('[data-eo3-english="argument-1-developpement"]')
        expect(development).to_contain_text("giving it up may limit conversations")
        expect(development).to_contain_text("By continuing to speak it, they can")
        expect(root.locator('[data-eo3-english="argument-3-exemple"]')).to_contain_text(
            "enrol their child in a football club",
        )
        self.assert_no_horizontal_overflow()

    def test_living_with_parents_example_keeps_outings_unrestricted_in_current_english(self):
        self._assert_eo3_learning_aids_match_on_detail_and_practice(("famille:p16",))
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="famille:p16",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        example = root.locator('[data-eo3-english="argument-3-exemple"]')
        expect(example).to_contain_text("their own outings without having to ask permission")
        expect(example).not_to_contain_text("nights out")
        self.assert_no_horizontal_overflow()

    def test_eo3_empty_and_invalid_translation_caches_show_french_and_a_clear_notice(self):
        import tempfile
        from pathlib import Path
        from study.expression.eo.tache_3.languages import empty_manifest

        prompt = self.open_eo3_language_response()
        self.page.evaluate("localStorage.setItem('heureux.eo3.responseLanguage', 'en')")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "responses.en.json"
            with override_settings(EO3_RESPONSE_TRANSLATIONS_PATH=path):
                for value, notice in (
                    (json.dumps(empty_manifest()), "Traduction globale indisponible"),
                    ("{", "catalogue enregistré est invalide"),
                ):
                    path.write_text(value)
                    self.page.goto(self.live_server_url + prompt_detail_url(prompt))
                    root = self.page.locator("[data-eo3-language]")
                    expect(root.locator("[data-eo3-language-status]")).to_contain_text(notice)
                    expect(root.get_by_role("button", name="Anglais", exact=True)).to_be_disabled()
                    expect(root.locator("[data-eo3-french]:visible")).to_have_count(15)
                    expect(root.locator("[data-eo3-english]:visible")).to_have_count(0)

    def test_eo3_language_controls_work_on_the_full_response_when_practice_has_no_pistes(self):
        from study.catalogue import registry as catalogue

        prompt = self.open_eo3_language_response()
        with mock.patch.object(catalogue, "tache_three_subject_plan", return_value=None):
            self.page.goto(self.live_server_url + review_url({
                "part": "eo", "task": "tache-3", "kind": "spine",
                "response": prompt.response_id, "prompt": prompt.pk,
            }))
            expect(self.page.locator("#card-front details.eo3-prompt-note")).to_be_visible()
            self.page.locator("#reveal").click()
            root = self.page.locator("#card-back [data-eo3-language]")
            expect(root.locator("[data-eo3-language-controls]")).to_be_visible()
            expect(root.locator("[data-eo3-french]:visible")).to_have_count(15)
            root.locator('[data-eo3-argument-toggle="1"]').click()
            expect(root.locator("[data-eo3-english]:visible")).to_have_count(4)
            root.get_by_role("button", name="Anglais", exact=True).click()
            expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
            english = root.locator('[data-eo3-english="introduction"]')
            self.select_prompt(target=english)
            self.page.locator("[data-highlight-selection]").click()
            expect(english.locator("mark.user-highlight")).to_have_text(english.text_content())
            saved = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
            self.assertTrue(saved.source_key.startswith("english:eo3:"))
            self.page.reload()
            self.page.wait_for_load_state("networkidle")
            self.page.locator("#reveal").click()
            expect(english.locator(f'mark[data-highlight-id="{saved.pk}"]')).to_be_visible()

    def test_eo3_browser_reading_remains_french_while_the_full_response_is_in_english(self):
        self.context.add_init_script("""
          window.__eo3Spoken = [];
          Object.defineProperty(window, "SpeechSynthesisUtterance", { configurable: true,
            value: class { constructor(text) { this.text = text; } }
          });
          Object.defineProperty(window, "speechSynthesis", { configurable: true, value: {
            speaking: false, pending: false, paused: false,
            getVoices: () => [{name: "Test French", lang: "fr-FR", localService: true, voiceURI: "test-fr"}],
            addEventListener: () => {}, removeEventListener: () => {}, cancel: () => {},
            pause: () => {}, resume: () => {},
            speak: utterance => {
              window.__eo3Spoken.push({text: utterance.text, lang: utterance.lang});
              setTimeout(() => { if (utterance.onend) utterance.onend(); }, 0);
            }
          }});
        """)
        self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        copied = json.loads(self.page.locator("#eo3-response-content").text_content())
        root.get_by_role("button", name="Anglais", exact=True).click()
        expect(root.locator("[data-eo3-english]:visible")).to_have_count(15)
        root.evaluate("""node => {
          node.id = "eo3-test-read-source";
          const button = document.createElement("button");
          button.id = "eo3-test-read";
          button.setAttribute("data-read-aloud", "");
          button.setAttribute("data-read-aloud-target", node.id);
          button.textContent = "Lire la réponse";
          node.parentElement.prepend(button);
          window.HeureuxReadAloud.refresh(document);
        }""")
        self.page.locator("#eo3-test-read").click()
        self.page.wait_for_function("""() => window.__eo3Spoken.length > 0 &&
          document.getElementById("eo3-test-read").getAttribute("aria-pressed") !== "true" """)
        spoken = self.page.evaluate("window.__eo3Spoken")
        self.assertEqual(
            " ".join(row["text"] for row in spoken),
            re.sub(r"\s+", " ", copied).strip(),
        )
        self.assertTrue(all(row["lang"].startswith("fr") for row in spoken))

    def assert_reviewed_eo2_models_render(self, groups, publication_count):
        from study.catalogue import registry as catalogue

        self._import_eo_tache_two_content()
        dialogues = catalogue.tache_two_dialogues()
        hints = catalogue.tache_two_subject_hints()
        selected = {
            key: dialogue for key, dialogue in dialogues.items()
            if dialogue.group in groups
        }
        self.assertEqual(len(selected), publication_count)
        prompts = {
            prompt.content_key: prompt for prompt in Prompt.objects.filter(
                content_key__in=selected,
            ).select_related("response", "theme__task__part")
        }
        practiced = set()

        def assert_content(dialogue, expected_hints, scope, *, with_hints=True):
            expect(scope.get_by_text(dialogue.opening, exact=True)).to_be_visible()
            expect(scope.get_by_text(dialogue.closing, exact=True)).to_be_visible()
            expect(scope.locator("[data-question-highlight-text]")).to_have_text([
                question.question for question in dialogue.questions
            ])
            topics = list(dict.fromkeys(question.topic for question in dialogue.questions))
            expect(scope.locator(".eo2-dialogue__topic")).to_have_text(topics)
            if with_hints:
                piste = self.page.locator(".subject-hints").last
                expect(piste.locator(".subject-hints__label")).to_have_text(topics)
                expect(piste.locator(".subject-hints__english")).to_have_text([
                    hint.english for hint in expected_hints
                ])
                expect(piste.locator(".subject-hints__french")).to_have_text([
                    hint.french for hint in expected_hints
                ])
            for question in dialogue.questions:
                expect(scope).not_to_contain_text(question.answer)

        for key, dialogue in selected.items():
            with self.subTest(prompt=key):
                prompt = prompts[key]
                self.page.goto(self.live_server_url + prompt_detail_url(prompt))
                root = self.page.locator(".tache-two-question-section")
                assert_content(dialogue, hints[key], root)
                note = self.page.locator("details.eo2-prompt-note")
                expect(note).not_to_have_attribute("open", "")
                expect(note.locator("p[lang=en]")).to_have_text(dialogue.note)
                self.assert_no_horizontal_overflow()
                if dialogue.group in practiced:
                    continue
                practiced.add(dialogue.group)
                self.page.goto(self.live_server_url + review_url({
                    "part": "eo", "task": "tache-2", "kind": "spine",
                    "response": prompt.response_id, "prompt": prompt.pk,
                }))
                expect(self.page.locator(
                    "#card-front details.eo2-prompt-note p[lang=en]",
                )).to_have_text(dialogue.note)
                self.page.locator("#reveal").click()
                back = self.page.locator("#card-back")
                expect(back).to_be_visible()
                assert_content(dialogue, hints[key], back, with_hints=False)
        self.assertEqual(practiced, groups)

    def assert_reviewed_eo2_models_render_in_french_and_english(self, groups, publication_count):
        from study.catalogue import registry as catalogue
        from study.expression.eo.tache_2.languages import fingerprint, manifest

        self.assert_reviewed_eo2_models_render(groups, publication_count)
        translations = manifest()["groups"]
        for key, dialogue in catalogue.tache_two_dialogues().items():
            if dialogue.group not in groups:
                continue
            prompt = Prompt.objects.select_related("response", "theme__task__part").get(
                content_key=key,
            )
            for practice in (False, True):
                with self.subTest(group=dialogue.group, practice=practice):
                    path = review_url({
                        "part": "eo", "task": "tache-2", "kind": "spine",
                        "response": prompt.response_id, "prompt": prompt.pk,
                    }) if practice else prompt_detail_url(prompt)
                    self.page.goto(self.live_server_url + path)
                    if practice:
                        expect(self.page.locator(
                            "#card-front details.eo2-prompt-note p[lang=en]",
                        )).to_have_text(dialogue.note)
                        self.page.locator("#reveal").click()
                        expect(self.page.locator("#card-back")).to_be_visible()
                    scope = self.page.locator("#card-back") if practice else self.page
                    root = scope.locator("[data-eo2-language]")
                    root.get_by_role("button", name="Français", exact=True).click()
                    expect(root.locator("[data-eo2-french]:visible")).to_have_text([
                        question.question for question in dialogue.questions
                    ])
                    root.get_by_role("button", name="Anglais", exact=True).click()
                    expect(root.locator("[data-eo2-english]:visible")).to_have_text([
                        translations[dialogue.group][fingerprint(question.question)]["english"]
                        for question in dialogue.questions
                    ])
                    expect(root.locator("[data-eo2-french]:visible")).to_have_count(0)
                    self.assert_no_horizontal_overflow()

    def test_recruiter_and_internal_pay_models_render_in_french_and_english(self):
        self.assert_reviewed_eo2_models_render_in_french_and_english(
            {"recruiter-scheduled-interview-preparation", "colleague-internal-job-change"}, 2,
        )

    def test_interview_clothing_replacement_renders_in_french_and_english_for_every_publication(self):
        self.assert_reviewed_eo2_models_render_in_french_and_english(
            {"friend-upcoming-job-interview-advice"}, 3,
        )

    def test_interview_clothing_replacement_keeps_other_questions_highlighted_on_detail_and_practice(self):
        self.assert_reviewed_eo2_reorder_highlights((
            ("friend-upcoming-job-interview-advice", {
                number: number for number in range(1, 9) if number != 5
            }),
        ))

    def test_tourist_office_discounts_render_in_french_and_english(self):
        self.assert_reviewed_eo2_models_render_in_french_and_english(
            {"quebec-region-accommodation-tourist-office"}, 1,
        )

    def test_tourist_office_discount_replacement_preserves_other_question_highlights(self):
        self.assert_reviewed_eo2_reorder_highlights((
            ("quebec-region-accommodation-tourist-office", {
                number: number for number in range(1, 9) if number != 6
            }),
        ))

    def test_house_facilities_and_access_render_in_french_and_english(self):
        self.assert_reviewed_eo2_models_render_in_french_and_english(
            {"colleague-summer-house-rental"}, 1,
        )

    def test_house_facilities_replacement_preserves_other_question_highlights(self):
        self.assert_reviewed_eo2_reorder_highlights((
            ("colleague-summer-house-rental", {
                number: number for number in range(1, 9) if number != 5
            }),
        ))

    def test_recruiter_and_internal_pay_updates_keep_retained_highlights_on_detail_and_practice(self):
        self.assert_reviewed_eo2_reorder_highlights((
            ("recruiter-scheduled-interview-preparation", {1: 1, 3: 3, 6: 5, 8: 8}),
            ("colleague-internal-job-change", {1: 1, 2: 2, 3: 3, 4: 4, 7: 7, 8: 8}),
        ))

    def test_work_school_reorders_preserve_visible_learned_questions_on_detail_and_practice(self):
        self.assert_reviewed_eo2_reorder_highlights((
            ("recruiter-scheduled-interview-preparation", {1: 1, 3: 3, 6: 5, 8: 8}),
            ("french-teacher-language-school-student-game", {1: 6, 2: 1, 4: 3}),
            ("director-canada-fortnight-training", {1: 1, 3: 3, 4: 5, 5: 6, 7: 8}),
            ("friend-first-workday-report", {2: 2, 3: 3, 4: 4}),
            ("newcomer-canada-friend-job-market", {1: 1, 4: 4, 5: 5}),
            ("language-school-new-language", {1: 1, 3: 3, 4: 4, 5: 5, 6: 6, 7: 7, 8: 8}),
            ("parent-after-school-activity-advice", {1: 1, 2: 2, 4: 4, 5: 5, 6: 6, 7: 7, 8: 8}),
            ("friend-child-language-stay-abroad", {4: 4, 7: 7, 8: 8}),
            ("edmonton-newcomer-neighbor-schools", {2: 2, 5: 6, 6: 7, 8: 8}),
            ("friend-planned-canadian-studies", {1: 1, 2: 2, 3: 3, 5: 5, 6: 6, 7: 7, 8: 8}),
            ("french-class-survey-francophone-student", {1: 1, 2: 2, 3: 4, 4: 5, 5: 6, 6: 7, 8: 8}),
            ("calgary-university-adult-language-courses", {1: 1, 2: 2, 3: 3, 4: 4, 6: 6, 7: 7, 8: 8}),
            ("canadian-work-hours-home-country-comparison", {number: number for number in range(1, 9)}),
            ("former-colleague-new-job-to-change-employment", {1: 1, 3: 3, 4: 4, 5: 5, 6: 6, 7: 7, 8: 8}),
        ))

    def test_transport_travel_reorders_preserve_visible_learned_questions_on_detail_and_practice(self):
        self.assert_reviewed_eo2_reorder_highlights((
            ("neighbor-regular-carpool-invitation", {8: 3, 4: 5, 5: 6, 6: 7}),
            ("bicycle-rental-model-and-terms", {4: 3, 5: 4, 7: 8}),
        ))

    def test_eo2_reset_returns_to_do_and_keeps_saved_notes_after_reload(self):
        self._import_eo_tache_two_content()
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="tache2:avril:batch-01:subject-05",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        root = self.page.locator(".tache-two-question-section")
        original_text = root.text_content()
        question = root.locator("[data-question-highlight-text]").first
        question.evaluate("""node => {
          const range = document.createRange();
          range.selectNodeContents(node);
          const selection = window.getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          document.dispatchEvent(new Event("selectionchange"));
        }""")
        self.page.locator("[data-highlight-selection]").click()
        expect(root.locator("mark.user-highlight")).to_have_count(1)
        mark = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        mark.body = "Keep this EO2 note after resetting."
        mark.study_later = True
        mark.save(update_fields=["body", "study_later"])
        saved = Annotation.objects.filter(pk=mark.pk).values().get()
        completion = self.page.locator(".subject-progress-control [role=checkbox]")
        reset = self.page.locator("[data-subject-reset-form] button")
        status = self.page.locator(
            f'[data-subject-progress-status="{prompt.response_id}"]',
        )
        expect(reset).to_be_visible()
        completion.click()
        expect(status).to_have_text("Terminé")
        reset.click()
        expect(status).to_have_text("À commencer")
        expect(completion).to_have_attribute("aria-checked", "false")
        expect(root.locator("mark.user-highlight")).to_have_count(0)
        self.page.reload()
        expect(status).to_have_text("À commencer")
        expect(root.locator("mark.user-highlight")).to_have_count(0)
        self.assertEqual(root.text_content(), original_text)
        self.assertEqual(
            Annotation.objects.filter(pk=mark.pk).values().get(),
            {**saved, "hidden_on_source": True},
        )
        reset.click()
        expect(reset).to_be_enabled()
        expect(status).to_have_text("À commencer")
        for width in (390, 1280):
            self.page.set_viewport_size({"width": width, "height": 850})
            expect(reset).to_be_visible()
            self.assert_no_horizontal_overflow()

    def test_revised_eo2_sport_and_party_questions_keep_public_highlights_on_both_surfaces(self):
        self.assert_reviewed_eo2_reorder_highlights((
            ("employee-yoga-colleague-organizer", {3: 3, 5: 5, 7: 7}),
            ("new-quebec-resident-first-party", {3: 4, 6: 8, 8: 3}),
        ), public_model=True)

    def assert_reviewed_eo2_reorder_highlights(self, cases, *, public_model=False):
        from study.catalogue import registry as catalogue
        from study.notes.anchors import _render_questions
        from study.expression.eo.history import variant_annotation_key
        from study.expression.eo.tache_2.dialogues import dialogue_response

        self._import_eo_tache_two_content()
        dialogues = catalogue.tache_two_dialogues()
        for group, retained in cases:
            with self.subTest(group=group):
                key = next(key for key, row in dialogues.items() if row.group == group)
                prompt = Prompt.objects.select_related("response", "theme__task__part").get(
                    content_key=key,
                )
                old = catalogue.tache_two_location_history()[group].revisions[-1]
                previous = dialogue_response(old)
                old_key = variant_annotation_key(prompt, previous, tache_two_dialogue=old)
                if public_model:
                    old_key = variant_annotation_key(prompt, dialogue_response(dialogues[key]))
                detail = prompt_detail_url(prompt)
                practice = review_url({
                    "part": "eo", "task": "tache-2", "kind": "spine",
                    "response": prompt.response_id, "prompt": prompt.pk,
                })
                aliases = list(prompt.response.prompts.filter(is_active=True).select_related(
                    "theme__task__part",
                ))
                for surface, path in (("detail", detail), ("back", practice)):
                    rendered = _render_questions(
                        prompt, previous, surface, aliases, dialogue=old,
                    )
                    marks = {}
                    for number in retained:
                        start, end = rendered.fields[(number, "question")]
                        marks[number] = Annotation.objects.create(
                            user=self.user, task=prompt.theme.task, kind=AnnotationKind.HIGHLIGHT,
                            source_path=path, source_key=old_key + (":back" if surface == "back" else ""),
                            quote=rendered.slice(start, end), start_offset=start, end_offset=end,
                            prefix=rendered.slice(max(0, start - 160), start),
                            suffix=rendered.slice(end, end + 160),
                            body="Keep this learned question.", study_later=True,
                        )
                    self.page.goto(self.live_server_url + path)
                    if surface == "back":
                        expect(self.page.locator(
                            "#card-front details.eo2-prompt-note p[lang=en]",
                        )).to_have_text(dialogues[key].note)
                        self.page.locator("#reveal").click()
                        scope = self.page.locator("#card-back")
                    else:
                        scope = self.page.locator(".tache-two-question-section")
                    for old_number, current_number in retained.items():
                        mark = marks[old_number]
                        expect(scope.locator(
                            f'[data-question-highlight-text="{current_number}"] '
                            f'mark[data-highlight-id="{mark.pk}"]',
                        )).to_have_text(old.questions[old_number - 1].question)
                        mark.refresh_from_db()
                        self.assertEqual(mark.body, "Keep this learned question.")
                        self.assertTrue(mark.study_later)
                Annotation.objects.filter(user=self.user).delete()

    def test_tache_two_prompt_note_uses_a_compact_accessible_edit_pencil(self):
        self._import_eo_tache_two_content()
        prompt = Prompt.objects.select_related("theme__task__part").get(
            content_key="tache2:janvier:batch-01:subject-01",
        )
        edit_path = reverse(
            "study:edit_response", args=["eo", "tache-2", prompt.pk],
        ) + "#id_prompt_note"
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        prompt_note = self.page.locator("details.eo2-prompt-note")
        note_edit = prompt_note.get_by_role("link", name="Modifier la note", exact=True)
        expect(note_edit).not_to_be_visible()
        prompt_note.locator("summary").click()
        for width in (390, 1280):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 850})
                expect(note_edit).to_be_visible()
                expect(note_edit).to_have_text("")
                expect(note_edit).to_have_attribute("title", "Modifier la note")
                expect(note_edit).to_have_attribute("href", edit_path)
                expect(note_edit.locator('svg[data-icon="pencil"]')).to_be_visible()
                box = note_edit.bounding_box()
                self.assertLessEqual(box["width"], 44)
                self.assertAlmostEqual(box["width"], box["height"], delta=1)
                self.assert_no_horizontal_overflow()
        note_edit.click()
        self.page.wait_for_url(self.live_server_url + edit_path)
        expect(self.page.locator("#id_prompt_note")).to_be_visible()

    def test_tache_two_overview_omits_retired_practice_tools(self):
        task = factories.make_task(self.part, "tache-2")
        for width in (390, 1280):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.page.goto(self.live_server_url + reverse(
                    "study:task_detail", args=[self.part.slug, task.slug]
                ))
                expect(self.page.locator(".eo2-guidelines, [data-prompt-copy]")).to_have_count(0)
                self.assertEqual(self.page.evaluate(
                    "() => document.documentElement.scrollWidth <= innerWidth"
                ), True)

    def test_tache_two_subjects_have_hints_and_preserve_practice_flow(self):
        command = Command()
        task_map = command._import_sections(load_sections())
        months = content.load_tache_two_subject_months()
        theme_map = command._import_themes(
            content.tache_two_themes(months),
            task_map,
        )
        family_map = command._import_families(
            content.tache_two_families(months)
        )
        responses = content.parse_tache_two_responses(months)
        response_map = command._import_responses(
            responses,
            theme_map,
            family_map,
        )
        prompt_index = command._import_prompts(
            responses,
            response_map,
            theme_map,
            family_map,
        )
        command._import_phrases(
            content.parse_tache_two_subject_vocabulary(responses),
            prompt_index,
        )
        command._sync_cards(response_map, user=self.user)
        overview_path = reverse(
            "study:task_detail",
            args=["eo", "tache-2"],
        )
        index_path = reverse(
            "study:task_browse",
            args=["eo", "tache-2"],
        )
        subject_path = reverse(
            "study:task_subject_detail",
            args=["eo", "tache-2", "janvier", 1, 1],
        )

        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {
                writeText: text => {
                  window.__subjectPromptCopied = text;
                  return Promise.resolve();
                },
              },
            });
            """
        )
        self.page.set_viewport_size({"width": 1280, "height": 850})
        self.page.goto(self.live_server_url + overview_path)
        expect(self.page.get_by_role("link", name="Vocabulaire par thème")).to_have_count(0)
        expect(self.page.locator('[data-task-choice="subjects"]')).to_be_visible()
        self.assertEqual(
            self.page.locator("[data-tache-two-subject-batch]").count(),
            0,
        )
        self.assertEqual(
            self.page.locator(
                ".home-destinations "
                ".progress-summary"
            ).count(),
            0,
        )

        self.page.goto(self.live_server_url + index_path)
        self.page.get_by_role(
            "heading",
            name="Sujets par thème",
            exact=True,
        ).wait_for()
        directory_metrics = [
            int(value)
            for value in self.page.locator(
                ".memory-overview-hero__metrics dd"
            ).all_text_contents()
        ]
        theme_count, subject_count, _ = directory_metrics
        self.assertEqual(theme_count, 18)
        self.assertEqual(subject_count, len(responses))
        self.assertEqual(
            self.page.locator("[data-subject-collection-row]").count(),
            subject_count,
        )
        self.assertEqual(self.page.get_by_role("note").count(), 0)
        expect(self.page.locator('[data-subject-collection] [data-prompt-copy]')).to_have_count(0)

        self.page.set_viewport_size({"width": 320, "height": 700})
        self.assert_no_horizontal_overflow()
        self.page.set_viewport_size({"width": 1280, "height": 850})
        table_group = self.page.locator(
            f'[data-t1-table-theme]:has(a[href="{subject_path}"])'
        )
        if not table_group.evaluate("group => group.open"):
            table_group.locator("summary").click()
        first_row = table_group.locator(
            f'[data-t1-table-subject]:has(a[href="{subject_path}"])'
        )
        expect(first_row.locator(".t1-table__questions")).to_contain_text("8")
        completion_gap = first_row.evaluate(
            """
            row => {
              const status = row.querySelector('.progress-status')
                .getBoundingClientRect();
              const button = row.querySelector(
                '[data-subject-completion-form] button'
              ).getBoundingClientRect();
              return button.left - status.right;
            }
            """
        )
        self.assertGreaterEqual(completion_gap, 0)
        self.assertLessEqual(completion_gap, 8)
        completion = first_row.locator(
            "[data-subject-completion-form] button"
        )
        with self.page.expect_response(
            lambda response: "/progression/" in response.url
        ) as completion_response:
            completion.click()
        self.assertTrue(completion_response.value.ok)
        self.page.wait_for_function(
            """
            () => document.querySelectorAll(
              '[data-subject-completion-form] '
              + 'button[aria-checked="true"]'
            ).length === 1
            """
        )
        self.assertEqual(self.page.url, self.live_server_url + index_path)
        self.assertEqual(
            self.page.locator(
                '[data-subject-completion-form] '
                'button[aria-checked="true"]'
            ).count(),
            1,
        )

        table_group = self.page.locator(
            f'[data-t1-table-theme]:has(a[href="{subject_path}"])'
        )
        if not table_group.evaluate("group => group.open"):
            table_group.locator("summary").click()
        first_row = table_group.locator(
            f'[data-t1-table-subject]:has(a[href="{subject_path}"])'
        )
        questions_cell = first_row.locator(
            ".t1-table__questions"
        ).bounding_box()
        self.assert_opens_in_current_tab(
            lambda: self.page.mouse.click(
                questions_cell["x"] + questions_cell["width"] / 2,
                questions_cell["y"] + questions_cell["height"] / 2,
            ),
            subject_path,
        )
        self.page.get_by_role(
            "heading",
            name="Achat d'objets avant un déménagement",
            exact=True,
        ).wait_for()
        self.assertEqual(
            self.page.locator("[data-tache-two-question]").count(),
            8,
        )
        self.assertEqual(
            self.page.locator(".tache-two-question__memory").count(),
            0,
        )
        self.page.get_by_text("Progression du sujet", exact=True).wait_for()
        expect(self.page.get_by_role("link", name="Pratiquer ce sujet", exact=True)).to_have_count(0)
        self.page.get_by_role("heading", name="Pistes", exact=True).wait_for()
        prompt_note = self.page.locator("details.eo2-prompt-note")
        expect(prompt_note).not_to_have_attribute("open", "")
        expect(
            prompt_note.get_by_role("link", name="Modifier la note", exact=True)
        ).not_to_be_visible()
        prompt_note.locator("summary").click()
        expect(prompt_note).to_have_attribute("open", "")
        expect(
            prompt_note.get_by_role("link", name="Modifier la note", exact=True)
        ).to_be_visible()
        hints = self.page.locator(".subject-hints")
        hint_text = hints.inner_text()
        for lang in ("fr", "en"):
            expect(hints.locator(f".subject-hints__list [lang={lang}]")).to_have_count(8)
        self.assertEqual(
            self.page.get_by_role("link", name="Pratiquer les vocabs", exact=True).count(),
            0,
        )
        self.assertEqual(self.page.locator("#subject-vocabulary").count(), 0)
        self.assertEqual(self.page.locator(".subject-progress-control__help").count(), 0)
        self.assertNotIn("Pratique des questions", self.page.locator(".detail-side").inner_text())
        bounds = self.page.locator(".subject-hints").bounding_box()
        questions_bounds = self.page.locator(".answer-columns").bounding_box()
        self.assertGreaterEqual(bounds["x"], questions_bounds["x"] + questions_bounds["width"])
        detail_prompt = json.loads(
            self.page.locator("#tache-two-subject-prompt").text_content()
        )
        self.page.evaluate("window.__subjectPromptCopied = null")
        self.page.locator(".tache-two-consigne [data-prompt-copy]").click()
        self.page.wait_for_function(
            "expected => window.__subjectPromptCopied === expected",
            arg=detail_prompt,
        )
        self.assertEqual(
            self.page.evaluate("window.__subjectPromptCopied"),
            detail_prompt,
        )
        self.page.get_by_text(
            "Consigne copiée dans le presse-papiers.",
            exact=True,
        ).wait_for()
        self.page.set_viewport_size({"width": 320, "height": 700})
        self.assert_no_horizontal_overflow()
        self.page.set_viewport_size({"width": 1280, "height": 850})

        self.page.locator(
            ".tache-two-question-section [data-response-edit]"
        ).click()
        self.page.get_by_role(
            "heading",
            name="Modifier mes questions",
            exact=True,
        ).wait_for()
        question_rows = self.page.locator(
            "[data-question-list] [data-question-form]"
        )
        self.assertEqual(question_rows.count(), 8)
        self.page.get_by_label("Ma note sur la consigne (en anglais)").fill(
            "You are buying useful items from a friend who is moving abroad."
        )
        self.page.set_viewport_size({"width": 320, "height": 700})
        self.assert_no_horizontal_overflow()
        control_sizes = self.page.locator(
            "[data-tache-two-question-editor]"
        ).evaluate(
            """
            editor => {
              const add = editor.querySelector('[data-question-add]')
                .getBoundingClientRect();
              const remove = editor.querySelector('[data-question-remove]')
                .getBoundingClientRect();
              return {
                addHeight: add.height,
                removeWidth: remove.width,
                removeHeight: remove.height,
              };
            }
            """
        )
        self.assertGreaterEqual(control_sizes["addHeight"], 48)
        self.assertGreaterEqual(control_sizes["removeWidth"], 48)
        self.assertGreaterEqual(control_sizes["removeHeight"], 48)
        question_rows.locator("textarea[name$='-question']").first.fill(
            "Quel est votre prix pour la table ?"
        )
        self.page.get_by_role(
            "button",
            name="Ajouter une question",
            exact=True,
        ).click()
        self.assertEqual(question_rows.count(), 9)
        question_rows.locator("textarea[name$='-question']").last.fill(
            "Quand puis-je venir chercher les meubles ?"
        )
        self.assertEqual(
            question_rows.locator("textarea[name$='-response']").count(),
            0,
        )
        self.page.get_by_role(
            "button",
            name="Enregistrer mes questions et ma note",
            exact=True,
        ).click()
        self.page.wait_for_url(self.live_server_url + subject_path)
        expect(self.page.locator(".response-toast")).to_have_text("Questions enregistrées.")
        self.assertEqual(
            self.page.locator("[data-tache-two-question]").count(),
            9,
        )
        self.page.get_by_text(
            "Quand puis-je venir chercher les meubles ?",
            exact=True,
        ).wait_for()
        personal_note = self.page.locator("details.eo2-prompt-note")
        expect(personal_note).not_to_have_attribute("open", "")
        personal_note.locator("summary").click()
        expect(
            personal_note.get_by_text(
                "You are buying useful items from a friend who is moving abroad.",
                exact=True,
            )
        ).to_be_visible()
        self.page.get_by_text("Version personnelle", exact=True).wait_for()
        self.assertEqual(hints.inner_text(), hint_text)
        self.assert_no_horizontal_overflow()
        self.page.set_viewport_size({"width": 1280, "height": 850})

        prompt = Prompt.objects.get(content_key="tache2:janvier:batch-01:subject-01")
        self.page.goto(
            self.live_server_url + reverse("study:review")
            + f"?kind=spine&response={prompt.response_id}&prompt={prompt.pk}&reset=1"
        )
        self.page.locator("#card-front .prompt-text").wait_for()
        self.page.locator("#reveal").click()
        self.page.get_by_text(
            "Quand puis-je venir chercher les meubles ?",
            exact=True,
        ).wait_for()
        self.assertEqual(
            self.page.locator(".flashcard-question-list__response").count(),
            0,
        )
        self.assertNotIn("3 arguments", self.page.locator("main").inner_text())

        apartment_path = reverse(
            "study:task_subject_detail", args=["eo", "tache-2", "mai", 2, 8],
        )
        self.page.goto(self.live_server_url + apartment_path)
        self.page.get_by_role("heading", name="Pistes", exact=True).wait_for()
        for width in (320, 390, 1280):
            self.page.set_viewport_size({"width": width, "height": 850})
            if width <= 760:
                expect(self.page.locator("[data-nav-links]")).to_be_hidden()
            self.page.locator(".subject-hints").scroll_into_view_if_needed()
            self.assert_no_horizontal_overflow()
            self.assertTrue(self.page.get_by_text("Dates de départ et de retour", exact=True).is_visible())
            self.assertTrue(self.page.get_by_text("Departure and return dates", exact=True).is_visible())

    def test_equivalent_eo2_subjects_share_bilingual_hints_without_javascript(self):
        self._import_eo_tache_two_content()
        canonical = Prompt.objects.select_related("theme__task__part").get(
            content_key="tache2:mai:batch-02:subject-08",
        )
        alias = Prompt.objects.select_related("theme__task__part").get(
            content_key="tache2:octobre:batch-05:subject-21",
        )
        context = self.browser.new_context(
            java_script_enabled=False,
            storage_state=self.context.storage_state(),
            viewport={"width": 1280, "height": 850},
        )
        try:
            page = context.new_page()
            page.goto(self.live_server_url + prompt_detail_url(canonical))
            page.get_by_role("heading", name="Pistes", exact=True).wait_for()
            hints = page.locator(".subject-hints")
            original = hints.inner_text()
            self.assertGreaterEqual(hints.locator(".subject-hints__french[lang=fr]").count(), 5)
            self.assertEqual(hints.locator(".subject-hints__french[lang=fr]").count(), hints.locator(".subject-hints__english").count())
            for width in (320, 390, 1280):
                page.set_viewport_size({"width": width, "height": 850})
                if width <= 760:
                    expect(page.locator("[data-nav-links]")).to_be_hidden()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"),
                    page.evaluate("window.innerWidth") + 1,
                )
                self.assertTrue(hints.is_visible())
                self.assert_progress_before_pistes(page)
            page.goto(self.live_server_url + prompt_detail_url(alias) + "?deduplicate=0")
            page.get_by_role("heading", name="Pistes", exact=True).wait_for()
            self.assertEqual(hints.inner_text(), original)
            self.assertEqual(page.locator("#subject-vocabulary").count(), 0)
            self.assertEqual(page.locator(".subject-progress-control__help").count(), 0)
        finally:
            context.close()

    def test_question_editor_keeps_focus_when_only_one_question_remains(self):
        self._import_eo_tache_two_content()
        self.page.goto(self.live_server_url + reverse(
            "study:task_subject_detail",
            args=["eo", "tache-2", "janvier", 1, 1],
        ))
        self.page.locator(".tache-two-question-section__tools").get_by_role(
            "link", name="Personnaliser les questions", exact=True
        ).click()
        rows = self.page.locator("[data-question-list] [data-question-form]:visible")
        self.assertGreater(rows.count(), 1)
        while rows.count() > 1:
            rows.first.locator("[data-question-remove]").click()
        expect(rows.locator("[data-question-remove]")).to_be_disabled()
        expect(rows.locator("textarea[name$='-question']")).to_be_focused()
        self.page.locator("[data-question-add]").click()
        expect(rows).to_have_count(2)
        expect(rows.last.locator("textarea[name$='-question']")).to_be_focused()

    def test_tache_two_table_groups_subjects_by_theme(self):
        self._import_eo_tache_two_content()
        index_url = self.live_server_url + reverse(
            "study:task_browse",
            args=["eo", "tache-2"],
        )

        self.page.set_viewport_size({"width": 1183, "height": 844})
        self.page.goto(index_url)
        self.page.get_by_role("heading", name="Sujets par thème").wait_for()
        prompts = Prompt.objects.filter(
            theme__task__part__slug="eo", theme__task__slug="tache-2",
            is_active=True,
        )
        expect(self.page.locator("[data-t1-table-subject]")).to_have_count(
            prompts.values("response_id").distinct().count()
        )
        deduplication = self.page.locator("[data-subject-deduplication-toggle]")
        expect(deduplication).to_have_attribute("aria-pressed", "true")
        deduplication.click()
        self.page.wait_for_url(index_url + "?deduplicate=0")
        expect(deduplication).to_have_attribute("aria-pressed", "false")
        self.page.get_by_role("button", name="Tableau").click()

        groups = self.page.locator("[data-t1-table-theme]")
        self.assertEqual(groups.count(), 18)
        self.assertEqual(
            self.page.locator("[data-t1-table-subject]").count(),
            348,
        )
        table_layout = self.page.locator(".t1-table-groups").evaluate(
            """
            table => {
              const groups = table.querySelectorAll('[data-t1-table-theme]');
              const first = groups[0].getBoundingClientRect();
              const second = groups[1].getBoundingClientRect();
              return {
                borderWidth: parseFloat(getComputedStyle(table).borderTopWidth),
                firstRadius: parseFloat(
                  getComputedStyle(groups[0]).borderTopLeftRadius
                ),
                rowGap: second.top - first.bottom,
                headerDisplay: getComputedStyle(
                  table.querySelector('.collection-table-header--subject-directory')
                ).display,
              };
            }
            """
        )
        self.assertEqual(table_layout["borderWidth"], 1)
        self.assertEqual(table_layout["firstRadius"], 0)
        self.assertLessEqual(abs(table_layout["rowGap"]), 1)
        self.assertEqual(table_layout["headerDisplay"], "grid")
        self.assertTrue(
            all(
                not groups.nth(index).evaluate("group => group.open")
                for index in range(groups.count())
            )
        )

        first_group = groups.first
        second_group = groups.nth(1)
        first_group.locator("summary").click()
        self.assertTrue(first_group.evaluate("group => group.open"))
        self.assertTrue(
            first_group.locator("[data-t1-table-subject]").first.is_visible()
        )
        self.assertFalse(
            second_group.locator("[data-t1-table-subject]").first.is_visible()
        )

        first_table = first_group.locator("[data-nested-sort-table]")
        first_rows = first_table.locator("[data-nested-sort-row]")
        second_titles_before = second_group.locator(
            "[data-nested-sort-row] .subject-table-row-link"
        ).all_inner_texts()
        subject_sort = first_table.locator(
            '[data-nested-table-sort="subject"]'
        )
        original_titles = first_rows.locator(
            ".subject-table-row-link"
        ).all_inner_texts()
        original_dates = first_rows.locator(
            ".t1-table__subject-date"
        ).all_inner_texts()
        month_order = {
            month: index
            for index, month in enumerate(
                (
                    "Janvier",
                    "Février",
                    "Mars",
                    "Avril",
                    "Mai",
                    "Juin",
                    "Juillet",
                    "Août",
                    "Septembre",
                    "Octobre",
                    "Novembre",
                    "Décembre",
                )
            )
        }
        default_months = [
            month_order[label.split(" · ", 1)[0]]
            for label in original_dates
        ]
        self.assertEqual(default_months, sorted(default_months))
        subject_sort.click()
        expected_titles = self.page.evaluate(
            """
            values => values.slice().sort(
              new Intl.Collator("fr", {
                sensitivity: "base",
                numeric: true,
              }).compare
            )
            """,
            original_titles,
        )
        self.assertEqual(
            first_rows.locator(".subject-table-row-link").all_inner_texts(),
            expected_titles,
        )
        self.assertEqual(
            subject_sort.locator("xpath=..").get_attribute("aria-sort"),
            "ascending",
        )
        subject_sort.click()
        expected_titles_desc = self.page.evaluate(
            """
            values => {
              const collator = new Intl.Collator("fr", {
                sensitivity: "base",
                numeric: true,
              });
              return values.slice().sort((left, right) =>
                -collator.compare(left, right)
              );
            }
            """,
            original_titles,
        )
        self.assertEqual(
            first_rows.locator(".subject-table-row-link").all_inner_texts(),
            expected_titles_desc,
        )
        subject_sort.click()
        self.assertEqual(
            first_rows.locator(".subject-table-row-link").all_inner_texts(),
            original_titles,
        )
        self.assertEqual(
            first_rows.locator(".t1-table__subject-date").all_inner_texts(),
            original_dates,
        )
        self.assertEqual(
            subject_sort.locator("xpath=..").get_attribute("aria-sort"),
            "none",
        )

        first_rows.evaluate_all(
            """
            rows => rows.forEach(row => {
              const status = row.querySelector(
                "[data-subject-progress-status]"
              );
              status.classList.remove(
                "progress-status--done",
                "progress-status--active"
              );
              status.classList.add("progress-status--new");
            })
            """
        )
        progress_target = first_rows.nth(2)
        progress_target.evaluate(
            """
            row => {
              row.dataset.sortTestTarget = "true";
              const status = row.querySelector(
                "[data-subject-progress-status]"
              );
              status.classList.remove("progress-status--new");
              status.classList.add("progress-status--done");
            }
            """
        )
        progress_sort = first_table.locator(
            '[data-nested-table-sort="progress"]'
        )
        progress_sort.click()
        self.assertEqual(
            first_rows.first.get_attribute("data-sort-test-target"),
            "true",
        )
        self.assertEqual(
            progress_sort.locator("xpath=..").get_attribute("aria-sort"),
            "descending",
        )
        progress_sort.click()
        self.assertEqual(
            first_rows.last.get_attribute("data-sort-test-target"),
            "true",
        )
        progress_sort.click()
        self.assertEqual(
            first_rows.locator(".subject-table-row-link").all_inner_texts(),
            original_titles,
        )
        self.assertEqual(
            second_group.locator(
                "[data-nested-sort-row] .subject-table-row-link"
            ).all_inner_texts(),
            second_titles_before,
        )

        neighborhood_group = groups.filter(
            has_text="Garde d'enfants & d'animaux"
        )
        neighborhood_group.locator("summary").click()
        childcare_anchor = neighborhood_group.locator(
            '[data-t1-table-subject]:has('
            'a[href*="/sujets/fevrier/batch-6/26/"])'
        )
        childcare_response_id = childcare_anchor.get_attribute(
            "data-subject-progress-row"
        )
        childcare_rows = neighborhood_group.locator(
            "[data-t1-table-subject]"
            f'[data-subject-progress-row="{childcare_response_id}"]'
        )
        self.assertEqual(childcare_rows.count(), 5)
        self.assertEqual(
            set(childcare_rows.locator(".t1-table__questions").all_inner_texts()),
            {"8"},
        )
        self.assertEqual(
            neighborhood_group.locator(".t1-table__related-group").count(),
            0,
        )
        neighborhood_table = neighborhood_group.locator(
            "[data-nested-sort-table]"
        )
        neighborhood_rows = neighborhood_table.locator(
            "[data-nested-sort-row]"
        )
        neighborhood_titles = neighborhood_rows.locator(
            ".subject-table-row-link"
        ).all_inner_texts()
        neighborhood_table.locator(
            '[data-nested-table-sort="subject"]'
        ).click()
        expected_neighborhood_titles = self.page.evaluate(
            """
            values => values.slice().sort(
              new Intl.Collator("fr", {
                sensitivity: "base",
                numeric: true,
              }).compare
            )
            """,
            neighborhood_titles,
        )
        self.assertEqual(
            neighborhood_rows.locator(
                ".subject-table-row-link"
            ).all_inner_texts(),
            expected_neighborhood_titles,
        )

        self.page.set_viewport_size({"width": 320, "height": 700})
        table_shell = first_group.locator(".t1-table-shell")
        self.assertFalse(
            table_shell.evaluate(
                "element => element.scrollWidth > element.clientWidth"
            )
        )
        progress_alignment = first_group.locator(
            "[data-t1-table-subject]"
        ).first.locator(
            ".t1-table__progress"
        ).evaluate(
            "cell => getComputedStyle(cell).justifyContent"
        )
        self.assertEqual(progress_alignment, "flex-end")
        first_mobile_row = first_group.locator(
            "[data-t1-table-subject]"
        ).first
        self.assertFalse(
            first_mobile_row.locator(".t1-table__questions").is_visible()
        )
        mobile_cells = first_mobile_row.evaluate(
            """
            row => {
              const subject = row.querySelector('.t1-table__subject')
                .getBoundingClientRect();
              const status = row.querySelector(
                '[data-subject-progress-status]'
              );
              const box = status.getBoundingClientRect();
              const style = getComputedStyle(status);
              return {
                subjectWidth: subject.width,
                statusWidth: box.width,
                statusHeight: box.height,
                statusFontSize: style.fontSize,
                statusRadius: style.borderRadius,
                statusGlyph: getComputedStyle(status, '::before').content,
              };
            }
            """
        )
        self.assertGreater(mobile_cells["subjectWidth"], 180)
        self.assertAlmostEqual(mobile_cells["statusWidth"], 28, delta=1)
        self.assertAlmostEqual(mobile_cells["statusHeight"], 28, delta=1)
        self.assertEqual(mobile_cells["statusFontSize"], "0px")
        self.assertEqual(mobile_cells["statusRadius"], "50%")
        self.assertIn("○", mobile_cells["statusGlyph"])
        self.assertFalse(
            self.page.locator(".collection-table-header--subject-directory").is_visible()
        )
        self.assertTrue(subject_sort.is_visible())
        self.assertTrue(progress_sort.is_visible())
        self.assertIn(
            "état",
            progress_sort.get_attribute("aria-label").lower(),
        )
        self.assert_no_horizontal_overflow()

    @override_settings(GEMINI_API_KEY="fixture-not-a-key", ADMIN_PIN="test-audio-pin")
    def test_eo3_vocabulary_removal_preserves_mobile_subject_progress(self):
        prompt = self.first.response.prompts.get(is_canonical=True)
        phrase = factories.make_phrase(tier=PhraseTier.SUBJECT)
        phrase.source_prompts.add(prompt)
        overview = reverse("study:task_detail", args=["eo", "tache-3"])
        directory = reverse("study:task_browse", args=["eo", "tache-3"])
        for width in (1280, 390):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.page.goto(self.live_server_url + overview)
                expect(self.page.locator('[data-task-choice="vocabulary"]')).to_have_count(0)
                expect(self.page.locator('[data-task-choice="subjects"]')).to_be_visible()
                self.assertEqual(
                    self.page.locator(".task-nav a").all_text_contents(),
                    ["Vue d'ensemble", "Sujets", "Simulation"],
                )
                self.page.goto(self.live_server_url + directory)
                self.page.get_by_role("button", name="Tableau", exact=True).click()
                self.page.locator(".subject-collection details").evaluate_all(
                    "details => details.forEach(detail => detail.open = true)"
                )
                table = self.page.locator(
                    ".subject-collection__table--response-only"
                ).first
                expect(table).to_be_visible()
                expect(table.locator("thead th")).to_have_count(2)
                expect(table.locator('[data-nested-table-sort="progress"]')).to_be_visible()
                expect(table.locator(".t1-table__progress").first).to_be_visible()
                self.assert_no_horizontal_overflow()
                self.page.goto(self.live_server_url + prompt_detail_url(prompt))
                expect(self.page.locator(".response-sidebar-card--status")).to_be_visible()
                expect(self.page.locator(".response-sidebar-card--vocabulary")).to_have_count(0)
                expect(self.page.locator(".response-sidebar-card--phrases")).to_have_count(0)
                launch = self.page.get_by_role("link", name="Simuler la tâche 3 sur ce sujet")
                expect(launch).to_be_visible()
                expect(launch).to_have_attribute("href", reverse("study:eo_tache_three_live", args=[prompt.pk]))
                self.assert_no_horizontal_overflow()
        phrase.refresh_from_db()
        self.assertTrue(phrase.is_active)

    def _observe_progress_feedback(self):
        self.page.add_init_script("""
          window.progressCues = {sounds: [], motion: []};
          const start = AudioBufferSourceNode.prototype.start;
          AudioBufferSourceNode.prototype.start = function (...args) {
            this.disconnect(); // Exercise Web Audio without sending sound to the speakers.
            const samples = this.buffer.getChannelData(0);
            const energy = samples.reduce((sum, sample) => sum + sample * sample, 0);
            progressCues.sounds.push({duration: this.buffer.duration, rms: Math.sqrt(energy / samples.length)});
            start.apply(this, args);
          };
          document.addEventListener("animationstart", event => {
            if (event.pseudoElement === "::before" && event.target.matches('[role="checkbox"]')) {
              progressCues.motion.push("circle");
            } else if (event.target.matches('[data-icon="bookmark"]')) {
              progressCues.motion.push("bookmark");
            } else if (event.target.id === "progress") {
              progressCues.motion.push("grade");
            }
          });
        """)

    def test_subject_feedback_waits_for_saved_marks_and_distinguishes_review(self):
        self._observe_progress_feedback()
        self.page.goto(self.live_server_url + response_detail_url(self.first.response))
        done = self.page.locator("[data-subject-completion-form] button")
        retry = self.page.locator("[data-subject-retry-key] button")
        pending = []
        endpoint = done.evaluate("button => button.form.action")
        self.page.route(endpoint, lambda route: pending.append(route))
        with self.page.expect_request(endpoint):
            done.press("Space")
        expect(done).to_be_checked()
        self.assertEqual(self.page.evaluate("progressCues"), {"sounds": [], "motion": []})
        pending.pop().fulfill(status=503, json={"error": "Réessayez."})
        expect(done).not_to_be_checked()
        self.assertEqual(self.page.evaluate("progressCues"), {"sounds": [], "motion": []})
        self.page.unroute(endpoint)

        self.click_subject_marker(done)
        self.page.wait_for_function("cue => progressCues.motion.includes(cue)", arg="circle")
        self.assertEqual(self.page.evaluate("progressCues.sounds.length"), 1)
        self.click_subject_marker(retry)
        self.page.wait_for_function("cue => progressCues.motion.includes(cue)", arg="bookmark")
        complete, review = self.page.evaluate("progressCues.sounds")
        self.assertGreater(review["rms"], 0)
        self.assertLess(review["rms"], complete["rms"])
        self.assertLess(review["duration"], complete["duration"])

        self.click_subject_marker(done)
        self.click_subject_marker(retry)
        self.assertEqual(self.page.evaluate("progressCues"), {
            "sounds": [complete, review], "motion": ["circle", "bookmark"],
        })

    def test_progress_sound_preference_is_independent_of_reduced_motion(self):
        self._observe_progress_feedback()
        self.page.emulate_media(reduced_motion="reduce")
        self.page.goto(self.live_server_url + reverse("study:review") + "?kind=spine&reset=1")
        self.page.locator("#card-front .prompt-text").wait_for()
        self.page.locator("#reveal").click()
        self.page.locator("[data-review-card]").press("r")
        expect(self.page.locator("#card-front")).to_be_visible()
        self.page.locator("#reveal").click()
        self.page.locator("[data-review-card]").press("c")
        self.page.wait_for_function("() => progressCues.sounds.length === 2")
        review, correct = self.page.evaluate("progressCues.sounds")
        self.assertLess(review["duration"], correct["duration"])
        self.assertEqual(self.page.evaluate("progressCues.motion"), [])

        self.page.get_by_role("button", name="Ouvrir le menu").click()
        self.page.locator("[data-nav-more] summary").click()
        sounds = self.page.get_by_role("button", name="Sons de progression")
        expect(sounds).to_have_attribute("aria-pressed", "true")
        sounds.click()
        expect(sounds).to_have_attribute("aria-pressed", "false")
        self.page.emulate_media(reduced_motion="no-preference")
        self.page.goto(self.live_server_url + response_detail_url(self.first.response))
        self.click_subject_marker(self.page.locator("[data-subject-completion-form] button"))
        self.page.wait_for_function("cue => progressCues.motion.includes(cue)", arg="circle")
        self.assertEqual(self.page.evaluate("progressCues.sounds"), [])

    def test_subject_completion_checkbox_is_explicit_on_mobile(self):
        page_errors = []
        self.page.on("pageerror", lambda error: page_errors.append(str(error)))
        response_id = self.first.response_id
        completion_path = reverse(
            "study:subject_completion",
            args=[self.part.slug, self.task.slug, response_id],
        )
        self.page.goto(
            self.live_server_url + response_detail_url(self.first.response)
        )
        checkbox = self.page.locator(
            "[data-subject-completion-form] button"
        )
        status = self.page.locator(
            f'[data-subject-progress-status="{response_id}"]'
        )

        self.assertEqual(checkbox.get_attribute("aria-checked"), "false")
        self.assertEqual(
            checkbox.evaluate(
                "element => getComputedStyle(element).borderRadius"
            ),
            "50%",
        )
        self.page.get_by_text("J’ai terminé ce sujet", exact=True).wait_for(state="attached")

        with self.page.expect_response(
            lambda response: completion_path in response.url
        ):
            checkbox.click()
        self.assertFalse(
            page_errors,
            f"Subject completion JavaScript failed: {page_errors}",
        )
        self.page.locator(
            f'[data-subject-progress-status="{response_id}"]',
            has_text="Terminé",
        ).wait_for()
        self.assertEqual(checkbox.get_attribute("aria-checked"), "true")
        self.first.refresh_from_db()
        self.assertIsNotNone(self.first.subject_completed_at)

        self.first.response_practice_started_at = timezone.now()
        self.first.save(update_fields=["response_practice_started_at"])
        with self.page.expect_response(
            lambda response: completion_path in response.url
        ):
            checkbox.click()
        self.page.locator(
            f'[data-subject-progress-status="{response_id}"]',
            has_text="En cours",
        ).wait_for()
        self.assertEqual(checkbox.get_attribute("aria-checked"), "false")
        self.first.refresh_from_db()
        self.assertIsNone(self.first.subject_completed_at)
        self.assertEqual(status.inner_text(), "En cours")
        self.assert_no_horizontal_overflow()

        theme_url = self.live_server_url + theme_detail_url(self.theme)
        self.page.goto(theme_url)
        family = self.page.locator("[data-subject-family-group]").first
        expect(family.locator("th[scope='rowgroup']")).to_be_visible()
        row = self.page.locator(
            f'[data-subject-progress-row="{response_id}"]'
        )
        row_checkbox = row.locator(
            "[data-subject-completion-form] button"
        )
        self.click_subject_marker(row_checkbox)
        self.assertEqual(self.page.url, theme_url)
        self.assertEqual(row_checkbox.get_attribute("aria-checked"), "true")
        expect(
            self.page.locator(f"#theme-{self.theme.slug} > summary .progress-status")
        ).to_have_text("1/2")
        expect(family.locator("th[scope='rowgroup']")).to_be_visible()
        self.assert_no_horizontal_overflow()

        self.assert_opens_in_current_tab(
            lambda: row.locator(".subject-table-row-link").click(),
            response_detail_url(self.first.response),
        )

    def save_current_prompt_highlight(self, target=None):
        prompt = target if target is not None else self.page.locator("#card-front .prompt-text")
        prompt.evaluate(
            """
            element => {
              const range = document.createRange();
              range.selectNodeContents(element);
              const selection = window.getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
              document.dispatchEvent(new Event("selectionchange"));
            }
            """
        )
        self.page.locator("[data-highlight-selection]").wait_for(
            state="visible"
        )
        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ) as response_info:
            self.page.locator("[data-highlight-selection]").click()
        self.assertIn(response_info.value.status, (200, 201))
        highlight_id = response_info.value.json()["id"]
        expect(prompt.locator(f'mark[data-highlight-id="{highlight_id}"]').first).to_be_visible()
        return highlight_id

    def select_prompt(self, *, start=None, end=None, target=None):
        prompt = target if target is not None else self.page.locator("#card-front .prompt-text")
        prompt.evaluate(
            """
            (element, offsets) => {
              const range = document.createRange();
              if (offsets.start === null) {
                range.selectNodeContents(element);
              } else {
                const walker = document.createTreeWalker(
                  element,
                  NodeFilter.SHOW_TEXT
                );
                const boundary = target => {
                  let node;
                  let offset = target;
                  while ((node = walker.nextNode())) {
                    if (offset <= node.data.length) return [node, offset];
                    offset -= node.data.length;
                  }
                  throw new Error("Selection offset is outside the prompt.");
                };
                const startBoundary = boundary(offsets.start);
                walker.currentNode = element;
                const endBoundary = boundary(offsets.end);
                range.setStart(startBoundary[0], startBoundary[1]);
                range.setEnd(endBoundary[0], endBoundary[1]);
              }
              const selection = window.getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
              document.dispatchEvent(new Event("selectionchange"));
            }
            """,
            {"start": start, "end": end},
        )
        self.page.locator("[data-highlight-selection]").wait_for(
            state="visible"
        )

    def test_mobile_review_highlights_and_final_previous(self):
        first_prompt = self.first.response.prompts.get(is_canonical=True)
        for path in (
            reverse("study:dashboard"),
            reverse("study:settings"),
            response_detail_url(self.first.response),
            reverse(
                "study:edit_response",
                args=[self.part.slug, self.task.slug, first_prompt.pk],
            ),
        ):
            self.page.goto(self.live_server_url + path)
            self.assert_no_horizontal_overflow()

        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        self.page.locator("#card-front .prompt-text").wait_for()
        first_prompt = self.page.locator(
            "#card-front .prompt-text"
        ).text_content()
        self.save_current_prompt_highlight()
        self.page.locator("#reveal").click()
        for selector in (
            ".grade__icon",
            ".grade__key",
            ".kbd-hint kbd",
        ):
            self.assertEqual(
                self.page.locator(selector).first.evaluate(
                    "element => getComputedStyle(element).borderRadius"
                ),
                "50%",
            )
        self.page.locator('[data-action="correct"]').click()
        self.page.wait_for_function(
            """
            previous => {
              const prompt = document.querySelector("#card-front .prompt-text");
              return prompt && prompt.textContent !== previous;
            }
            """,
            arg=first_prompt,
        )
        self.save_current_prompt_highlight()

        self.page.locator("#reveal").click()
        self.page.locator('[data-action="correct"]').click()
        self.page.locator("#done-zone:not(.hidden)").wait_for()
        previous = self.page.locator("#previous-card")
        self.assertTrue(previous.is_enabled())
        previous.click()
        self.page.locator("#previous-card-label:not(.hidden)").wait_for()
        self.assert_no_horizontal_overflow()

        highlights = Annotation.objects.filter(
            user=self.user,
            kind=AnnotationKind.HIGHLIGHT,
        )
        self.assertEqual(highlights.count(), 2)
        self.assertEqual(
            highlights.values("source_key").distinct().count(),
            2,
        )

    def test_vocabulary_flashcards_flip_on_tap_and_reverse(self):
        phrase = factories.make_phrase(
            tier=PhraseTier.SUBJECT,
            lot_order=1,
        )
        phrase.source_prompts.add(
            self.first.response.prompts.get(is_canonical=True)
        )
        factories.make_phrase_card(user=self.user, phrase=phrase)
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + f"?kind=vocab&response={self.first.response_id}"
        )

        card = self.page.locator("[data-review-card]")
        front = self.page.locator("#card-front")
        back = self.page.locator("#card-back")
        face_label = self.page.locator("[data-flashcard-face-label]")
        front.get_by_text(phrase.english_cue, exact=True).wait_for()
        self.assertEqual(face_label.inner_text(), "Recto")
        self.assertTrue(front.is_visible())
        self.assertFalse(back.is_visible())
        switches = self.page.locator("[data-flashcard-order]")
        self.assertEqual(switches.count(), 2)

        card.click(position={"x": 20, "y": 20})

        back.locator(".spine-text", has_text=phrase.expression).wait_for()
        self.assertEqual(face_label.inner_text(), "Verso")
        self.assertFalse(front.is_visible())
        self.page.locator("#grades:not(.hidden)").wait_for()

        card.click(position={"x": 20, "y": 20})

        front.get_by_text(phrase.english_cue, exact=True).wait_for()
        self.assertEqual(face_label.inner_text(), "Recto")
        self.page.locator("#reveal:not(.hidden)").wait_for()

        self.page.locator('[data-flashcard-order="back"]').click()

        back.locator(".spine-text", has_text=phrase.expression).wait_for()
        self.assertEqual(face_label.inner_text(), "Verso")
        self.assertEqual(
            self.page.locator('[data-flashcard-order="back"]').get_attribute(
                "aria-pressed"
            ),
            "true",
        )
        self.assertTrue(self.page.locator("#grades").is_hidden())

        card.click(position={"x": 20, "y": 20})

        front.get_by_text(phrase.english_cue, exact=True).wait_for()
        self.assertEqual(face_label.inner_text(), "Recto")
        self.page.locator('[data-action="correct"]').click()
        self.page.locator("#done-zone:not(.hidden)").wait_for()
        self.assert_no_horizontal_overflow()

    def test_shared_review_deck_swipes_reveal_grade_and_visit_history(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        first_prompt = prompt.inner_text()
        card = self.page.locator("[data-review-card]")
        self.assertEqual(
            card.evaluate("element => getComputedStyle(element).touchAction"),
            "pan-y",
        )

        def swipe(direction):
            box = card.bounding_box()
            centre_x = box["x"] + box["width"] / 2
            centre_y = box["y"] + box["height"] / 2
            distance = min(100, box["width"] / 3)
            start_x = centre_x + (distance if direction == "left" else -distance)
            end_x = centre_x + (-distance if direction == "left" else distance)
            self.touch_swipe(card, start_x, end_x, centre_y)

        swipe("left")
        self.page.locator("#card-back:not(.hidden)").wait_for()
        self.page.locator("#grades:not(.hidden)").wait_for()

        with self.page.expect_response(
            lambda response: reverse("study:review_answer") in response.url
        ) as answer_response:
            swipe("left")
        self.assertTrue(answer_response.value.ok)
        self.page.wait_for_function(
            """
            previous => {
              const prompt = document.querySelector("#card-front .prompt-text");
              return prompt && prompt.textContent.trim() !== previous;
            }
            """,
            arg=first_prompt,
        )
        current_prompt = prompt.inner_text()
        self.assertEqual(
            ReviewLog.objects.filter(user=self.user).latest("id").rating,
            Rating.GOOD,
        )

        with self.page.expect_response(
            lambda response: reverse("study:review_previous") in response.url
        ) as previous_response:
            swipe("right")
        self.assertTrue(previous_response.value.ok)
        self.page.locator("#previous-card-label:not(.hidden)").wait_for()
        self.assertEqual(prompt.inner_text(), first_prompt)

        swipe("left")
        self.page.locator("#previous-card-label").wait_for(state="hidden")
        self.assertEqual(prompt.inner_text(), current_prompt)
        self.assert_no_horizontal_overflow()

    def test_mouse_drag_selects_review_text_without_revealing_or_grading(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        box = prompt.bounding_box()
        y = box["y"] + min(24, box["height"] / 2)
        self.page.mouse.move(box["x"] + 12, y)
        self.page.mouse.down()
        self.page.mouse.move(box["x"] + box["width"] - 12, y, steps=8)
        self.page.mouse.up()
        self.page.wait_for_timeout(150)

        selection = self.page.evaluate(
            "window.getSelection().toString().trim()"
        )
        self.assertTrue(selection)
        self.assertTrue(self.page.locator("#card-front").is_visible())
        self.assertTrue(self.page.locator("#grades").is_hidden())
        self.assertFalse(ReviewLog.objects.filter(user=self.user).exists())

    def test_review_rejects_non_json_success_without_replacing_the_card(self):
        self.page.goto(
            self.live_server_url + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        self.page.locator("#card-front .prompt-text").wait_for()
        self.page.locator("#reveal").click()
        back = self.page.locator("#card-back")
        original = back.text_content()
        endpoint = self.live_server_url + reverse("study:review_answer")
        self.page.route(endpoint, lambda route: route.fulfill(
            status=200, content_type="text/html", body="<p>Session expirée.</p>"
        ))
        self.page.locator('[data-action="correct"]').click()
        expect(self.page.locator("#kbd-hint")).to_contain_text(
            "La réponse du serveur est inattendue."
        )
        expect(back).to_be_visible()
        expect(back).to_have_text(original)
        self.assertFalse(ReviewLog.objects.filter(user=self.user).exists())
        self.page.unroute(endpoint)
        self.page.locator('[data-action="correct"]').click()
        expect(self.page.locator("#card-front")).to_be_visible()
        self.assertEqual(ReviewLog.objects.filter(user=self.user).count(), 1)

    def test_review_shortcuts_respect_modifiers_selection_and_other_controls(self):
        self.page.goto(
            self.live_server_url + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        self.page.locator("#card-front .prompt-text").wait_for()
        card = self.page.locator("[data-review-card]")

        def dispatch(key, **options):
            return card.evaluate(
                """(card, options) => {
                    const event = new KeyboardEvent("keydown", {
                        bubbles: true, cancelable: true, ...options,
                    });
                    card.dispatchEvent(event);
                    return event.defaultPrevented;
                }""",
                {"key": key, **options},
            )

        for options in (
            {"ctrlKey": True}, {"metaKey": True}, {"altKey": True},
            {"shiftKey": True}, {"repeat": True}, {"isComposing": True},
        ):
            with self.subTest(options=options):
                self.assertFalse(dispatch("ArrowDown", **options))
                expect(self.page.locator("#card-front")).to_be_visible()

        self.select_prompt(start=0, end=12)
        self.assertFalse(dispatch("ArrowDown"))
        expect(self.page.locator("#card-front")).to_be_visible()
        self.page.evaluate("window.getSelection().removeAllRanges()")
        self.page.locator("#reveal").click()
        expect(self.page.locator("#card-back")).to_be_visible()
        for key in ("c", "r", "1", "2"):
            self.assertFalse(dispatch(key, ctrlKey=True))
            self.assertFalse(dispatch(key, metaKey=True))
            self.assertFalse(dispatch(key, repeat=True))
        self.assertFalse(ReviewLog.objects.filter(user=self.user).exists())

        self.page.set_viewport_size({"width": 1183, "height": 844})
        account = self.page.locator("[data-nav-more] summary")
        account.focus()
        self.page.keyboard.press("Enter")
        expect(self.page.locator("[data-nav-more]")).to_have_attribute("open", "")
        expect(self.page.locator("#card-back")).to_be_visible()
        card.focus()
        self.page.keyboard.press("2")
        expect(self.page.locator("#card-front")).to_be_visible()
        self.assertEqual(ReviewLog.objects.filter(user=self.user).count(), 1)

    def test_current_selection_overwrites_an_unseen_stale_highlight_at_the_same_position(self):
        from study.views.notes import _annotation_source_scope

        self.page.goto(self.live_server_url + reverse("study:review") + "?kind=spine&reset=1")
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        anchor = prompt.evaluate("""element => {
          const root = element.closest("[data-annotation-root]");
          function text(node) {
            const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT, {
              acceptNode: n => n.parentElement && n.parentElement.closest("[data-annotation-exclude]")
                ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT
            });
            let value = "";
            while (walker.nextNode()) value += walker.currentNode.data;
            return value;
          }
          const before = document.createRange();
          before.selectNodeContents(root);
          before.setEnd(element, 0);
          const raw = element.textContent;
          const quote = raw.trim();
          const start = text(before.cloneContents()).length + raw.length - raw.trimStart().length;
          return {key: root.dataset.annotationSourceKey, quote, start, end: start + quote.length};
        }""")
        source_path, _ = _annotation_source_scope(
            self.page.evaluate("location.pathname + location.search"),
        )
        stale = Annotation.objects.create(
            user=self.user, task=self.task, kind=AnnotationKind.HIGHLIGHT,
            source_path=source_path, source_key=anchor["key"],
            quote="Un ancien texte qui ne correspond plus.",
            start_offset=anchor["start"], end_offset=anchor["end"], study_later=True,
        )
        saved_id = self.save_current_prompt_highlight(prompt)
        self.assertEqual(saved_id, stale.pk)
        stale.refresh_from_db()
        self.assertEqual(stale.quote, anchor["quote"])
        self.assertTrue(stale.study_later)
        self.assertEqual(Annotation.objects.filter(
            user=self.user, kind=AnnotationKind.HIGHLIGHT,
        ).count(), 1)

    def test_reader_distinguishes_saved_highlights_from_pen_selection(self):
        self.page.set_viewport_size({"width": 1024, "height": 768})
        self.page.goto(self.live_server_url + reverse("study:review") + "?kind=spine&reset=1")
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        identity = self.save_current_prompt_highlight(prompt)
        mark = prompt.locator(f'mark[data-highlight-id="{identity}"]')
        original = mark.evaluate("element => getComputedStyle(element).backgroundColor")
        chip = self.page.locator("#card-front .chip--theme")
        theme_color = chip.evaluate("element => getComputedStyle(element).backgroundColor")

        toolbar = self.page.locator("[data-selection-translate]")
        black, white = "rgb(0, 0, 0)", "rgb(255, 255, 255)"
        for theme, ink, paper in (("Liseuse", black, white), ("Liseuse sombre", white, black)):
            with self.subTest(theme=theme):
                self.page.locator("[data-nav-more] summary").click()
                self.page.get_by_role("button", name=theme, exact=True).click()
                self.page.keyboard.press("Escape")
                expect(chip).to_have_css("background-color", ink)
                expect(chip).to_have_css("color", paper)
                expect(mark).to_have_css("text-decoration-line", "underline")
                expect(mark).to_have_css("color", ink)
                self.select_prompt(start=0, end=6)
                self.page.evaluate("document.documentElement.dataset.inputMode = 'pen'")
                self.assertTrue(mark.evaluate("""element => {
                  const saved = getComputedStyle(element);
                  const selected = getComputedStyle(element, "::selection");
                  return selected.backgroundColor !== saved.backgroundColor
                    && selected.color === saved.color && selected.textDecorationStyle === "double";
                }"""))
                expect(toolbar).to_have_css("animation-name", "none")
                expect(toolbar).to_have_css("background-color", paper)
                expect(toolbar.locator("[data-translate-selection]")).to_have_css("color", paper)
        self.page.locator("[data-nav-more] summary").click()
        self.page.get_by_role("button", name="Clair", exact=True).click()
        expect(chip).to_have_css("background-color", theme_color)
        expect(mark).to_have_css("background-color", original)
        self.assertEqual(Annotation.objects.get(pk=identity).quote, prompt.text_content())

    def test_mobile_highlight_expands_then_toggles_off(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        prompt_text = prompt.text_content()
        highlight_button = self.page.locator("[data-highlight-selection]")

        self.select_prompt(start=0, end=12)
        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ):
            highlight_button.click()
        prompt.locator("mark.user-highlight").wait_for()

        self.select_prompt(start=6, end=len(prompt_text))
        self.assertEqual(
            highlight_button.get_attribute("aria-label"),
            "Highlight selected text",
        )
        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ):
            highlight_button.click()
        self.page.wait_for_function(
            """
            expected => {
              const marks = document.querySelectorAll(
                "#card-front .prompt-text mark.user-highlight"
              );
              return marks.length === 1 && marks[0].textContent === expected;
            }
            """,
            arg=prompt_text,
        )
        highlight = Annotation.objects.get(
            user=self.user,
            kind=AnnotationKind.HIGHLIGHT,
        )
        self.assertEqual(highlight.quote, prompt_text)

        self.select_prompt()
        self.assertEqual(
            highlight_button.get_attribute("aria-label"),
            "Unhighlight selected text",
        )
        with self.page.expect_response(
            lambda response: (
                "/notes/" in response.url
                and "/supprimer/" in response.url
            )
        ):
            highlight_button.click()
        self.page.wait_for_function(
            """
            !document.querySelector(
              "#card-front .prompt-text mark.user-highlight"
            )
            """
        )
        self.assertFalse(
            Annotation.objects.filter(
                user=self.user,
                kind=AnnotationKind.HIGHLIGHT,
            ).exists()
        )

    def test_selection_toolbar_stays_open_until_outside_click(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        toolbar = self.page.locator("[data-selection-translate]")

        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ):
            self.page.locator("[data-highlight-selection]").click()
        prompt.locator("mark.user-highlight").wait_for()
        self.assertTrue(toolbar.is_visible())

        self.page.locator("[data-copy-selection]").click()
        self.assertTrue(toolbar.is_visible())

        self.page.locator("[data-translate-selection]").click()
        translation_panel = self.page.locator("[data-translation-panel]")
        translation_panel.wait_for()
        self.assertTrue(toolbar.is_visible())
        translation_panel.get_by_role("button", name="Fermer").click()
        translation_panel.wait_for(state="hidden")
        self.assertTrue(toolbar.is_visible())

        self.page.locator("[data-translate-selection]").evaluate(
            "button => button.click()"
        )
        translation_panel.wait_for()
        translation_panel.locator("[data-translation-close]").first.click()
        translation_panel.wait_for(state="hidden")
        self.assertTrue(toolbar.is_visible())

        self.page.locator("[data-note-selection]").evaluate(
            "button => button.click()"
        )
        self.page.locator("[data-note-panel]").wait_for()
        self.assertTrue(toolbar.is_visible())
        self.page.locator("[data-note-cancel]").click()
        self.assertTrue(toolbar.is_visible())

        self.page.locator(".review__top").click(position={"x": 4, "y": 4})
        toolbar.wait_for(state="hidden")

    def test_selection_toolbar_keyboard_shortcuts(self):
        self.context.add_init_script(
            """
            (() => {
              const synthesis = {
                getVoices: () => [],
                addEventListener: () => {},
                cancel: () => {},
                resume: () => {},
                speak: utterance => {
                  window.__shortcutSpokenText = utterance.text;
                },
              };
              class FakeUtterance {
                constructor(text) {
                  this.text = text;
                  this.lang = "";
                  this.rate = 1;
                  this.pitch = 1;
                  this.voice = null;
                }
              }
              Object.defineProperty(window, "speechSynthesis", {
                configurable: true,
                value: synthesis,
              });
              Object.defineProperty(window, "SpeechSynthesisUtterance", {
                configurable: true,
                value: FakeUtterance,
              });
              Object.defineProperty(navigator, "clipboard", {
                configurable: true,
                value: {
                  writeText: text => {
                    window.__shortcutCopiedText = text;
                    return Promise.resolve();
                  },
                },
              });
            })();
            """
        )
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        prompt_text = prompt.text_content()
        self.page.locator('[data-flashcard-order="back"]').click()
        self.page.locator("#reveal").click()

        toolbar = self.page.locator("[data-selection-translate]")
        shortcuts = {
            "[data-copy-selection]": "C",
            "[data-read-selection]": "R",
            "[data-translate-note-only-selection]": "S",
            "[data-translate-selection]": "T",
            "[data-translate-note-selection]": "D",
            "[data-note-selection]": "N",
            "[data-highlight-selection]": "H",
        }
        for selector, key in shortcuts.items():
            self.assertEqual(
                toolbar.locator(selector).get_attribute("aria-keyshortcuts"),
                key,
            )

        self.select_prompt(start=0, end=12)
        selected = self.page.evaluate(
            "window.getSelection().toString().trim()"
        )
        self.page.keyboard.press("c")
        self.page.wait_for_function(
            "expected => window.__shortcutCopiedText === expected",
            arg=selected,
        )
        self.assertEqual(
            self.page.locator("[data-copy-selection-label]").inner_text(),
            "Copied",
        )
        self.assertEqual(
            ReviewLog.objects.filter(user=self.user).count(),
            0,
        )

        self.select_prompt(start=0, end=12)
        self.page.keyboard.press("r")
        self.page.wait_for_function(
            "expected => window.__shortcutSpokenText === expected",
            arg=selected,
        )
        self.page.wait_for_timeout(150)
        self.assertEqual(prompt.text_content(), prompt_text)
        self.assertEqual(
            ReviewLog.objects.filter(user=self.user).count(),
            0,
        )
        self.page.keyboard.press("Escape")

        self.select_prompt(start=0, end=12)
        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ):
            self.page.keyboard.press("h")
        prompt.locator("mark.user-highlight").wait_for()

        self.select_prompt(start=0, end=12)
        self.page.keyboard.press("n")
        note_panel = self.page.locator("[data-note-panel]")
        note_panel.wait_for()
        note_body = note_panel.locator("[data-note-body]")
        self.page.wait_for_function(
            "() => document.querySelector('[data-note-body]') "
            "=== document.activeElement"
        )
        self.page.keyboard.press("h")
        self.page.keyboard.press("s")
        self.assertEqual(note_body.input_value(), "hs")
        self.assertEqual(
            Annotation.objects.filter(
                user=self.user,
                kind=AnnotationKind.HIGHLIGHT,
            ).count(),
            1,
        )
        self.page.keyboard.press("Escape")
        self.page.evaluate(
            "document.activeElement && document.activeElement.blur()"
        )

        self.select_prompt(start=0, end=12)
        self.page.keyboard.press("t")
        self.page.locator("[data-translation-panel]").wait_for()

    def test_selection_note_paste_button_inserts_clipboard_at_cursor(self):
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {
                readText: () => Promise.resolve("texte collé"),
              },
            });
            """
        )
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-note-selection]").click()

        panel = self.page.locator("[data-note-panel]")
        panel.wait_for()
        note_body = panel.locator("[data-note-body]")
        note_body.fill("Avant  après")
        note_body.evaluate("element => element.setSelectionRange(6, 6)")
        paste_button = panel.get_by_role(
            "button",
            name="Coller depuis le presse-papiers",
        )

        paste_button.click()

        panel.get_by_text("Texte collé.", exact=True).wait_for()
        self.assertEqual(note_body.input_value(), "Avant texte collé après")
        self.assertEqual(
            urlsplit(paste_button.locator("use").get_attribute("href")).fragment,
            "icon-clipboard-paste",
        )
        paste_box = paste_button.bounding_box()
        self.assertGreaterEqual(paste_box["width"], 44)
        self.assertGreaterEqual(paste_box["height"], 44)
        self.assert_no_horizontal_overflow()

    def open_direct_deepl_note_review(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.page.goto(
            self.live_server_url + reverse("study:task_review", args=["eo", "tache-3"])
            + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")

    def hold_direct_note_reply(self, *, kind="note"):
        self.page.evaluate("""kind => {
          const originalFetch = window.fetch.bind(window);
          window.fetch = (url, options) => {
            const response = originalFetch(url, options);
            if (options && typeof options.body === "string" &&
                new URLSearchParams(options.body).get("kind") === kind &&
                (kind !== "note" || options.body.includes("translate_with=deepl"))) {
              return response.then(reply => new Promise(resolve => {
                window.__releaseDirectNoteReply = () => resolve(reply);
              }));
            }
            return response;
          };
        }""", kind)

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="A DeepL translation.")
    def test_direct_deepl_note_saves_and_highlights_without_opening_panels(self, provider):
        self.open_direct_deepl_note_review()
        prompt = self.page.locator("#card-front .prompt-text")
        quote = prompt.inner_text()[:12]
        source_key = prompt.evaluate(
            "element => element.closest('[data-annotation-root]').dataset.annotationSourceKey"
        )
        self.select_prompt(start=0, end=12)
        button = self.page.locator("[data-translate-note-selection]")
        expect(button).to_have_attribute("aria-label", "Translate, add to Notes and highlight")
        expect(button.locator("[data-translate-note-label]")).to_have_text("Translate + save + highlight")
        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ) as saved:
            self.page.locator("[data-translate-note-selection]").tap()
        self.assertEqual(saved.value.status, 201)
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné.",
        )
        expect(self.page.locator("[data-translation-panel]")).to_be_hidden()
        expect(self.page.locator("[data-note-panel]")).to_be_hidden()
        expect(self.page.locator("[data-translate-note-selection]")).to_be_disabled()
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual(note.quote, quote)
        self.assertEqual(note.body, "A DeepL translation.")
        self.assertEqual(note.task, self.task)
        self.assertEqual(note.source_key, source_key)
        highlight = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        self.assertEqual(highlight.quote, quote)
        self.assertEqual(highlight.source_key, source_key)
        expect(prompt.locator("mark.user-highlight")).to_have_text(quote)
        expect(button.locator("[data-translate-note-label]")).to_have_text("Saved & highlighted")
        self.assertNotIn("DeepL", button.get_attribute("aria-label"))
        self.assertNotIn("DeepL", button.get_attribute("title"))
        self.assertFalse(ReviewLog.objects.filter(user=self.user).exists())
        self.assertEqual(len(self.context.pages), 1)
        provider.assert_called_once_with(quote, "test:fx")

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="The original selection.")
    def test_direct_deepl_note_keeps_the_clicked_selection_and_a_new_note_draft(self, provider):
        self.context.add_init_script("""
            const originalFetch = window.fetch.bind(window);
            window.__directNoteRequests = [];
            window.fetch = (url, options) => {
              if (options && typeof options.body === "string" &&
                  options.body.includes("translate_with=deepl")) {
                window.__directNoteRequests.push({
                  body: options.body, keepalive: options.keepalive
                });
                return new Promise(resolve => {
                  window.__releaseDirectNote = () => resolve(originalFetch(url, options));
                });
              }
              return originalFetch(url, options);
            };
        """)
        self.open_direct_deepl_note_review()
        quote = self.page.locator("#card-front .prompt-text").inner_text()[:12]
        title = self.page.title()
        self.select_prompt(start=0, end=12)
        button = self.page.locator("[data-translate-note-selection]")
        button.tap()
        expect(button).to_be_disabled()
        expect(button).to_have_attribute("aria-busy", "true")
        self.assertNotIn("DeepL", button.get_attribute("aria-label"))
        expect(self.page.locator("[data-translation-panel]")).to_be_hidden()
        expect(self.page.locator("[data-note-panel]")).to_be_hidden()
        button.evaluate("""button => {
            button.dispatchEvent(new MouseEvent("click", {bubbles: true}));
            button.dispatchEvent(new MouseEvent("click", {bubbles: true}));
        }""")
        self.assertEqual(self.page.evaluate("window.__directNoteRequests.length"), 1)
        self.assertTrue(self.page.evaluate("window.__directNoteRequests[0].keepalive"))
        self.page.evaluate("""
            document.title = "A different card";
            document.body.dataset.annotationTaskId = "";
        """)
        self.select_prompt(start=12, end=18)
        self.page.locator("[data-note-selection]").tap()
        self.page.locator("[data-note-body]").fill("Keep this new draft.")
        self.page.evaluate("window.__releaseDirectNote()")
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné.",
        )
        expect(self.page.locator("[data-note-panel]")).to_be_visible()
        expect(self.page.locator("[data-note-body]")).to_have_value("Keep this new draft.")
        expect(button).to_be_enabled()
        expect(button).to_have_attribute("aria-busy", "false")
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual(note.quote, quote)
        self.assertEqual(note.source_title, title)
        self.assertEqual(note.task, self.task)
        highlight = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        self.assertEqual((highlight.quote, highlight.task), (quote, self.task))
        provider.assert_called_once_with(quote, "test:fx")

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="The clicked passage.")
    def test_direct_deepl_note_preserves_a_new_overlapping_selection(self, provider):
        self.open_direct_deepl_note_review()
        self.hold_direct_note_reply()
        prompt = self.page.locator("#card-front .prompt-text")
        quote = prompt.inner_text()[:12]
        self.select_prompt(start=0, end=12)
        button = self.page.locator("[data-translate-note-selection]")
        button.tap()
        self.page.wait_for_function("() => typeof window.__releaseDirectNoteReply === 'function'")
        self.select_prompt(start=6, end=18)
        selected = self.page.evaluate("getSelection().toString()")

        self.page.evaluate("window.__releaseDirectNoteReply()")

        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné.",
        )
        self.assertEqual(self.page.evaluate("getSelection().toString()"), selected)
        expect(prompt.locator("mark.user-highlight")).to_have_text(quote)
        expect(button).to_be_enabled()
        self.assertEqual(Annotation.objects.get(kind=AnnotationKind.NOTE).quote, quote)
        self.assertEqual(Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT).quote, quote)

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="Saved on the original card.")
    def test_direct_deepl_note_does_not_highlight_a_replacement_root(self, provider):
        self.open_direct_deepl_note_review()
        prompt = self.page.locator("#card-front .prompt-text")
        quote = prompt.inner_text()
        self.select_prompt(start=0, end=5)
        self.page.locator("[data-highlight-selection]").tap()
        expect(prompt.locator("mark.user-highlight")).to_have_count(1)
        self.select_prompt(start=12, end=len(quote))
        self.page.locator("[data-highlight-selection]").tap()
        expect(prompt.locator("mark.user-highlight")).to_have_count(2)
        self.hold_direct_note_reply()
        self.select_prompt(start=0, end=len(quote))
        self.page.locator("[data-translate-note-selection]").tap()
        self.page.wait_for_function("() => typeof window.__releaseDirectNoteReply === 'function'")
        prompt.evaluate("""element => {
          const root = element.closest("[data-annotation-root]");
          window.__originalDirectNoteRoot = root;
          root.replaceWith(root.cloneNode(true));
        }""")

        self.page.evaluate("window.__releaseDirectNoteReply()")

        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné.",
        )
        self.assertEqual(Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).count(), 1)
        expect(prompt.locator("mark.user-highlight")).to_have_count(2)
        prompt.evaluate("""element => {
          element.closest("[data-annotation-root]").replaceWith(window.__originalDirectNoteRoot);
        }""")
        expect(prompt.locator("mark.user-highlight")).to_have_count(1)
        expect(prompt.locator("mark.user-highlight")).to_have_text(quote)
        self.select_prompt(start=0, end=len(quote))
        self.page.locator("[data-highlight-selection]").tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text("Surlignage supprimé.")
        expect(prompt.locator("mark.user-highlight")).to_have_count(0)

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="A merged selection.")
    def test_direct_deepl_note_merge_retry_removes_deleted_ids_from_the_toolbar(self, provider):
        self.open_direct_deepl_note_review()
        prompt = self.page.locator("#card-front .prompt-text")
        quote = prompt.inner_text()
        self.select_prompt(start=0, end=5)
        self.page.locator("[data-highlight-selection]").tap()
        expect(prompt.locator("mark.user-highlight")).to_have_count(1)
        self.select_prompt(start=12, end=len(quote))
        self.page.locator("[data-highlight-selection]").tap()
        expect(prompt.locator("mark.user-highlight")).to_have_count(2)
        endpoint = self.live_server_url + reverse("study:annotation_create")
        attempts = []

        def interrupted_reply(route):
            attempts.append(route.request.post_data)
            if len(attempts) == 1:
                route.fetch()
                route.fulfill(
                    status=502, content_type="application/json",
                    body=json.dumps({"error": "Réponse interrompue. Réessayez."}),
                )
            else:
                route.continue_()

        self.page.route(endpoint, interrupted_reply)
        self.select_prompt(start=0, end=len(quote))
        button = self.page.locator("[data-translate-note-selection]")
        button.tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Réponse interrompue. Réessayez.",
        )
        expect(button).to_be_enabled()
        button.tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note déjà enregistrée et passage surligné.",
        )
        expect(prompt.locator("mark.user-highlight")).to_have_count(1)
        self.select_prompt(start=0, end=len(quote))
        self.page.locator("[data-highlight-selection]").tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text("Surlignage supprimé.")
        expect(prompt.locator("mark.user-highlight")).to_have_count(0)
        self.assertFalse(Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).exists())
        self.assertEqual(Annotation.objects.filter(kind=AnnotationKind.NOTE).count(), 1)
        provider.assert_called_once()

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="A smaller passage.")
    def test_direct_deepl_note_reuses_a_covering_highlight_without_editing_it(self, provider):
        self.open_direct_deepl_note_review()
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-highlight-selection]").tap()
        prompt = self.page.locator("#card-front .prompt-text")
        expect(prompt.locator("mark.user-highlight")).to_have_count(1)
        before = Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).values().get()
        self.select_prompt(start=2, end=8)
        quote = self.page.evaluate("getSelection().toString().trim()")

        self.page.locator("[data-translate-note-selection]").tap()

        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné.",
        )
        self.assertEqual(Annotation.objects.get(kind=AnnotationKind.NOTE).quote, quote)
        self.assertEqual(
            Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).values().get(), before,
        )
        expect(prompt.locator("mark.user-highlight")).to_have_count(1)

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="One translated note.")
    def test_direct_deepl_note_can_restore_a_manually_removed_highlight(self, provider):
        self.open_direct_deepl_note_review()
        self.select_prompt(start=0, end=12)
        button = self.page.locator("[data-translate-note-selection]")
        button.tap()
        expect(button).to_be_disabled()
        expect(button.locator("[data-translate-note-label]")).to_have_text("Saved & highlighted")
        highlight = Annotation.objects.get(kind=AnnotationKind.HIGHLIGHT)
        self.page.evaluate("""deleteUrl => {
          const originalFetch = window.fetch.bind(window);
          window.fetch = (url, options) => {
            const response = originalFetch(url, options);
            if (url === deleteUrl) {
              return response.then(reply => new Promise(resolve => {
                window.__releaseHighlightDelete = () => resolve(reply);
              }));
            }
            return response;
          };
        }""", reverse("study:annotation_delete", args=[highlight.pk]))

        self.page.locator("[data-highlight-selection]").tap()
        self.page.wait_for_function("() => typeof window.__releaseHighlightDelete === 'function'")
        self.select_prompt(start=0, end=12)
        self.page.evaluate("() => { window.HeureuxNotes.captureSelection(); }")
        selected = self.page.evaluate("getSelection().toString()")
        self.page.evaluate("window.__releaseHighlightDelete()")

        expect(self.page.locator("[data-annotation-toast]")).to_have_text("Surlignage supprimé.")
        expect(self.page.locator("mark.user-highlight")).to_have_count(0)
        expect(button).to_be_enabled()
        self.assertEqual(self.page.evaluate("getSelection().toString()"), selected)
        expect(button.locator("[data-translate-note-label]")).to_have_text("Translate + save + highlight")
        button.tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note déjà enregistrée et passage surligné.",
        )
        self.assertEqual(Annotation.objects.filter(kind=AnnotationKind.NOTE).count(), 1)
        self.assertEqual(Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).count(), 1)
        provider.assert_called_once()

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="Retry only the highlight.")
    def test_direct_deepl_note_highlight_failure_preserves_the_note_and_allows_retry(self, provider):
        from study.views.notes import HighlightConflictError

        self.open_direct_deepl_note_review()
        self.select_prompt(start=0, end=12)
        button = self.page.locator("[data-translate-note-selection]")
        with mock.patch(
            "study.views.notes._save_highlights",
            side_effect=HighlightConflictError("Ce surlignage a changé dans un autre onglet."),
        ):
            button.tap()
            expect(self.page.locator("[data-annotation-toast]")).to_have_text(
                "Note enregistrée. Surlignage impossible. "
                "Ce surlignage a changé dans un autre onglet.",
            )
        expect(button).to_be_enabled()
        expect(button).to_have_attribute("aria-busy", "false")
        self.assertEqual(Annotation.objects.filter(kind=AnnotationKind.NOTE).count(), 1)
        self.assertFalse(Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).exists())
        button.tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note déjà enregistrée et passage surligné.",
        )
        expect(button).to_be_disabled()
        self.assertEqual(Annotation.objects.filter(kind=AnnotationKind.NOTE).count(), 1)
        self.assertEqual(Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).count(), 1)
        provider.assert_called_once()

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", side_effect=[OSError("down"), "A retry."])
    def test_direct_deepl_note_errors_restore_the_action_without_local_fallback(self, provider):
        self.context.add_init_script("""
            window.__localTranslations = 0;
            window.Translator = {
              create: () => {
                window.__localTranslations += 1;
                return Promise.resolve({translate: () => Promise.resolve("Local text")});
              }
            };
        """)
        self.open_direct_deepl_note_review()
        self.select_prompt(start=0, end=12)
        button = self.page.locator("[data-translate-note-selection]")
        button.tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Le service de traduction est indisponible. Réessayez. Aucune note n’a été enregistrée.",
        )
        expect(button).to_be_enabled()
        expect(button).to_have_attribute("aria-busy", "false")
        self.assertFalse(Annotation.objects.exists())
        button.tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné.",
        )
        self.assertEqual(Annotation.objects.get(kind=AnnotationKind.NOTE).body, "A retry.")
        self.assertEqual(self.page.evaluate("window.__localTranslations"), 0)
        self.assertEqual(provider.call_count, 2)
        expect(self.page.locator("[data-translation-panel]")).to_be_hidden()
        expect(self.page.locator("[data-note-panel]")).to_be_hidden()

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="One saved translation.")
    def test_direct_deepl_note_retry_after_a_lost_acknowledgment_does_not_duplicate(self, provider):
        self.open_direct_deepl_note_review()
        endpoint = self.live_server_url + reverse("study:annotation_create")
        attempts = []

        def interrupted_reply(route):
            attempts.append(route.request.post_data)
            if len(attempts) == 1:
                route.fetch()
                route.fulfill(
                    status=502, content_type="application/json",
                    body=json.dumps({"error": "Réponse interrompue. Réessayez."}),
                )
            else:
                route.continue_()

        self.page.route(endpoint, interrupted_reply)
        self.select_prompt(start=0, end=12)
        button = self.page.locator("[data-translate-note-selection]")
        button.tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Réponse interrompue. Réessayez.",
        )
        expect(button).to_be_enabled()
        saved_id = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE).pk
        button.tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note déjà enregistrée et passage surligné.",
        )
        self.assertEqual(Annotation.objects.get(kind=AnnotationKind.NOTE).pk, saved_id)
        self.assertEqual(Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).count(), 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(provider.call_count, 1)

    @override_settings(DEEPL_API_KEY="test:fx")
    def test_direct_deepl_note_finishes_after_navigation(self):
        from study.views.notes import _save_highlights

        started = Event()
        release = Event()
        finished = Event()

        def delayed_translation(text, key):
            started.set()
            if not release.wait(10):
                raise OSError("Translation was not released.")
            return "Saved after navigation."

        def finish_highlight(*args, **kwargs):
            result = _save_highlights(*args, **kwargs)
            finished.set()
            return result

        self.open_direct_deepl_note_review()
        quote = self.page.locator("#card-front .prompt-text").inner_text()[:12]
        self.select_prompt(start=0, end=12)
        # Avoid the test server's shared-SQLite request lock while unloading.
        destination = self.live_server_url + reverse("study:dashboard")
        self.page.route(destination, lambda route: route.fulfill(
            content_type="text/html", body="<!doctype html><title>Another page</title>",
        ))
        with mock.patch(
            "study.views.notes._deepl_translation", delayed_translation,
        ), mock.patch(
            "study.views.notes._save_highlights", side_effect=finish_highlight,
        ):
            try:
                self.page.locator("[data-translate-note-selection]").tap()
                self.assertTrue(started.wait(5))
                self.page.evaluate(
                    "url => { window.location.href = url; }",
                    destination,
                )
                self.page.wait_for_url(destination)
                self.assertEqual(self.page.title(), "Another page")
            finally:
                release.set()
            self.assertTrue(finished.wait(5))
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual(note.quote, quote)
        self.assertEqual(note.body, "Saved after navigation.")
        self.assertEqual(note.task, self.task)
        highlight = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        self.assertEqual((highlight.quote, highlight.task), (quote, self.task))

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="Saved while reading.")
    def test_direct_deepl_note_shortcut_does_not_stop_reading(self, provider):
        self.open_direct_deepl_note_review()
        self.page.evaluate("""() => {
            window.__directNoteReadingStops = 0;
            window.HeureuxNarrator.start = options => {
              options.onstate("playing");
              return {stop: () => { window.__directNoteReadingStops += 1; }};
            };
        }""")
        self.select_prompt(start=0, end=12)
        read = self.page.locator("[data-read-selection]")
        read.tap()
        expect(read).to_have_attribute("aria-pressed", "true")
        self.page.evaluate("document.activeElement.blur()")
        self.select_prompt(start=0, end=12)
        self.page.keyboard.press("d")
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné.",
        )
        expect(read).to_have_attribute("aria-pressed", "true")
        self.assertEqual(self.page.evaluate("window.__directNoteReadingStops"), 0)
        self.assertEqual(Annotation.objects.get(kind=AnnotationKind.NOTE).body, "Saved while reading.")
        provider.assert_called_once()
        expect(self.page.locator("[data-translation-panel]")).to_be_hidden()
        expect(self.page.locator("[data-note-panel]")).to_be_hidden()

    @override_settings(DEEPL_API_KEY="", TRANSLATION_API_URL="https://translate.test/")
    @mock.patch("study.views.notes._libretranslate_translation")
    @mock.patch("study.views.notes._deepl_translation")
    def test_direct_deepl_note_reports_missing_configuration_without_saving(self, deepl, libre):
        self.open_direct_deepl_note_review()
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-translate-note-selection]").tap()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "La traduction n’est pas configurée. Aucune note n’a été enregistrée.",
        )
        expect(self.page.locator("[data-translate-note-selection]")).to_be_enabled()
        self.assertFalse(Annotation.objects.exists())
        deepl.assert_not_called()
        libre.assert_not_called()

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="A saved translation.")
    def test_direct_deepl_note_only_button_leaves_highlighting_optional(self, provider):
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.evaluate("localStorage.setItem('theme', 'reader-dark')")
        self.open_direct_deepl_note_review()
        self.hold_direct_note_reply()
        self.select_prompt(start=0, end=12)
        quote = self.page.evaluate("window.getSelection().toString().trim()")
        save = self.page.get_by_role("button", name="Translate and add to Notes without highlighting")
        highlight = self.page.locator("[data-translate-note-selection]")
        save.tap()
        self.page.wait_for_function("() => typeof window.__releaseDirectNoteReply === 'function'")
        expect(self.page.locator("[data-translate-note-only-selection]")).to_have_attribute("aria-busy", "true")
        expect(highlight).to_be_disabled()
        expect(highlight).to_have_attribute("aria-busy", "false")
        self.page.evaluate("window.__releaseDirectNoteReply()")
        expect(self.page.locator("[data-annotation-toast]")).to_have_text("Note enregistrée.")
        expect(self.page.locator("[data-translate-note-only-label]")).to_have_text("Saved to Notes")
        expect(self.page.locator("[data-translation-panel]")).to_be_hidden()
        expect(self.page.locator("[data-note-panel]")).to_be_hidden()
        expect(self.page.locator("mark.user-highlight")).to_have_count(0)
        note = Annotation.objects.get(user=self.user)
        self.assertEqual((note.kind, note.quote, note.body), (AnnotationKind.NOTE, quote, "A saved translation."))
        expect(highlight).to_be_enabled()
        self.page.evaluate("window.__releaseDirectNoteReply = null")
        highlight.tap()
        self.page.wait_for_function("() => typeof window.__releaseDirectNoteReply === 'function'")
        self.page.evaluate("window.__releaseDirectNoteReply()")
        expect(self.page.locator("mark.user-highlight")).to_have_text(quote)
        self.assertEqual(Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE).pk, note.pk)
        provider.assert_called_once_with(quote, "test:fx")

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="Saved without highlighting.")
    def test_direct_deepl_note_shortcut_s_saves_without_highlighting(self, provider):
        self.open_direct_deepl_note_review()
        self.page.keyboard.press("s")
        provider.assert_not_called()
        self.select_prompt(start=0, end=12)
        quote = self.page.evaluate("window.getSelection().toString().trim()")
        self.page.keyboard.press("s")
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée.",
        )
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual(note.quote, quote)
        self.assertEqual(note.body, "Saved without highlighting.")
        self.assertEqual(note.task, self.task)
        self.assertFalse(Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).exists())
        expect(self.page.locator("mark.user-highlight")).to_have_count(0)
        expect(self.page.locator("[data-translation-panel]")).to_be_hidden()
        expect(self.page.locator("[data-note-panel]")).to_be_hidden()
        provider.assert_called_once()

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="Saved with cached assets.")
    def test_direct_deepl_note_shortcut_s_bypasses_previous_cached_scripts(self, provider):
        cookies = self.context.cookies()
        self.context.close()
        self.context = self.browser.new_context(service_workers="allow")
        self.context.add_cookies(cookies)
        self.page = self.context.new_page()
        self.open_direct_deepl_note_review()
        self.page.evaluate("""async () => {
          await navigator.serviceWorker.ready;
          if (!navigator.serviceWorker.controller) {
            await new Promise(resolve => {
              navigator.serviceWorker.addEventListener("controllerchange", resolve, {once: true});
            });
          }
          const names = await caches.keys();
          const cache = await caches.open(names.find(name => name.startsWith("heureux-")));
          for (const asset of [
            "/static/study/js/notes/selection-toolbar.js?v=23",
            "/static/study/js/notes/annotations.js?v=45",
          ]) {
            await cache.put(asset, new Response("window.__staleNoteScriptLoaded = true;", {
              headers: {"Content-Type": "application/javascript"},
            }));
          }
        }""")
        self.page.reload()
        self.page.wait_for_load_state("networkidle")
        self.assertFalse(self.page.evaluate("Boolean(window.__staleNoteScriptLoaded)"))
        self.select_prompt(start=0, end=12)
        quote = self.page.evaluate("window.getSelection().toString().trim()")
        self.page.keyboard.press("s")
        expect(self.page.locator("[data-annotation-toast]")).to_have_text("Note enregistrée.")
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual((note.quote, note.body), (quote, "Saved with cached assets."))
        self.assertFalse(Annotation.objects.filter(kind=AnnotationKind.HIGHLIGHT).exists())
        expect(self.page.locator("mark.user-highlight")).to_have_count(0)
        provider.assert_called_once()

    def test_direct_deepl_note_toolbar_fits_small_screens(self):
        self.open_direct_deepl_note_review()
        for width in (320, 360, 390):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.select_prompt(start=0, end=12)
                metrics = self.page.locator("[data-selection-translate]").evaluate("""
                    toolbar => {
                      const bounds = toolbar.getBoundingClientRect();
                      return {
                        left: bounds.left, right: bounds.right,
                        buttons: [...toolbar.querySelectorAll("button")].map(button => {
                          const rect = button.getBoundingClientRect();
                          return {width: rect.width, height: rect.height, right: rect.right};
                        })
                      };
                    }
                """)
                self.assertEqual(len(metrics["buttons"]), 7)
                self.assertGreaterEqual(metrics["left"], 0)
                self.assertLessEqual(metrics["right"], width)
                for button in metrics["buttons"]:
                    self.assertGreaterEqual(button["width"], 44)
                    self.assertGreaterEqual(button["height"], 44)
                    self.assertLessEqual(button["right"], metrics["right"])
                self.assert_no_horizontal_overflow()

    @mock.patch("study.views.notes._deepl_translation")
    def test_direct_deepl_note_rejects_excluded_english_glosses(self, provider):
        self.open_direct_deepl_note_review()
        self.select_prompt(start=0, end=12)
        self.page.locator("#card-front").evaluate("""
            root => {
              const english = document.createElement("p");
              english.dataset.annotationExclude = "";
              english.textContent = "An English gloss, not a French source.";
              root.append(english);
              const range = document.createRange();
              range.selectNodeContents(english);
              const selection = window.getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
              document.dispatchEvent(new Event("selectionchange"));
            }
        """)
        expect(self.page.locator("[data-copy-selection]")).to_be_visible()
        expect(self.page.locator("[data-translate-note-only-selection]")).to_be_hidden()
        expect(self.page.locator("[data-translate-note-selection]")).to_be_hidden()
        expect(self.page.locator("[data-highlight-selection]")).to_be_hidden()
        expect(self.page.locator("[data-note-selection]")).to_be_hidden()
        self.page.keyboard.press("s")
        self.page.keyboard.press("d")
        self.assertFalse(Annotation.objects.exists())
        provider.assert_not_called()

    @override_settings(DEEPL_API_KEY="test:fx")
    @mock.patch("study.views.notes._deepl_translation", return_value="A saved English note.")
    def test_direct_deepl_note_integrates_with_the_bilingual_eo3_response(self, provider):
        cache.clear()
        self.addCleanup(cache.clear)
        prompt = self.open_eo3_language_response()
        root = self.page.locator("[data-eo3-language]")
        root.get_by_role("button", name="Anglais", exact=True).click()
        english = root.locator('[data-eo3-english="nuance"]')
        self.select_prompt(target=english)
        expect(self.page.locator("[data-translate-note-selection]")).to_be_hidden()
        expect(self.page.locator("[data-translate-note-only-selection]")).to_be_hidden()
        provider.assert_not_called()
        root.get_by_role("button", name="Français", exact=True).click()
        french = root.locator('[data-eo3-french="argument-1-exemple"]')
        quote = french.text_content()
        source_key = root.get_attribute("data-annotation-source-key")
        self.select_prompt(target=french)
        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ) as saved:
            self.page.locator("[data-translate-note-selection]").click()
        self.assertEqual(saved.value.status, 201)
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné.",
        )
        expect(self.page.locator("[data-note-panel]")).to_be_hidden()
        expect(self.page.locator("[data-translation-panel]")).to_be_hidden()
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual((note.quote, note.body, note.source_key), (quote, "A saved English note.", source_key))
        self.assertEqual(note.task, prompt.theme.task)
        highlight = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        self.assertEqual((highlight.quote, highlight.source_key), (quote, source_key))
        expect(french.locator("mark.user-highlight")).to_have_text(quote)
        provider.assert_called_once_with(quote, "test:fx")

    def test_translation_panel_saves_the_translation_as_a_note(self):
        self.context.add_init_script(
            """
            window.Translator = {
              create: () => Promise.resolve({
                translate: (text) => Promise.resolve("EN: " + text),
              }),
            };
            """
        )
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        quote = prompt.inner_text()[:12]
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-translate-selection]").tap()

        panel = self.page.locator("[data-translation-panel]")
        panel.wait_for()
        note_button = panel.locator("[data-translation-note]")
        note_button.wait_for()

        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ) as create_response:
            note_button.tap()

        self.assertEqual(create_response.value.status, 201)
        panel.wait_for(state="hidden")
        self.page.get_by_text(
            "Note enregistrée et passage surligné.", exact=True
        ).wait_for()
        note = Annotation.objects.get(
            user=self.user,
            kind=AnnotationKind.NOTE,
        )
        self.assertEqual(note.quote, quote)
        self.assertEqual(note.body, "EN: " + quote)
        highlight = Annotation.objects.get(
            user=self.user,
            kind=AnnotationKind.HIGHLIGHT,
        )
        self.assertEqual(highlight.quote, quote)

    def test_translation_panel_note_only_preserves_existing_highlights(self):
        self.context.add_init_script(
            """
            window.Translator = {
              create: () => Promise.resolve({
                translate: text => Promise.resolve("EN: " + text),
              }),
            };
            """
        )
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")
        prompt = self.page.locator("#card-front .prompt-text")
        for has_highlight in (False, True):
            with self.subTest(has_highlight=has_highlight):
                if has_highlight:
                    self.select_prompt(start=0, end=12)
                    self.page.locator("[data-highlight-selection]").click()
                    expect(prompt.locator("mark.user-highlight")).to_have_count(1)
                before = list(Annotation.objects.filter(
                    user=self.user, kind=AnnotationKind.HIGHLIGHT,
                ).values())
                self.select_prompt(start=0, end=12)
                self.page.locator("[data-translate-selection]").click()
                panel = self.page.locator("[data-translation-panel]")
                panel.locator("[data-translation-note-only]").click()
                expect(panel).to_be_hidden()
                expect(self.page.locator("[data-annotation-toast]")).to_have_text(
                    "Note enregistrée.",
                )
                note = Annotation.objects.filter(
                    user=self.user, kind=AnnotationKind.NOTE,
                ).latest("pk")
                self.assertEqual(note.quote, prompt.inner_text()[:12])
                self.assertEqual(note.body, "EN: " + note.quote)
                self.assertEqual(list(Annotation.objects.filter(
                    user=self.user, kind=AnnotationKind.HIGHLIGHT,
                ).values()), before)
                expect(prompt.locator("mark.user-highlight")).to_have_count(
                    int(has_highlight),
                )

    @override_settings(TRANSLATION_API_URL="")
    def test_translation_fallback_can_save_the_source_without_highlighting(self):
        self.page.set_viewport_size({"width": 320, "height": 740})
        self.context.add_init_script("delete window.Translator;")
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        quote = self.page.evaluate("window.getSelection().toString().trim()")
        self.page.locator("[data-translate-selection]").click()
        panel = self.page.locator("[data-translation-panel]")
        expect(panel.locator("[data-translation-deepl]")).to_have_attribute(
            "aria-label", "Open DeepL",
        )
        expect(panel.locator("[data-translation-note]")).to_be_hidden()
        self.assert_no_horizontal_overflow()
        panel.get_by_role(
            "button", name="Add to note without highlighting", exact=True,
        ).click()
        expect(panel).to_be_hidden()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée.",
        )
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual(note.quote, quote)
        self.assertEqual(note.body, "")
        self.assertFalse(Annotation.objects.filter(
            user=self.user, kind=AnnotationKind.HIGHLIGHT,
        ).exists())

    def test_translation_note_only_failure_reenables_both_save_actions(self):
        self.context.add_init_script(
            """
            window.Translator = {
              create: () => Promise.resolve({
                translate: text => Promise.resolve("EN: " + text),
              }),
            };
            """
        )
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-translate-selection]").click()
        panel = self.page.locator("[data-translation-panel]")
        note_only = panel.locator("[data-translation-note-only]")
        pending = []
        create_route = "**" + reverse("study:annotation_create")
        self.page.route(create_route, lambda route: pending.append(route))
        note_only.click()
        expect(note_only).to_be_disabled()
        expect(panel.locator("[data-translation-note]")).to_be_disabled()
        self.assertEqual(len(pending), 1)
        pending[0].fulfill(
            status=503, content_type="application/json",
            body=json.dumps({"error": "Enregistrement indisponible."}),
        )
        expect(panel.locator("[data-translation-status-text]")).to_have_text(
            "Enregistrement indisponible.",
        )
        expect(panel).to_be_visible()
        expect(note_only).to_be_enabled()
        expect(panel.locator("[data-translation-note]")).to_be_enabled()
        self.assertFalse(Annotation.objects.filter(user=self.user).exists())
        self.page.unroute(create_route)
        note_only.click()
        expect(panel).to_be_hidden()
        self.assertEqual(Annotation.objects.filter(
            user=self.user, kind=AnnotationKind.NOTE,
        ).count(), 1)
        self.assertFalse(Annotation.objects.filter(
            user=self.user, kind=AnnotationKind.HIGHLIGHT,
        ).exists())

    def test_touch_toolbar_copy_note_and_highlight_preserve_selected_text(self):
        self.context.add_init_script("""
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {
                writeText: text => {
                  window.__touchCopiedText = text;
                  return Promise.resolve();
                },
              },
            });
        """)
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        selected = self.page.evaluate("window.getSelection().toString().trim()")
        self.page.locator("[data-copy-selection]").tap()
        self.page.wait_for_function(
            "text => window.__touchCopiedText === text", arg=selected,
        )
        self.page.locator("[data-note-selection]").tap()
        note_panel = self.page.locator("[data-note-panel]")
        expect(note_panel.locator("[data-note-source]")).to_have_text(selected)
        note_panel.locator("[data-note-body]").fill("My touch-selected passage.")
        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ):
            note_panel.locator("[data-note-save-close]").tap()
        expect(note_panel).to_be_hidden()
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual(note.quote, selected)
        self.assertEqual(note.body, "My touch-selected passage.")
        expect(prompt.locator("mark.user-highlight")).to_have_count(1)
        highlight = Annotation.objects.get(user=self.user, kind=AnnotationKind.HIGHLIGHT)
        delete_path = reverse("study:annotation_delete", args=[highlight.pk])
        self.select_prompt(start=0, end=12)
        with self.page.expect_response(
            lambda response: delete_path in response.url
        ):
            self.page.locator("[data-highlight-selection]").tap()
        expect(prompt.locator("mark.user-highlight")).to_have_count(0)
        self.assertTrue(Annotation.objects.filter(pk=note.pk).exists())

    @override_settings(TRANSLATION_API_URL="", DEEPL_API_KEY="")
    def test_translation_suggests_one_reused_deepl_tab_without_an_engine(self):
        self.context.add_init_script("delete window.Translator;")
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        selected = self.page.evaluate("window.getSelection().toString().trim()")
        self.page.locator("[data-translate-selection]").tap()

        panel = self.page.locator("[data-translation-panel]")
        panel.wait_for()
        deepl = panel.locator("[data-translation-deepl]")
        google = panel.locator("[data-translation-fallback]")
        panel.get_by_text(
            "On-device translation isn't available in this browser.",
            exact=True,
        ).wait_for()
        self.assertIn("is-suggested", deepl.get_attribute("class"))
        self.assertEqual(
            deepl.locator("[data-translation-deepl-label]").inner_text(), "Open DeepL",
        )
        self.assertEqual(
            deepl.get_attribute("href"),
            "https://www.deepl.com/en/translator#fr/en/" + quote(selected, safe="~()*!'"),
        )
        self.assertNotIn("noreferrer", deepl.get_attribute("rel"))
        self.assertEqual(deepl.get_attribute("referrerpolicy"), "no-referrer")
        expect(deepl.locator('[data-icon="deepl"]')).to_be_visible()
        self.assertNotIn("is-suggested", google.get_attribute("class"))
        self.assertIn("translate.google.com", google.get_attribute("href"))
        expect(google.locator('[data-icon="google"]')).to_be_visible()
        expect(panel.locator("[data-translation-output]")).to_be_hidden()
        expect(panel.locator("[data-translation-copy]")).to_be_hidden()
        expect(panel.locator("[data-translation-note]")).to_be_hidden()
        self.context.route(
            "https://www.deepl.com/**",
            lambda route: route.fulfill(
                body="<html><body>Translation destination</body></html>",
                content_type="text/html",
            ),
        )
        with self.page.expect_popup() as popup:
            deepl.tap()
        destination = popup.value
        destination.wait_for_load_state()
        self.assertEqual(urlsplit(destination.url).hostname, "www.deepl.com")
        self.assertEqual(
            unquote(urlsplit(destination.url).fragment), "fr/en/" + selected,
        )
        pages = len(self.context.pages)

        self.page.bring_to_front()
        panel.locator("[data-translation-close]").first.click()
        self.page.locator(".review__top").click(position={"x": 4, "y": 4})
        self.page.locator("[data-highlight-selection]").wait_for(state="hidden")
        self.select_prompt(start=0, end=5)
        second = self.page.evaluate("window.getSelection().toString().trim()")
        self.assertNotEqual(second, selected)
        self.page.locator("[data-translate-selection]").tap()
        expect(panel.locator("[data-translation-source]")).to_have_text(second)
        expect(deepl).to_have_attribute("aria-label", "Open DeepL")
        deepl.tap()
        destination.wait_for_url(re.compile(r"translator\?h=1#"))
        self.assertEqual(len(self.context.pages), pages)
        self.assertEqual(
            unquote(urlsplit(destination.url).fragment), "fr/en/" + second,
        )
        destination.close()

    def test_translation_uses_deepl_first_when_configured(self):
        self.context.add_init_script(
            """
            window.__localTranslations = 0;
            window.Translator = {create: () => Promise.resolve({
              translate: () => { window.__localTranslations += 1; return Promise.resolve("Local hello"); }
            })};
            """
        )
        calls = []

        def fake_deepl(text, key):
            calls.append((text, key))
            return "Hello from DeepL"

        with override_settings(DEEPL_API_KEY="test-key:fx", TRANSLATION_API_URL=""), \
                mock.patch("study.views.notes._deepl_translation", fake_deepl):
            self.page.goto(
                self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
            )
            self.page.locator("#card-front .prompt-text").wait_for()
            self.page.wait_for_load_state("networkidle")
            self.select_prompt(start=0, end=12)
            selected = self.page.evaluate("window.getSelection().toString().trim()")
            self.page.locator("[data-translate-selection]").tap()
            panel = self.page.locator("[data-translation-panel]")
            panel.get_by_text("Hello from DeepL", exact=True).wait_for()
            panel.get_by_text("Translated with DeepL.", exact=True).wait_for()
        self.assertEqual(calls, [(selected, "test-key:fx")])
        self.assertEqual(self.page.evaluate("window.__localTranslations"), 0)
        self.assertNotIn(
            "is-suggested", panel.locator("[data-translation-deepl]").get_attribute("class"),
        )

    def test_translation_falls_back_to_the_device_when_deepl_fails(self):
        self.context.add_init_script(
            """
            window.Translator = {create: () => Promise.resolve({
              translate: () => Promise.resolve("Local hello")
            })};
            """
        )

        def failing_deepl(text, key):
            raise OSError("DeepL unavailable")

        with override_settings(DEEPL_API_KEY="test-key", TRANSLATION_API_URL=""), \
                mock.patch("study.views.notes._deepl_translation", failing_deepl):
            self.page.goto(
                self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
            )
            self.page.locator("#card-front .prompt-text").wait_for()
            self.page.wait_for_load_state("networkidle")
            self.select_prompt(start=0, end=12)
            self.page.locator("[data-translate-selection]").tap()
            panel = self.page.locator("[data-translation-panel]")
            panel.get_by_text("Local hello", exact=True).wait_for()
            panel.get_by_text("Translated locally on this device.", exact=True).wait_for()
        expect(panel.locator("[data-translation-note]")).to_be_visible()

    def test_translation_uses_the_server_when_the_device_cannot_translate(self):
        class FakeResponse:
            def read(self):
                return json.dumps({"translatedText": "Hello there"}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        self.context.add_init_script("delete window.Translator;")
        with override_settings(
            TRANSLATION_API_URL="http://translate.test/translate"
        ), mock.patch(
            "study.views.notes.urllib.request.urlopen",
            lambda request, timeout=None: FakeResponse(),
        ):
            self.page.goto(
                self.live_server_url
                + reverse("study:review")
                + "?kind=spine&reset=1"
            )
            prompt = self.page.locator("#card-front .prompt-text")
            prompt.wait_for()
            self.page.wait_for_load_state("networkidle")
            self.select_prompt(start=0, end=12)
            self.page.locator("[data-translate-selection]").tap()

            panel = self.page.locator("[data-translation-panel]")
            panel.wait_for()
            panel.get_by_text("Hello there", exact=True).wait_for()
            panel.get_by_text("Translated on the server.", exact=True).wait_for()

    def test_selection_note_paste_and_close_saves_and_highlights(self):
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {
                readText: () => Promise.resolve("texte collé"),
              },
            });
            """
        )
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-note-selection]").click()

        panel = self.page.locator("[data-note-panel]")
        panel.wait_for()
        self.assertEqual(panel.locator("[data-note-save]").count(), 0)
        self.assertEqual(panel.locator("[data-note-undo]").count(), 0)
        panel.locator("[data-note-body]").fill("Avant ")

        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ) as create_response:
            panel.locator("[data-note-paste-close]").click()

        self.assertEqual(create_response.value.status, 201)
        panel.wait_for(state="hidden")
        self.page.get_by_text(
            "Note enregistrée et passage surligné.",
            exact=True,
        ).wait_for()
        self.assertEqual(
            Annotation.objects.get(
                user=self.user,
                kind=AnnotationKind.NOTE,
            ).body,
            "Avant texte collé",
        )
        highlight = Annotation.objects.get(
            user=self.user,
            kind=AnnotationKind.HIGHLIGHT,
        )
        self.assertEqual(highlight.quote, prompt.inner_text()[:12])
        prompt.locator("mark.user-highlight").wait_for()

    def test_selection_note_save_and_close_stores_note_and_highlight(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-note-selection]").click()

        panel = self.page.locator("[data-note-panel]")
        panel.wait_for()
        panel.locator("[data-note-body]").fill("À retenir avec **attention**.")

        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ) as save_close_response:
            panel.locator("[data-note-save-close]").click()

        self.assertEqual(save_close_response.value.status, 201)
        panel.wait_for(state="hidden")
        self.page.get_by_text(
            "Note enregistrée et passage surligné.",
            exact=True,
        ).wait_for()
        self.assertEqual(
            Annotation.objects.get(
                user=self.user,
                kind=AnnotationKind.NOTE,
            ).body,
            "À retenir avec **attention**.",
        )
        highlight = Annotation.objects.get(
            user=self.user,
            kind=AnnotationKind.HIGHLIGHT,
        )
        self.assertEqual(highlight.quote, prompt.inner_text()[:12])
        prompt.locator("mark.user-highlight").wait_for()

    def test_selection_note_save_only_does_not_highlight(self):
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        quote = self.page.evaluate("window.getSelection().toString().trim()")
        self.page.locator("[data-note-selection]").click()
        panel = self.page.locator("[data-note-panel]")
        panel.locator("[data-note-body]").fill("Une note **sans surlignage**.")
        panel.get_by_role(
            "button", name="Enregistrer sans surligner", exact=True,
        ).click()
        expect(panel).to_be_hidden()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée.",
        )
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual(note.quote, quote)
        self.assertEqual(note.body, "Une note **sans surlignage**.")
        self.assertFalse(Annotation.objects.filter(
            user=self.user, kind=AnnotationKind.HIGHLIGHT,
        ).exists())
        self.page.reload()
        expect(self.page.locator("mark.user-highlight")).to_have_count(0)

    def test_stale_selection_note_save_does_not_close_a_new_note_panel(self):
        self.context.add_init_script(
            """
            (() => {
              const originalFetch = window.fetch.bind(window);
              window.__releaseSelectionNoteSave = [];
              window.__heldSelectionNoteSave = false;
              window.fetch = (url, options) => {
                const body = String((options && options.body) || "");
                if (
                  !window.__heldSelectionNoteSave
                  && body.includes("kind=note")
                ) {
                  window.__heldSelectionNoteSave = true;
                  return new Promise((resolve, reject) => {
                    window.__releaseSelectionNoteSave.push(() => {
                      originalFetch(url, options).then(resolve, reject);
                    });
                  });
                }
                return originalFetch(url, options);
              };
            })();
            """
        )
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")

        self.select_prompt(start=0, end=12)
        self.page.locator("[data-note-selection]").click()
        panel = self.page.locator("[data-note-panel]")
        panel.wait_for()
        panel.locator("[data-note-body]").fill("Première note.")
        panel.locator("[data-note-save-close]").click()
        self.page.wait_for_function(
            "() => window.__releaseSelectionNoteSave.length === 1"
        )

        panel.locator("[data-note-cancel]").click()
        panel.wait_for(state="hidden")
        self.select_prompt(start=1, end=10)
        self.page.locator("[data-note-selection]").click()
        panel.wait_for()
        panel.locator("[data-note-body]").fill("Nouvelle note non enregistrée.")

        self.page.evaluate("window.__releaseSelectionNoteSave[0]()")
        self.page.get_by_text(
            "Note enregistrée et passage surligné.",
            exact=True,
        ).wait_for()
        self.assertTrue(panel.is_visible())
        self.assertEqual(
            panel.locator("[data-note-body]").input_value(),
            "Nouvelle note non enregistrée.",
        )
        self.assertEqual(
            Annotation.objects.filter(
                user=self.user,
                kind=AnnotationKind.NOTE,
            ).count(),
            1,
        )
        self.assertEqual(
            Annotation.objects.filter(
                user=self.user,
                kind=AnnotationKind.HIGHLIGHT,
            ).count(),
            1,
        )

    def test_selection_toolbar_reads_with_premium_french_voice(self):
        self.context.add_init_script(
            """
            (() => {
              window.__speechClickTask = false;
              document.addEventListener("click", () => {
                window.__speechClickTask = true;
                setTimeout(() => {
                  window.__speechClickTask = false;
                }, 0);
              }, true);
              const voices = [
                {
                  name: "Audrey Premium",
                  voiceURI: "com.apple.voice.premium.fr-FR.Audrey",
                  lang: "fr-FR",
                  localService: true,
                  default: false,
                },
                {
                  name: "English",
                  voiceURI: "english",
                  lang: "en-US",
                  localService: true,
                  default: true,
                },
              ];
              const synthesis = {
                getVoices: () => voices,
                addEventListener: () => {},
                cancel: () => {
                  window.__speechCancelCount =
                    (window.__speechCancelCount || 0) + 1;
                },
                resume: () => {},
                speak: utterance => {
                  if (!window.__speechClickTask) return;
                  window.__spokenFrench = {
                    text: utterance.text,
                    lang: utterance.lang,
                    rate: utterance.rate,
                    voice: utterance.voice && utterance.voice.name,
                    startedInClick: window.__speechClickTask,
                  };
                },
              };
              class FakeUtterance {
                constructor(text) {
                  this.text = text;
                  this.lang = "";
                  this.rate = 1;
                  this.pitch = 1;
                  this.voice = null;
                }
              }
              Object.defineProperty(window, "speechSynthesis", {
                configurable: true,
                value: synthesis,
              });
              Object.defineProperty(window, "SpeechSynthesisUtterance", {
                configurable: true,
                value: FakeUtterance,
              });
            })();
            """
        )
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        card_read = self.page.locator("[data-review-card] [data-read-aloud]")
        card_read.click()
        self.page.wait_for_function("() => Boolean(window.__spokenFrench)")
        self.assertEqual(card_read.get_attribute("aria-pressed"), "true")
        self.page.evaluate("window.__spokenFrench = null")
        self.select_prompt(start=0, end=12)
        selected = self.page.evaluate("window.getSelection().toString().trim()")
        read_button = self.page.locator("[data-read-selection]")

        read_button.click()
        self.page.wait_for_function("() => Boolean(window.__spokenFrench)")
        self.assertEqual(read_button.get_attribute("aria-pressed"), "true")
        self.assertEqual(
            self.page.evaluate("window.__spokenFrench"),
            {
                "text": selected,
                "lang": "fr-FR",
                "rate": 0.85,
                "voice": "Audrey Premium",
                "startedInClick": True,
            },
        )
        self.assertGreaterEqual(
            self.page.evaluate("window.__speechCancelCount || 0"),
            1,
        )
        self.assertEqual(card_read.get_attribute("aria-pressed"), "false")
        self.assertEqual(
            self.page.evaluate("window.getSelection().toString().trim()"),
            selected,
        )

        read_button.click()
        self.assertEqual(read_button.get_attribute("aria-pressed"), "false")

    def test_pen_approach_keeps_touch_toolbar_stationary(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        self.page.locator("#card-front .prompt-text").wait_for()
        self.page.wait_for_load_state("networkidle")
        self.select_prompt()

        metrics = self.page.locator("[data-selection-translate]").evaluate(
            """
            async toolbar => {
              const html = document.documentElement;
              delete html.dataset.inputMode;
              const before = toolbar.getBoundingClientRect();
              toolbar.querySelector('button').dispatchEvent(
                new PointerEvent('pointerover', {
                  bubbles: true,
                  pointerId: 61,
                  pointerType: 'pen',
                  isPrimary: true,
                  clientX: before.left + 24,
                  clientY: before.top + 24,
                })
              );
              await new Promise(resolve =>
                requestAnimationFrame(() => requestAnimationFrame(resolve))
              );
              const after = toolbar.getBoundingClientRect();
              const dot = document.querySelector('[data-pen-cursor]');
              return {
                inputMode: html.dataset.inputMode || '',
                leftDelta: Math.abs(after.left - before.left),
                topDelta: Math.abs(after.top - before.top),
                widthDelta: Math.abs(after.width - before.width),
                dotVisible: dot.classList.contains('is-visible'),
                dotBackground: getComputedStyle(dot).backgroundColor,
              };
            }
            """
        )

        self.assertEqual(metrics["inputMode"], "")
        self.assertLessEqual(metrics["leftDelta"], 1)
        self.assertLessEqual(metrics["topDelta"], 1)
        self.assertLessEqual(metrics["widthDelta"], 1)
        self.assertTrue(metrics["dotVisible"])
        self.assertEqual(metrics["dotBackground"], "rgb(227, 38, 59)")

    def test_pen_pointer_is_red_stable_and_recovers_after_cancel(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.select_prompt()

        metrics = prompt.evaluate(
            """
            async prompt => {
              const html = document.documentElement;
              const toolbar = document.querySelector(
                '[data-selection-translate]'
              );
              const dot = document.querySelector('[data-pen-cursor]');
              delete html.dataset.inputMode;
              html.classList.remove('pen-cursor-hidden');
              dot.classList.remove('is-visible', 'is-pressed');
              const rootMutations = [];
              const toolbarMutations = [];
              const dotMutations = [];
              const rootObserver = new MutationObserver(records => {
                rootMutations.push(...records);
              });
              const toolbarObserver = new MutationObserver(records => {
                toolbarMutations.push(...records);
              });
              const dotObserver = new MutationObserver(records => {
                dotMutations.push(...records);
              });
              rootObserver.observe(html, {
                attributes: true,
                attributeFilter: ['data-input-mode', 'class'],
              });
              toolbarObserver.observe(toolbar, {
                attributes: true,
                attributeFilter: ['style'],
              });
              dotObserver.observe(dot, {
                attributes: true,
                attributeFilter: ['style'],
              });

              for (let index = 0; index < 120; index += 1) {
                prompt.dispatchEvent(new PointerEvent('pointermove', {
                  bubbles: true,
                  pointerId: 71,
                  pointerType: 'pen',
                  isPrimary: true,
                  clientX: 80 + index,
                  clientY: 180 + (index % 4),
                }));
              }
              await new Promise(resolve =>
                requestAnimationFrame(() => requestAnimationFrame(resolve))
              );

              const originalRangeRect = Range.prototype.getBoundingClientRect;
              const viewport = window.visualViewport;
              const viewportBottom = viewport
                ? viewport.offsetTop + viewport.height
                : window.innerHeight;
              const highFrequency = {
                inputModeMutations: rootMutations.filter(
                  mutation => mutation.attributeName === 'data-input-mode'
                ).length,
                cursorClassMutations: rootMutations.filter(
                  mutation => mutation.attributeName === 'class'
                ).length,
                toolbarStyleMutations: toolbarMutations.length,
                dotStyleMutations: dotMutations.length,
              };
              let rangeTop = 300;
              Range.prototype.getBoundingClientRect = function () {
                return new DOMRect(40, rangeTop, 310, 20);
              };
              window.dispatchEvent(new Event('resize'));
              await new Promise(resolve =>
                requestAnimationFrame(() => requestAnimationFrame(resolve))
              );
              const primaryToolbarRect = toolbar.getBoundingClientRect();
              const primaryGap = primaryToolbarRect.top - (rangeTop + 20);
              const primaryCenterDelta = Math.abs(
                (primaryToolbarRect.left + primaryToolbarRect.right) / 2 - 195
              );

              rangeTop = viewportBottom - 34;
              window.dispatchEvent(new Event('resize'));
              await new Promise(resolve =>
                requestAnimationFrame(() => requestAnimationFrame(resolve))
              );
              prompt.dispatchEvent(new PointerEvent('pointerdown', {
                bubbles: true,
                pointerId: 72,
                pointerType: 'pen',
                isPrimary: true,
                button: 0,
                clientX: 120,
                clientY: viewportBottom - 24,
              }));
              prompt.dispatchEvent(new PointerEvent('pointercancel', {
                bubbles: true,
                pointerId: 72,
                pointerType: 'pen',
                isPrimary: true,
                clientX: 120,
                clientY: viewportBottom - 24,
              }));
              await new Promise(resolve => setTimeout(resolve, 100));
              prompt.dispatchEvent(new PointerEvent('pointermove', {
                bubbles: true,
                pointerId: 71,
                pointerType: 'pen',
                isPrimary: true,
                clientX: 205,
                clientY: 205,
              }));
              await new Promise(resolve => setTimeout(resolve, 400));

              const toolbarRect = toolbar.getBoundingClientRect();
              const dotStyle = getComputedStyle(dot);
              const stable = {
                inputModeMutations: highFrequency.inputModeMutations,
                cursorClassMutations: highFrequency.cursorClassMutations,
                toolbarStyleMutations: highFrequency.toolbarStyleMutations,
                dotStyleMutations: highFrequency.dotStyleMutations,
                inputMode: html.dataset.inputMode,
                cursorHidden: html.classList.contains('pen-cursor-hidden'),
                mainCursor: getComputedStyle(
                  document.getElementById('main')
                ).cursor,
                dotBackground: dotStyle.backgroundColor,
                dotOpacity: dotStyle.opacity,
                dotTransform: dot.style.transform,
                dotPressed: dot.classList.contains('is-pressed'),
                toolbarBorder: getComputedStyle(toolbar).borderColor,
                toolbarVisible: !toolbar.classList.contains('hidden'),
                toolbarBottom: toolbarRect.bottom,
                selectionTop: viewportBottom - 34,
                viewportBottom,
                primaryGap,
                primaryCenterDelta,
                targets: [...toolbar.querySelectorAll(
                  'button:not([hidden])'
                )].map(button => {
                  const rect = button.getBoundingClientRect();
                  return {
                    width: rect.width,
                    height: rect.height,
                    touchAction: getComputedStyle(button).touchAction,
                  };
                }),
              };
              Range.prototype.getBoundingClientRect = originalRangeRect;

              document.dispatchEvent(new PointerEvent('pointerout', {
                bubbles: true,
                pointerId: 71,
                pointerType: 'pen',
                isPrimary: true,
                relatedTarget: null,
              }));
              await new Promise(resolve => setTimeout(resolve, 500));
              stable.cursorReleased =
                !html.classList.contains('pen-cursor-hidden');
              stable.dotHidden = !dot.classList.contains('is-visible');
              rootObserver.disconnect();
              toolbarObserver.disconnect();
              dotObserver.disconnect();
              return stable;
            }
            """
        )

        self.assertEqual(metrics["inputModeMutations"], 1)
        self.assertEqual(metrics["cursorClassMutations"], 1)
        self.assertLessEqual(metrics["toolbarStyleMutations"], 2)
        self.assertLessEqual(metrics["dotStyleMutations"], 2)
        self.assertEqual(metrics["inputMode"], "pen")
        self.assertTrue(metrics["cursorHidden"])
        self.assertEqual(metrics["mainCursor"], "none")
        self.assertEqual(metrics["dotBackground"], "rgb(227, 38, 59)")
        self.assertEqual(metrics["dotOpacity"], "1")
        self.assertIn("translate3d(205px, 205px", metrics["dotTransform"])
        self.assertFalse(metrics["dotPressed"])
        self.assertEqual(metrics["toolbarBorder"], "rgb(227, 38, 59)")
        self.assertTrue(metrics["toolbarVisible"])
        self.assertGreaterEqual(metrics["primaryGap"], 27)
        self.assertLessEqual(metrics["primaryGap"], 29)
        self.assertLessEqual(metrics["primaryCenterDelta"], 1)
        self.assertLessEqual(
            metrics["toolbarBottom"],
            metrics["viewportBottom"] - 8,
        )
        self.assertGreaterEqual(
            metrics["selectionTop"] - metrics["toolbarBottom"],
            27,
        )
        self.assertTrue(
            all(
                target["width"] >= 48
                and target["height"] >= 48
                and target["touchAction"] == "manipulation"
                for target in metrics["targets"]
            )
        )
        self.assertTrue(metrics["cursorReleased"])
        self.assertTrue(metrics["dotHidden"])

    def test_selection_toolbar_hides_after_selection_collapses(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.select_prompt()

        hidden = prompt.evaluate(
            """
            async prompt => {
              const rangeRect = window.getSelection()
                .getRangeAt(0)
                .getBoundingClientRect();
              const eventData = {
                bubbles: true,
                pointerId: 81,
                pointerType: 'pen',
                isPrimary: true,
                clientX: rangeRect.left + Math.min(20, rangeRect.width / 2),
                clientY: rangeRect.top + Math.min(10, rangeRect.height / 2),
              };
              prompt.dispatchEvent(new PointerEvent('pointerdown', {
                ...eventData,
                button: 0,
              }));
              window.getSelection().removeAllRanges();
              document.dispatchEvent(new Event('selectionchange'));
              prompt.dispatchEvent(new PointerEvent('pointerup', eventData));
              await new Promise(resolve => setTimeout(resolve, 120));
              return document.querySelector(
                '[data-selection-translate]'
              ).classList.contains('hidden');
            }
            """
        )

        self.assertTrue(hidden)

    def test_expired_session_does_not_fake_unhighlight_success(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.save_current_prompt_highlight()
        prompt.locator("mark.user-highlight").wait_for()

        self.select_prompt()
        highlight_button = self.page.locator("[data-highlight-selection]")
        self.assertEqual(
            highlight_button.get_attribute("aria-label"),
            "Unhighlight selected text",
        )
        session_key = next(
            cookie["value"]
            for cookie in self.context.cookies()
            if cookie["name"] == "sessionid"
        )
        Session.objects.filter(session_key=session_key).delete()

        with self.page.expect_response(
            lambda response: (
                "/notes/" in response.url
                and "/supprimer/" in response.url
            )
        ):
            highlight_button.click()
        expect(highlight_button).to_be_enabled()
        self.page.locator(
            "[data-annotation-toast]",
            has_text="Votre session a expiré",
        ).wait_for()
        self.assertEqual(prompt.locator("mark.user-highlight").count(), 1)
        self.assertTrue(
            Annotation.objects.filter(
                user=self.user,
                kind=AnnotationKind.HIGHLIGHT,
            ).exists()
        )

    def test_partial_unhighlight_preserves_mutation_error_and_allows_retry(self):
        path = reverse("study:dashboard")
        highlights = [
            Annotation.objects.create(
                user=self.user,
                kind=AnnotationKind.HIGHLIGHT,
                source_path=path,
                source_key="regression:partial-unhighlight",
                quote=quote,
                start_offset=start,
                end_offset=end,
            )
            for quote, start, end in (("Bon", 0, 3), ("jour", 3, 7))
        ]
        self.page.goto(self.live_server_url + path)
        self.page.evaluate(
            """
            () => {
              const root = document.createElement("p");
              root.id = "partial-unhighlight";
              root.dataset.annotationRoot = "";
              root.dataset.annotationSourceKey = "regression:partial-unhighlight";
              root.textContent = "Bonjour";
              document.getElementById("main").appendChild(root);
            }
            """
        )
        target = self.page.locator("#partial-unhighlight")
        expect(target.locator("mark.user-highlight")).to_have_count(2)
        self.select_prompt(target=target)
        button = self.page.locator("[data-highlight-selection]")
        expect(button).to_have_attribute("aria-label", "Unhighlight selected text")

        delete_url = self.live_server_url + reverse(
            "study:annotation_delete", args=[highlights[1].pk]
        )
        source_url = self.live_server_url + reverse("study:annotations_for_source")
        self.page.route(delete_url, lambda route: route.fulfill(
            status=503, json={"error": "Suppression indisponible. Réessayez."}
        ))
        self.page.route(source_url + "?*", lambda route: route.fulfill(
            status=503, json={"error": "Chargement indisponible."}
        ))
        with self.page.expect_request(lambda request: source_url in request.url):
            button.click()
        expect(button).to_be_enabled()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Suppression indisponible. Réessayez."
        )
        expect(target.locator("mark.user-highlight")).to_have_count(1)
        expect(target.locator("mark.user-highlight")).to_have_attribute(
            "data-highlight-id", str(highlights[1].pk)
        )
        self.assertFalse(Annotation.objects.filter(pk=highlights[0].pk).exists())
        self.assertTrue(Annotation.objects.filter(pk=highlights[1].pk).exists())

        self.page.unroute(delete_url)
        self.page.unroute(source_url + "?*")
        self.select_prompt(target=target.locator("mark.user-highlight"))
        expect(button).to_have_attribute("aria-label", "Unhighlight selected text")
        button.click()
        expect(button).to_be_enabled()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Surlignage supprimé."
        )
        expect(target.locator("mark.user-highlight")).to_have_count(0)
        self.assertFalse(
            Annotation.objects.filter(pk__in=[item.pk for item in highlights]).exists()
        )

    def test_legacy_response_highlight_renders_inside_new_annotation_root(self):
        response = self.first.response
        detail_url = response_detail_url(response)
        quote = response.arguments.get().exemple
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote=quote,
            source_path=detail_url,
            source_key="",
            start_offset=0,
            end_offset=len(quote),
        )

        self.page.goto(self.live_server_url + detail_url)
        self.page.wait_for_load_state("networkidle")
        restored = self.page.locator(
            ".answer-columns mark.user-highlight",
            has_text=quote,
        )

        restored.wait_for(timeout=5000)
        self.assertEqual(restored.text_content(), quote)

    def test_personalized_response_keeps_unchanged_text_highlighted(self):
        response = self.first.response
        detail_url = response_detail_url(response)
        self.page.goto(self.live_server_url + detail_url)
        target = self.page.locator(".arg__part p").first
        target.wait_for()
        quote = target.text_content()
        target.evaluate(
            """
            element => {
              const range = document.createRange();
              range.selectNodeContents(element);
              const selection = window.getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
              document.dispatchEvent(new Event("selectionchange"));
            }
            """
        )
        highlight_button = self.page.locator("[data-highlight-selection]")
        highlight_button.wait_for(state="visible")
        with self.page.expect_response(
            lambda browser_response: (
                reverse("study:annotation_create") in browser_response.url
            )
        ):
            highlight_button.click()
        target.locator("mark.user-highlight").wait_for()
        saved = Annotation.objects.get(
            user=self.user,
            kind=AnnotationKind.HIGHLIGHT,
        )

        argument = response.arguments.get()
        PersonalResponse.objects.create(
            user=self.user,
            response=response,
            reformulation=(
                "Une nouvelle reformulation beaucoup plus longue déplace "
                "le reste de la réponse."
            ),
            position="Ma position personnelle ajoute encore du texte.",
            position_claire="Une introduction personnelle détaillée.",
            arguments=[
                {
                    "order": argument.order,
                    "idea": "Mon idée personnalisée.",
                    "developpement": "Un développement ajouté avant l'exemple.",
                    "exemple": argument.exemple,
                    "consequence": "Une conséquence personnalisée.",
                }
            ],
            nuance="Ma nuance personnelle.",
            conclusion="Ma conclusion personnelle.",
        )

        self.page.goto(self.live_server_url + detail_url + "?saved=1")
        restored = self.page.locator(
            "mark.user-highlight",
            has_text=quote,
        )
        restored.wait_for()
        self.assertEqual(restored.text_content(), quote)
        saved.refresh_from_db()
        self.assertEqual(saved.quote, quote)

    def test_eo2_delivery_reorder_keeps_unchanged_questions_highlighted(self):
        from study.catalogue import registry as catalogue
        from study.notes.anchors import _render_questions
        from study.expression.eo.history import variant_annotation_key
        from study.expression.eo.tache_2.dialogues import dialogue_response

        self._import_eo_tache_two_content()
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="tache2:mai:batch-02:subject-10",
        )
        old = catalogue.tache_two_location_history()["furniture-delivery-service"].revisions[0]
        previous = dialogue_response(old)
        old_key = variant_annotation_key(prompt, previous, tache_two_dialogue=old)
        detail_path = prompt_detail_url(prompt)
        review_path = (
            reverse("study:review")
            + f"?kind=spine&response={prompt.response_id}&prompt={prompt.pk}"
        )
        prompts = list(prompt.response.prompts.filter(is_active=True).select_related("theme__task__part"))
        for surface, path in (("detail", detail_path), ("back", review_path)):
            rendered = _render_questions(prompt, previous, surface, prompts, dialogue=old)
            start, end = rendered.fields[(3, "question")]
            Annotation.objects.create(
                user=self.user, task=prompt.theme.task, kind=AnnotationKind.HIGHLIGHT,
                source_path=path, source_key=old_key + (":back" if surface == "back" else ""),
                quote=rendered.slice(start, end), start_offset=start, end_offset=end,
                prefix=rendered.slice(max(0, start - 160), start),
                suffix=rendered.slice(end, end + 160),
            )
        self.page.goto(self.live_server_url + detail_path)
        expect(self.page.locator(
            '[data-question-highlight-text="2"] mark.user-highlight',
        )).to_have_text(old.questions[2].question)
        expect(self.page.locator('[data-question-highlight-text="3"]')).to_have_text(
            "Si le canapé ne passe pas par l'escalier, quelles solutions proposez-vous ?",
        )
        with self.page.expect_response(
            lambda response: reverse("study:annotations_for_source") in response.url,
        ) as highlight_response:
            self.page.goto(self.live_server_url + review_path)
        self.assertEqual(highlight_response.value.status, 200)
        self.page.locator("#card-front .prompt-text").wait_for()
        self.page.locator("#reveal").click()
        expect(self.page.locator(
            '#card-back [data-question-highlight-text="2"] mark.user-highlight',
        )).to_have_text(old.questions[2].question)

    def test_eo2_location_edits_preserve_visible_highlights_on_detail_and_review(self):
        from study.catalogue import registry as catalogue
        from study.notes.anchors import _render_questions
        from study.expression.eo.history import variant_annotation_key
        from study.expression.eo.tache_2.dialogues import dialogue_response

        self._import_eo_tache_two_content()
        key, current = next(
            (key, value) for key, value in catalogue.tache_two_dialogues().items()
            if value.group == "estate-agent-housing-options"
        )
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(content_key=key)
        old = catalogue.tache_two_location_history()[current.group].revisions[0]
        previous = dialogue_response(old)
        old_key = variant_annotation_key(prompt, previous, tache_two_dialogue=old)
        detail_path = prompt_detail_url(prompt)
        review_path = (
            reverse("study:review")
            + f"?kind=spine&response={prompt.response_id}&prompt={prompt.pk}"
        )
        prompts = list(prompt.response.prompts.filter(is_active=True).select_related("theme__task__part"))
        marks = []
        for surface, number, quote, path in (
            ("detail", 1, old.questions[0].question, detail_path),
            ("detail", 3, "Beltline", detail_path),
            ("back", 3, "Bridgeland", review_path),
        ):
            rendered = _render_questions(prompt, previous, surface, prompts, dialogue=old)
            left, right = rendered.fields[(number, "question")]
            start = rendered.text.index(quote.encode("utf-16-le"), left * 2, right * 2) // 2
            end = start + len(quote.encode("utf-16-le")) // 2
            marks.append(Annotation.objects.create(
                user=self.user, task=prompt.theme.task, kind=AnnotationKind.HIGHLIGHT,
                source_path=path, source_key=old_key + (":back" if surface == "back" else ""),
                quote=quote, start_offset=start, end_offset=end,
                prefix=rendered.slice(max(0, start - 160), start),
                suffix=rendered.slice(end, end + 160),
                body="My preserved learning note.",
            ))

        self.page.goto(self.live_server_url + detail_path)
        for mark, quote in zip(marks[:2], (old.questions[0].question, "Capitol Hill")):
            expect(self.page.locator(f'[data-highlight-id="{mark.pk}"]')).to_have_text(quote)
        self.page.goto(self.live_server_url + review_path)
        self.page.locator("#card-front .prompt-text").wait_for()
        expect(self.page.locator("#card-front .prompt-text")).to_have_text(prompt.text)
        self.save_current_prompt_highlight()
        front = Annotation.objects.filter(user=self.user).latest("pk")
        front.source_key = old_key + ":front"
        front.save(update_fields=["source_key"])
        self.page.reload()
        expect(self.page.locator(f'#card-front [data-highlight-id="{front.pk}"]')).to_be_visible()
        self.page.locator("#reveal").click()
        expect(self.page.locator(f'#card-back [data-highlight-id="{marks[2].pk}"]')).to_have_text("Ballard")
        for mark in marks:
            mark.refresh_from_db()
            self.assertEqual(mark.body, "My preserved learning note.")

    def test_eo2_personalization_only_resets_highlights_on_changed_text(self):
        self._import_eo_tache_two_content()
        prompt = Prompt.objects.select_related("response", "theme__task__part").get(
            content_key="tache2:janvier:batch-01:subject-01",
        )
        self.assertTrue(prompt.response.semantic_group)
        detail_url = self.live_server_url + prompt_detail_url(prompt)
        edit_url = self.live_server_url + reverse(
            "study:edit_response", args=["eo", "tache-2", prompt.pk],
        )
        review_url = (
            self.live_server_url + reverse("study:review")
            + f"?kind=spine&response={prompt.response_id}&prompt={prompt.pk}&reset=1"
        )
        self.page.set_viewport_size({"width": 1183, "height": 844})
        self.page.goto(detail_url)
        questions = self.page.locator("[data-question-highlight-text]")
        for number in (0, 1, 2):
            self.save_current_prompt_highlight(questions.nth(number))
        self.assertEqual(Annotation.objects.filter(user=self.user).count(), 3)
        legacy = Annotation.objects.filter(user=self.user).latest("pk")
        legacy.source_key = "tache-two:janvier:batch-1:subject-1"
        legacy.save(update_fields=["source_key"])

        self.page.goto(edit_url)
        self.page.get_by_label("Ma note sur la consigne (en anglais)").fill(
            "You are buying practical items from a friend before the move."
        )
        with self.page.expect_navigation():
            self.page.locator(".response-edit button[type='submit']").click()
        for number in (0, 1, 2):
            expect(questions.nth(number).locator("mark.user-highlight")).to_have_count(1)
        note = self.page.locator("details.eo2-prompt-note")
        expect(note).not_to_have_attribute("open", "")
        note.locator("summary").click()
        expect(
            note.get_by_text(
                "You are buying practical items from a friend before the move.",
                exact=True,
            )
        ).to_be_visible()

        self.page.goto(review_url)
        self.page.locator("#card-front .prompt-text").wait_for()
        self.save_current_prompt_highlight()
        self.page.locator("#reveal").click()
        self.save_current_prompt_highlight(
            self.page.locator("#card-back [data-question-highlight-text='2']")
        )
        self.page.goto(edit_url)
        self.page.locator("[name='questions-0-question']").fill(
            "Quel budget faut-il prévoir pour toute une semaine avec les enfants ?"
        )
        self.assertEqual(
            self.page.locator("textarea[name$='-response']").count(),
            0,
        )
        with self.page.expect_navigation():
            self.page.locator(".response-edit button[type='submit']").click()
        expect(questions.nth(0).locator("mark.user-highlight")).to_have_count(0)
        for number in (1, 2):
            expect(questions.nth(number).locator("mark.user-highlight")).to_have_count(1)
        self.assertEqual(Annotation.objects.filter(user=self.user).count(), 5)

        self.page.goto(review_url)
        expect(self.page.locator("#card-front .prompt-text mark.user-highlight")).to_have_count(1)
        self.page.locator("#reveal").click()
        expect(self.page.locator(
            "#card-back [data-question-highlight-text='2'] mark.user-highlight"
        )).to_have_count(1)
        self.page.goto(detail_url)
        personal = PersonalResponse.objects.get(user=self.user, response=prompt.response)
        private_arguments = list(personal.arguments)
        private_arguments[1] = {
            **private_arguments[1],
            "developpement": "Le samedi matin me convient.",
        }
        personal.arguments = private_arguments
        personal.save(update_fields=["arguments"])
        self.page.reload()
        self.assertEqual(
            self.page.locator("[data-question-highlight-response]").count(),
            0,
        )
        self.assertNotIn("Le samedi matin me convient.", self.page.locator("main").inner_text())
        self.page.goto(edit_url)
        self.page.locator("[name='questions-2-question']").fill("Où peut-on se retrouver demain ?")
        with self.page.expect_navigation():
            self.page.locator(".response-edit button[type='submit']").click()
        expect(questions.nth(1).locator("mark.user-highlight")).to_have_count(1)
        expect(questions.nth(2).locator("mark.user-highlight")).to_have_count(0)
        self.assertEqual(Annotation.objects.filter(user=self.user).count(), 5)
        personal.refresh_from_db()
        self.assertEqual(
            personal.arguments[1]["developpement"],
            "Le samedi matin me convient.",
        )
        self.select_prompt(target=questions.nth(1))
        toggle = self.page.locator("[data-highlight-selection]")
        expect(toggle).to_have_attribute("aria-label", "Unhighlight selected text")
        with self.page.expect_response(
            lambda result: "/notes/" in result.url and "/supprimer/" in result.url
        ):
            toggle.click()
        expect(questions.nth(1).locator("mark.user-highlight")).to_have_count(0)
        self.assertEqual(Annotation.objects.filter(user=self.user).count(), 4)

    def test_mobile_review_recovers_a_rotated_presentation_token(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        first_prompt = prompt.text_content()
        self.page.locator("#reveal").click()

        session = ReviewSession.load(self.user)
        active_card = session.current_card
        session.presentation_token = "replacement-token"
        session.save(update_fields=["presentation_token"])

        self.page.locator('[data-action="revisit"]').click()
        self.page.wait_for_function(
            """
            previous => {
              const current = document.querySelector("#card-front .prompt-text");
              return current && current.textContent !== previous;
            }
            """,
            arg=first_prompt,
        )

        active_card.refresh_from_db()
        self.assertTrue(active_card.needs_revisit)
        self.assertEqual(
            ReviewLog.objects.filter(card=active_card).count(),
            1,
        )

    def test_mobile_highlights_group_by_date_with_source_chips(self):
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            body="Une note personnelle.",
        )
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Passage retenu dans une réponse.",
            source_path=response_detail_url(self.first.response),
            source_key="response:culture:p1:back",
            start_offset=1,
            end_offset=33,
        )
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Passage retenu dans une expression.",
            source_path=reverse("study:review") + "?kind=phrase",
            source_key="phrase:expr-1:phrase_production:back",
            start_offset=1,
            end_offset=35,
        )

        notes_url = (
            self.live_server_url
            + reverse(
                "study:task_notes",
                args=[self.part.slug, self.task.slug],
            )
        )
        self.page.goto(notes_url)
        self.page.locator(
            ".annotation-card__body",
            has_text="Une note personnelle.",
        ).wait_for()
        tab_styles = self.page.locator(".notes-tabs").evaluate(
            """
            tabs => {
              const active = tabs.querySelector('.notes-tab.is-active');
              const inactive = tabs.querySelector(
                '.notes-tab:not(.is-active)'
              );
              const probe = document.createElement('span');
              probe.style.background = 'var(--primary-soft)';
              document.body.appendChild(probe);
              const primarySoft = getComputedStyle(probe).backgroundColor;
              probe.remove();
              return {
                shellBackground: getComputedStyle(tabs).backgroundColor,
                shellBorder: getComputedStyle(tabs).borderTopWidth,
                shellRadius: parseFloat(
                  getComputedStyle(tabs).borderRadius
                ),
                activeBackground: getComputedStyle(active).backgroundColor,
                activeRadius: parseFloat(
                  getComputedStyle(active).borderRadius
                ),
                segmentGap: inactive.getBoundingClientRect().left
                  - active.getBoundingClientRect().right,
                primarySoft,
              };
            }
            """
        )
        self.assertNotEqual(
            tab_styles["shellBackground"],
            "rgba(0, 0, 0, 0)",
        )
        self.assertEqual(tab_styles["shellBorder"], "1px")
        self.assertGreater(tab_styles["shellRadius"], 100)
        self.assertEqual(
            tab_styles["activeBackground"],
            tab_styles["primarySoft"],
        )
        self.assertGreater(tab_styles["activeRadius"], 100)
        self.assertLessEqual(tab_styles["segmentGap"], 4)
        self.assertFalse(
            self.page.locator(
                ".collection-table--annotations [data-collection-table-header]"
            ).first.is_visible()
        )
        # Card mode renders exactly one node for the note.
        self.assertEqual(self.page.locator("[data-annotation-item]").count(), 1)
        action_icons = self.page.locator(
            ".annotation-card",
            has_text="Une note personnelle.",
        ).locator(".annotation-action__icon")
        # No selected passage on this note, so no read control.
        self.assertEqual(action_icons.count(), 4)

        self.page.get_by_role("button", name="Tableau").click()
        notes_table = self.page.locator(".collection-table--annotations")
        notes_table.locator(
            ".annotation-card__body",
            has_text="Une note personnelle.",
        ).wait_for()
        # The very same node becomes the row: the toggle never duplicates it.
        self.assertEqual(self.page.locator("[data-annotation-item]").count(), 1)
        self.assertEqual(
            notes_table.evaluate("table => getComputedStyle(table).display"),
            "flex",
        )
        self.assertEqual(
            notes_table.locator(".annotation-card").evaluate(
                "row => getComputedStyle(row).display"
            ),
            "grid",
        )
        action_icons = self.page.locator(
            ".annotation-card",
            has_text="Une note personnelle.",
        ).locator(".annotation-action__icon")
        # No selected passage on this note, so no read control.
        self.assertEqual(action_icons.count(), 4)
        icon_styles = action_icons.evaluate_all(
            """
            icons => icons.map(icon => {
              const style = getComputedStyle(icon);
              return {
                color: style.color,
                background: style.backgroundColor,
              };
            })
            """
        )
        self.assertGreaterEqual(
            len({style["color"] for style in icon_styles}),
            4,
        )
        self.assertTrue(
            all(
                style["background"] != "rgba(0, 0, 0, 0)"
                for style in icon_styles
            )
        )
        self.assertEqual(
            self.page.locator("#notes-tab").get_attribute("aria-selected"),
            "true",
        )
        self.assertEqual(
            self.page.get_by_text("Passage retenu dans une réponse.").count(),
            0,
        )

        self.page.locator("#highlights-tab").click()
        self.page.wait_for_url("**tab=highlights")
        self.assertEqual(
            self.page.locator("#highlights-tab").get_attribute(
                "aria-selected"
            ),
            "true",
        )

        today_section = self.page.locator(
            '[aria-labelledby="highlights-today-heading"]'
        )
        today_section.get_by_text(
            "Passage retenu dans une réponse."
        ).wait_for()
        today_section.get_by_text(
            "Passage retenu dans une expression."
        ).wait_for()

        response_card = self.page.locator(
            ".annotation-card",
            has_text="Passage retenu dans une réponse.",
        )
        expression_card = self.page.locator(
            ".annotation-card",
            has_text="Passage retenu dans une expression.",
        )
        self.assertEqual(
            response_card.locator(".annotation-card__origin")
            .text_content()
            .strip(),
            "Réponse",
        )
        self.assertEqual(
            expression_card.locator(".annotation-card__origin")
            .text_content()
            .strip(),
            "Expression",
        )
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 1200, "height": 800})
        self.page.reload()
        highlights_table = self.page.locator(".collection-table--annotations")
        header = highlights_table.locator("[data-collection-table-header]")
        header.wait_for(state="visible")
        self.assertEqual(
            header.locator("span").nth(1).inner_text().strip(),
            "Passage",
        )
        rows = highlights_table.locator("[data-collection-item]")
        self.assertEqual(rows.count(), 2)
        header_tracks = header.evaluate(
            "element => getComputedStyle(element).gridTemplateColumns"
        )
        self.assertEqual(
            rows.evaluate_all(
                "elements => elements.map("
                "element => getComputedStyle(element).gridTemplateColumns)"
            ),
            [header_tracks, header_tracks],
        )
        self.assertEqual(
            rows.first.evaluate("row => getComputedStyle(row).display"),
            "grid",
        )
        row_edge_offsets = self.page.evaluate(
            """
            () => {
              const headerCells = [
                ...document.querySelectorAll(
                  '.collection-table--annotations '
                  + '[data-collection-table-header] > span'
                )
              ];
              return [
                ...document.querySelectorAll(
                  '.collection-table--annotations [data-collection-item]'
                )
              ].map(row => [...row.children].map((cell, index) => {
                return Math.abs(
                  cell.getBoundingClientRect().left
                  - headerCells[index].getBoundingClientRect().left
                );
              }));
            }
            """
        )
        self.assertTrue(
            all(
                offset <= 1
                for row_offsets in row_edge_offsets
                for offset in row_offsets
            )
        )
        self.assertEqual(
            highlights_table.locator(
                ".annotation-card__actions"
            ).first.evaluate(
                "actions => getComputedStyle(actions).justifyContent"
            ),
            "flex-start",
        )
        self.page.get_by_role("button", name="Cartes").click()
        self.page.locator(
            ".annotation-card",
            has_text="Passage retenu dans une réponse.",
        ).wait_for()
        self.assertFalse(header.is_visible())
        self.assertEqual(rows.count(), 2)
        self.assert_no_horizontal_overflow()

    def test_collection_view_choice_persists_across_catalogs(self):
        note = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            body="Préférence globale d’affichage.",
        )
        self.page.set_viewport_size({"width": 1200, "height": 800})
        task_url = self.live_server_url + reverse(
            "study:task_browse",
            args=[self.part.slug, self.task.slug],
        )
        self.page.goto(task_url)

        collection = self.page.locator(
            "[data-subject-collection]"
        )
        group = collection.locator("[data-t1-table-theme]").first
        group.wait_for()
        expect(group).to_have_css("border-radius", "8px")
        self.assertEqual(
            collection.evaluate(
                "element => getComputedStyle(element).display"
            ),
            "flex",
        )
        self.assertEqual(
            self.page.get_by_role("button", name="Cartes").get_attribute(
                "aria-pressed"
            ),
            "true",
        )

        self.page.get_by_role("button", name="Tableau").click()
        header = collection.locator("[data-collection-table-header]")
        self.assertTrue(header.is_visible())
        expect(collection.locator(".t1-table-groups")).to_have_css("border-radius", "8px")
        self.assertEqual(
            header.locator("span").all_text_contents(),
            ["Thème", "Sujets", "Progression"],
        )
        self.assertEqual(
            collection.evaluate(
                "element => getComputedStyle(element).display"
            ),
            "flex",
        )
        self.assertEqual(
            group.evaluate(
                "item => getComputedStyle(item).borderRadius"
            ),
            "0px",
        )
        for index, selector in (
            (1, ".t1-theme__count"),
            (2, ".progress-status"),
        ):
            self.assertAlmostEqual(
                header.locator("span").nth(index).evaluate(
                    "element => element.getBoundingClientRect().right"
                ),
                group.locator(f":scope > summary {selector}").evaluate(
                    "element => element.getBoundingClientRect().right"
                ),
                delta=1,
            )
        self.assertLess(
            group.bounding_box()["height"],
            80,
        )
        self.assertEqual(
            self.page.evaluate(
                "localStorage.getItem('collectionViewMode')"
            ),
            "table",
        )
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.assertFalse(header.is_visible())
        self.page.evaluate("document.documentElement.dataset.theme = 'dark'")
        expect(collection.locator(".t1-table-groups")).to_have_css("border-radius", "8px")
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 1200, "height": 800})
        self.page.goto(
            self.live_server_url
            + theme_detail_url(self.theme)
        )
        response_list = self.page.locator(
            f"#theme-{self.theme.slug}"
        )
        family = response_list.locator("[data-subject-family-group]").first
        row = family.locator("[data-subject-collection-row]").first
        row.wait_for()
        self.assertEqual(
            row.evaluate(
                "item => getComputedStyle(item).borderRadius"
            ),
            "0px",
        )
        self.assertEqual(
            row.evaluate("element => getComputedStyle(element).display"),
            "table-row",
        )

        self.page.goto(
            self.live_server_url
            + reverse(
                "study:task_notes",
                args=[self.part.slug, self.task.slug],
            )
        )
        note_table = self.page.locator(".collection-table--annotations")
        note_table.locator(
            ".annotation-card__body",
            has_text="Préférence globale d’affichage.",
        ).wait_for()
        note_header = note_table.locator("[data-collection-table-header]")
        self.assertTrue(note_header.is_visible())
        self.assertEqual(
            self.page.get_by_role("button", name="Tableau").get_attribute(
                "aria-pressed"
            ),
            "true",
        )

        self.page.get_by_role("button", name="Cartes").click()
        self.page.locator(
            ".annotation-card",
            has_text="Préférence globale d’affichage.",
        ).wait_for()
        self.assertFalse(note_header.is_visible())
        # The anchor resolves against the one node, in either view mode.
        self.page.goto(
            self.page.url.split("#", 1)[0] + f"#note-{note.id}"
        )
        note_card = self.page.locator(f"#note-{note.id}")
        self.assertEqual(
            self.page.locator(f'[data-annotation-item="{note.id}"]').count(),
            1,
        )
        self.assertTrue(
            note_card.evaluate(
                "card => card.classList.contains('is-annotation-anchor')"
            )
        )
        self.page.get_by_role("button", name="Tableau").click()
        self.assertTrue(
            note_card.evaluate(
                "row => row.classList.contains('is-annotation-anchor')"
            )
        )
        self.page.get_by_role("button", name="Cartes").click()
        self.page.goto(task_url)
        expect(self.page.get_by_role("button", name="Cartes", exact=True)).to_have_attribute(
            "aria-pressed", "true"
        )
        self.assertEqual(
            collection.locator("[data-subject-collection-row]").first.evaluate(
                "element => getComputedStyle(element).display"
            ),
            "grid",
        )
        self.assert_no_horizontal_overflow()

    def test_comprehension_table_uses_real_compact_columns(self):
        first = factories.make_comprehension_test(
            number=1,
            question_count=31,
            mode=ComprehensionMode.ORALE,
        )
        factories.make_comprehension_test(
            number=4,
            question_count=24,
            mode=ComprehensionMode.ORALE,
        )
        factories.make_comprehension_test(
            number=5,
            question_count=28,
            mode=ComprehensionMode.ORALE,
        )
        factories.make_comprehension_attempt(
            user=self.user,
            test=first,
            answered_questions=3,
        )

        self.page.set_viewport_size({"width": 1440, "height": 900})
        self.page.goto(
            self.live_server_url
            + reverse("study:comprehension_oral_group", args=[1])
        )
        self.page.get_by_role("button", name="Tableau").click()
        table = self.page.locator(".collection-table--tests")
        header = table.locator("[data-collection-table-header]")
        first_row = table.locator("[data-collection-item]").first

        self.assertEqual(
            header.locator("span").all_text_contents(),
            ["Test", "Mode", "Progression", "Actions", "État"],
        )
        expect(table.locator(".ce-group-test-row__number")).to_have_text(
            ["Test 01", "Test 02", "Test 03", "Test 04", "Test 05"]
        )
        progress = first_row.locator(".ce-group-test-row__progress-cell")
        actions = first_row.locator(".ce-group-test-row__actions")
        modes = first_row.locator(".ce-group-test-row__modes")
        for role, label, icon in (("button", "Pratique", "headphones"), ("link", "Simulation", "clock")):
            button = modes.get_by_role(role, name=label)
            expect(button).to_have_text("")
            expect(button).to_have_attribute("title", re.compile(f"^{label}"))
            expect(button.locator(f'[data-icon="{icon}"]')).to_be_visible()
        expect(modes.get_by_role("link", name="Quick review")).to_be_visible()
        expect(progress.get_by_role("link")).to_have_count(0)
        expect(actions.get_by_role("link")).to_have_count(0)
        expect(actions.get_by_role("checkbox")).to_be_visible()
        expect(first_row.locator(".ce-group-test-row__status-cell")).to_have_text("En cours")
        self.assertNotIn("31 questions", first_row.inner_text())
        for cell in (modes, actions):
            self.assertTrue(cell.evaluate("""cell => {
                const sizes = [...cell.querySelectorAll('button, a')].map(control => control.getBoundingClientRect());
                return sizes.length === 3 && sizes.every(rect =>
                    rect.width === sizes[0].width && rect.width === rect.height && rect.width < 32
                );
            }"""))
        self.assertEqual(
            header.evaluate(
                "element => getComputedStyle(element).gridTemplateColumns"
            ),
            first_row.evaluate(
                "element => getComputedStyle(element).gridTemplateColumns"
            ),
        )
        self.assertLessEqual(first_row.bounding_box()["height"], 64)
        self.assertEqual(
            first_row.locator(
                ".ce-group-test-row__progress-cell"
            ).evaluate("element => getComputedStyle(element).display"),
            "flex",
        )
        progress_copy = first_row.locator(".ce-group-test-row__progress-copy")
        progress_bar = first_row.locator(".ce-group-test-row__progress")
        expect(progress_copy).to_have_text("3/31")
        copy_box = progress_copy.bounding_box()
        bar_box = progress_bar.bounding_box()
        self.assertLess(progress.bounding_box()["width"], modes.bounding_box()["width"])
        self.assertLess(bar_box["width"], actions.bounding_box()["width"])
        self.assertGreaterEqual(bar_box["x"], copy_box["x"] + copy_box["width"])
        self.assertLessEqual(
            abs(
                (bar_box["y"] + (bar_box["height"] / 2))
                - (copy_box["y"] + (copy_box["height"] / 2))
            ),
            1,
        )
        self.assertNotIn("répondues", first_row.inner_text())
        aligned_edges = self.page.evaluate(
            """
            () => {
              const headerCells = [
                ...document.querySelectorAll(
                  '.collection-table--tests [data-collection-table-header] > span'
                )
              ];
              const rowCells = [
                ...document.querySelector(
                  '.collection-table--tests [data-collection-item]'
                ).children
              ];
              return headerCells.map((cell, index) => {
                const headerRect = cell.getBoundingClientRect();
                const rowRect = rowCells[index].getBoundingClientRect();
                return Math.abs(headerRect.left - rowRect.left);
              });
            }
            """
        )
        self.assertTrue(all(offset <= 1 for offset in aligned_edges))
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 390, "height": 844})
        self.assertFalse(header.is_visible())
        mobile_rows = table.locator("[data-collection-item]")
        mobile_heights = mobile_rows.evaluate_all(
            "rows => rows.map(row => row.getBoundingClientRect().height)"
        )
        self.assertLessEqual(max(mobile_heights), 112)
        self.assertLessEqual(mobile_heights[1], 80)
        self.assertNotEqual(
            mobile_rows.first.evaluate(
                "row => getComputedStyle(row).borderTopWidth"
            ),
            "0px",
        )
        self.assert_no_horizontal_overflow()

    def test_subject_search_context_does_not_overlap_and_equivalents_share_progress(self):
        tasks = self._import_ee_writing_content()
        task = tasks[1]
        canonical = task.writing_sujets.get(
            slug=content.ee_writing_sujet_slug(
                "ee-tache1:octobre:combinaison-4"
            )
        )
        PersonalWritingResponse.objects.create(
            user=self.user, sujet=canonical, body="Ma réponse à Thomas."
        )
        url = (
            self.live_server_url
            + reverse("study:task_search", args=["ee", "tache-1"])
            + "?q=pays&scope=subjects&deduplicate=0"
        )
        self.page.goto(url)
        equivalents = self.page.locator(
            f'[data-writing-sujet-progress-row="{canonical.pk}"]'
        )
        expect(equivalents).to_have_count(2)
        expect(equivalents.locator(".progress-status").first).to_have_text("En cours")
        expect(equivalents.locator(".progress-status").last).to_have_text("En cours")

        for width in (1280, 900, 620, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 900})
            self.assert_compact_collection_toolbar()
            for mode in ("Tableau", "Cartes"):
                self.page.get_by_role("button", name=mode, exact=True).click()
                issues = self.page.locator(
                    ".collection-table--search-results > .qrow"
                ).evaluate_all(
                    """
                    rows => {
                      const issues = [];
                      const overlaps = (a, b) => a.left < b.right - 1
                        && a.right > b.left + 1 && a.top < b.bottom - 1
                        && a.bottom > b.top + 1;
                      rows.forEach((row, index) => {
                        const header = row.parentElement.querySelector("[data-collection-table-header]");
                        if (header.getClientRects().length
                            && getComputedStyle(row).gridTemplateColumns
                              !== getComputedStyle(header).gridTemplateColumns) {
                          issues.push(`row ${index}: columns differ from header`);
                        }
                        const text = row.querySelector(".qrow__text").getBoundingClientRect();
                        const meta = row.querySelector(".qrow__meta");
                        const bounds = meta.getBoundingClientRect();
                        if (overlaps(text, bounds)) issues.push(`row ${index}: text/context overlap`);
                        const cells = [...meta.children].map(el => el.getBoundingClientRect());
                        cells.forEach((cell, i) => {
                          if (cell.left < bounds.left - 1 || cell.right > bounds.right + 1) {
                            issues.push(`row ${index}: context child ${i} escapes column`);
                          }
                          for (let j = i + 1; j < cells.length; j++) {
                            if (overlaps(cell, cells[j])) issues.push(`row ${index}: controls overlap`);
                          }
                        });
                      });
                      return issues;
                    }
                    """
                )
                self.assertEqual(issues, [], f"{width}px {mode}: {issues}")
                self.assert_no_horizontal_overflow()

        self.click_subject_marker(equivalents.locator("[data-writing-sujet-completion-form] button").last)
        expect(equivalents.locator(".progress-status").first).to_have_text("Terminé")
        expect(equivalents.locator(".progress-status").last).to_have_text("Terminé")
        expect(equivalents.locator("[aria-checked='true']")).to_have_count(2)
        self.click_subject_marker(equivalents.locator("[data-subject-retry-key] button").first)
        expect(equivalents.locator("[aria-pressed='true']")).to_have_count(2)
        self.page.reload()
        expect(equivalents.locator("[aria-pressed='true']")).to_have_count(2)

    def test_annotation_search_rows_keep_identical_columns(self):
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="Alignement principal",
            body="Contenu pour vérifier les colonnes.",
            source_path=response_detail_url(self.first.response),
        )
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="Alignement secondaire",
            body="Une ligne sans lien de source.",
        )
        self.page.set_viewport_size({"width": 1200, "height": 800})
        self.page.goto(
            self.live_server_url
            + reverse("study:annotation_search")
            + "?q=alignement"
        )
        self.page.get_by_role("button", name="Tableau").click()

        table = self.page.locator(".collection-table--annotation-search")
        header = table.locator("[data-collection-table-header]")
        rows = table.locator("[data-collection-item]")
        self.assertEqual(rows.count(), 2)
        header_tracks = header.evaluate(
            "element => getComputedStyle(element).gridTemplateColumns"
        )
        self.assertEqual(
            rows.evaluate_all(
                "elements => elements.map("
                "element => getComputedStyle(element).gridTemplateColumns)"
            ),
            [header_tracks, header_tracks],
        )
        row_edge_offsets = self.page.evaluate(
            """
            () => {
              const headerCells = [
                ...document.querySelectorAll(
                  '.collection-table--annotation-search '
                  + '[data-collection-table-header] > span'
                )
              ];
              return [
                ...document.querySelectorAll(
                  '.collection-table--annotation-search '
                  + '[data-collection-item]'
                )
              ].map(row => [...row.children].map((cell, index) => {
                return Math.abs(
                  cell.getBoundingClientRect().left
                  - headerCells[index].getBoundingClientRect().left
                );
              }));
            }
            """
        )
        self.assertTrue(
            all(
                offset <= 1
                for row_offsets in row_edge_offsets
                for offset in row_offsets
            )
        )
        self.assert_no_horizontal_overflow()

    def test_mobile_note_dialogs_create_and_edit_cleanly(self):
        self.disable_service_worker()
        notes_url = self.live_server_url + reverse("study:custom_notes")
        self.page.goto(notes_url)
        self.page.get_by_role("button", name="Nouvelle note").click()

        create_dialog = self.page.locator("#note-create-dialog")
        create_dialog.wait_for(state="visible")
        dialog_box = create_dialog.bounding_box()
        viewport = self.page.viewport_size
        self.assertIsNotNone(dialog_box)
        self.assertLess(
            abs(
                dialog_box["x"]
                + dialog_box["width"] / 2
                - viewport["width"] / 2
            ),
            4,
        )
        self.assertLess(
            abs(
                dialog_box["y"]
                + dialog_box["height"] / 2
                - viewport["height"] / 2
            ),
            24,
        )

        for width in (390, 1183):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                actions = create_dialog.locator(".form-dialog__actions")
                expect(actions.locator("button")).to_have_count(3)
                expect(actions.locator("span:not(.sr-only)")).to_have_count(0)
                expect(actions).not_to_contain_text("surligner")
                sizes = []
                for label in ("Annuler", "Enregistrer", "Coller et fermer"):
                    button = actions.get_by_role("button", name=label, exact=True)
                    expect(button).to_have_attribute("title", label)
                    expect(button.locator("svg")).to_have_count(1)
                    size = button.bounding_box()
                    self.assertIsNotNone(size)
                    self.assertAlmostEqual(size["width"], size["height"], delta=1)
                    sizes.append(size["width"])
                self.assertLessEqual(max(sizes) - min(sizes), 1)
                self.assert_no_horizontal_overflow()
        create_dialog.get_by_role("button", name="Annuler", exact=True).click()
        expect(create_dialog).to_be_hidden()
        self.assertFalse(Annotation.objects.filter(user=self.user).exists())
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.get_by_role("button", name="Nouvelle note", exact=True).click()

        create_dialog.get_by_label("Titre (facultatif)").fill(
            "Note créée dans la fenêtre"
        )
        create_dialog.get_by_label("Votre note").fill(
            "Première version avec **un point important**."
        )
        create_dialog.get_by_role(
            "button", name="Enregistrer", exact=True,
        ).click()
        self.assertFalse(Annotation.objects.filter(
            user=self.user, kind=AnnotationKind.HIGHLIGHT,
        ).exists())

        note_card = self.page.locator(
            ".annotation-card",
            has_text="Note créée dans la fenêtre",
        )
        note_card.wait_for()
        note_card.locator(
            "strong",
            has_text="un point important",
        ).wait_for()
        self.assertEqual(urlsplit(self.page.url).path, reverse("study:custom_notes"))

        note_card.get_by_role("button", name="Modifier la note").click()
        edit_dialog = self.page.locator("#note-edit-dialog")
        edit_dialog.wait_for(state="visible")
        self.assertEqual(
            edit_dialog.get_by_label("Titre (facultatif)").input_value(),
            "Note créée dans la fenêtre",
        )
        self.assertEqual(
            edit_dialog.get_by_label("Votre note").input_value(),
            "Première version avec **un point important**.",
        )
        edit_dialog.get_by_label("Votre note").fill("")
        edit_dialog.get_by_role("button", name="Enregistrer").click()
        edit_dialog.get_by_text(
            "Corrigez la note avant de l'enregistrer."
        ).wait_for()
        self.assertTrue(edit_dialog.is_visible())
        edit_dialog.get_by_label("Votre note").fill(
            "Version *corrigée* depuis la fenêtre."
        )
        edit_dialog.get_by_role("button", name="Enregistrer").click()
        self.page.locator(
            ".annotation-card__body",
            has_text="Version corrigée depuis la fenêtre.",
        ).wait_for()
        self.page.locator(
            ".annotation-card__body em",
            has_text="corrigée",
        ).wait_for()

        self.page.get_by_role("button", name="Tableau").click()
        note_row = self.page.locator(
            ".annotation-card",
            has_text="Version corrigée depuis la fenêtre.",
        )
        note_row.wait_for()
        # The edit updated the one node the table mode reuses.
        self.assertEqual(note_row.count(), 1)
        action_buttons = note_row.locator(".annotation-card__actions .annotation-action")
        # A free-standing note reads its optional French title.
        self.assertEqual(action_buttons.count(), 5)
        self.assertTrue(
            all(
                44 <= size["width"] <= 46 and 44 <= size["height"] <= 46
                for size in action_buttons.evaluate_all(
                    """
                    buttons => buttons.map(button => {
                      const rect = button.getBoundingClientRect();
                      return {width: rect.width, height: rect.height};
                    })
                    """
                )
            )
        )
        self.assert_no_horizontal_overflow()

    def test_new_note_defaults_to_personal_independently_of_the_selected_task_folder(self):
        ee = factories.make_task(factories.make_part("ee"), "tache-1")
        personal_url = reverse("study:custom_notes")
        for task in (ee, self.task):
            path = reverse("study:task_notes", args=[task.part.slug, task.slug])
            self.page.goto(self.live_server_url + path + "?q=absent&status=done")
            self.page.get_by_role("button", name="Nouvelle note", exact=True).click()
            dialog = self.page.locator("#note-create-dialog")
            expect(dialog.get_by_label("Groupe", exact=True)).to_have_value("")
            title = f"Impératif depuis {task.part.short_name}"
            dialog.get_by_label("Titre (facultatif)").fill(title)
            dialog.get_by_label("Votre note").fill("Prends ! Prenons ! Prenez !")
            self.assert_no_horizontal_overflow()
            dialog.get_by_role(
                "button", name="Enregistrer", exact=True,
            ).click()
            expect(dialog).to_be_hidden()
            self.assertEqual(urlsplit(self.page.url).path, path)
            self.assertEqual(parse_qs(urlsplit(self.page.url).query), {
                "q": ["absent"], "status": ["done"],
            })
            note = Annotation.objects.get(user=self.user, title=title)
            self.assertIsNone(note.task_id)
            self.assertEqual((note.source_path, note.source_key, note.quote), ("", "", ""))
            self.page.goto(self.live_server_url + personal_url)
            expect(self.page.locator(f"#note-{note.pk}")).to_be_visible()

    def test_new_note_can_explicitly_choose_a_different_task_group(self):
        ee = factories.make_task(factories.make_part("ee"), "tache-1")
        path = reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        self.page.goto(self.live_server_url + path)
        self.page.get_by_role("button", name="Nouvelle note", exact=True).click()
        dialog = self.page.locator("#note-create-dialog")
        dialog.get_by_label("Groupe", exact=True).select_option(str(ee.pk))
        dialog.get_by_label("Titre (facultatif)").fill("Mon carnet EE1")
        dialog.get_by_role(
            "button", name="Enregistrer", exact=True,
        ).click()
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label("Groupe", exact=True)).to_have_value(str(ee.pk))
        self.assertFalse(Annotation.objects.filter(user=self.user, title="Mon carnet EE1").exists())
        dialog.get_by_label("Votre note").fill("Note volontairement classée dans EE1.")
        dialog.get_by_role(
            "button", name="Enregistrer", exact=True,
        ).click()
        destination = reverse("study:task_notes", args=["ee", "tache-1"])
        expect(dialog).to_be_hidden()
        self.assertEqual(urlsplit(self.page.url).path, path)
        note = Annotation.objects.get(user=self.user, title="Mon carnet EE1")
        self.assertEqual(note.task_id, ee.pk)
        self.page.goto(self.live_server_url + destination)
        expect(self.page.locator(f"#note-{note.pk}")).to_be_visible()
        self.page.get_by_role("button", name="Nouvelle note", exact=True).click()
        expect(dialog.get_by_label("Groupe", exact=True)).to_have_value("")

    def test_contextual_ee_and_eo_notes_keep_the_task_of_the_selected_content(self):
        ee = factories.make_task(factories.make_part("ee"), "tache-1")
        sujet = factories.make_writing_sujet(
            ee, versions=("Un passage utile pour mon prochain message.",),
        )
        targets = (
            (
                ee, reverse("study:writing_sujet_detail", args=["ee", "tache-1", sujet.pk]),
                ".t1-response__body p",
            ),
            (
                self.task, response_detail_url(self.first.response),
                ".answer-columns[data-annotation-root] .arg__part p",
            ),
        )
        for task, path, selector in targets:
            self.page.goto(self.live_server_url + path)
            text = self.page.locator(selector).first
            self.select_prompt(target=text)
            self.page.locator("[data-note-selection]").click()
            panel = self.page.locator("[data-note-panel]")
            body = f"Note issue du contenu {task.part.short_name}."
            panel.locator("[data-note-body]").fill(body)
            panel.locator("[data-note-save-close]").click()
            expect(panel).to_be_hidden()
            note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE, body=body)
            self.assertEqual(note.task_id, task.pk)
            self.assertEqual(note.source_path, path)
            self.assertTrue(note.quote)
            self.page.goto(self.live_server_url + reverse("study:custom_notes"))
            expect(self.page.get_by_text(body, exact=True)).to_have_count(0)

    def test_mobile_annotation_search_study_and_weak_drill(self):
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="Nuance utile",
            body="Le mot toujours est trop fort.",
            study_later=True,
        )
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Cependant, il faut reconnaître cette limite.",
            source_path=response_detail_url(self.first.response),
            start_offset=0,
            end_offset=45,
            study_later=True,
        )
        self.first.state = CardState.REVIEW
        self.first.due = timezone.now() + timezone.timedelta(days=20)
        self.first.interval_days = 8
        self.first.reps = 3
        self.first.last_rating = Rating.AGAIN
        self.first.save(
            update_fields=[
                "state",
                "due",
                "interval_days",
                "reps",
                "last_rating",
            ]
        )
        self.page.set_viewport_size({"width": 320, "height": 568})

        self.page.goto(
            self.live_server_url + reverse("study:annotation_search")
        )
        self.assert_no_horizontal_overflow()
        self.page.locator('input[name="q"]').fill("toujours")
        self.page.get_by_role("button", name="Rechercher").click()
        self.page.wait_for_url("**?q=toujours**")
        self.page.get_by_text("Le mot toujours est trop fort.").wait_for()
        self.assert_no_horizontal_overflow()

        self.page.goto(
            self.live_server_url + reverse("study:annotation_study")
        )
        self.page.locator("[data-study-card]:not(.hidden)").wait_for()
        self.assert_no_horizontal_overflow()
        for _ in range(2):
            self.page.locator("[data-study-reveal]").click()
            self.page.locator(
                "[data-study-card]:not(.hidden) [data-study-back]:not(.hidden)"
            ).wait_for()
            self.page.locator("[data-study-next]").click()
        self.page.locator("[data-study-done]:not(.hidden)").wait_for()
        self.assert_no_horizontal_overflow()

        self.page.goto(
            self.live_server_url
            + reverse(
                "study:task_review",
                args=[self.part.slug, self.task.slug],
            )
            + "?kind=weak&content=spine"
        )
        self.page.locator("#card-front .prompt-text").wait_for()
        self.assert_no_horizontal_overflow()

    def test_query_flashcards_flip_and_can_start_with_the_note(self):
        note = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            quote="séance",
            body="showing",
        )
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            quote="autre passage",
            body="unrelated note",
        )
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.goto(
            self.live_server_url
            + reverse(
                "study:task_notes",
                args=[self.part.slug, self.task.slug],
            )
            + "?q=showing"
        )
        self.page.get_by_role("link", name="Flashcards").click()
        self.page.wait_for_url("**?mode=all&tab=notes&q=showing")

        card = self.page.locator("[data-study-card]")
        self.assertEqual(card.count(), 1)
        self.assertEqual(card.get_attribute("data-study-id"), str(note.pk))
        front = self.page.locator("[data-study-front]")
        back = self.page.locator("[data-study-back]")
        face_label = card.locator("[data-flashcard-face-label]")
        face_switch = self.page.locator("[data-flashcard-order]")
        self.assertEqual(face_switch.count(), 2)
        switch_boxes = face_switch.evaluate_all(
            """
            buttons => buttons.map(button => {
              const rect = button.getBoundingClientRect();
              return {width: rect.width, height: rect.height};
            })
            """
        )
        self.assertAlmostEqual(
            switch_boxes[0]["width"],
            switch_boxes[1]["width"],
            delta=1,
        )
        self.assertTrue(
            all(box["height"] >= 44 for box in switch_boxes)
        )
        previous_box = self.page.locator(
            "[data-study-previous]"
        ).bounding_box()
        reveal_box = self.page.locator("[data-study-reveal]").bounding_box()
        next_box = self.page.locator("[data-study-next]").bounding_box()
        self.assertAlmostEqual(previous_box["y"], reveal_box["y"], delta=1)
        self.assertAlmostEqual(next_box["y"], reveal_box["y"], delta=1)
        self.assertAlmostEqual(
            previous_box["height"], reveal_box["height"], delta=1
        )
        self.assertAlmostEqual(
            previous_box["width"], reveal_box["width"], delta=1
        )
        self.assertAlmostEqual(
            next_box["width"], reveal_box["width"], delta=1
        )
        self.assertGreater(next_box["x"], reveal_box["x"])
        front.get_by_text("séance", exact=True).wait_for()
        self.assertEqual(face_label.inner_text(), "Recto")
        self.assertFalse(back.get_by_text("showing", exact=True).is_visible())

        card.click()

        back.get_by_text("showing", exact=True).wait_for()
        self.assertEqual(face_label.inner_text(), "Verso")
        # Revealing the answer never changes the control row: the deck only
        # ever offers Précédente / Retourner / Suivante.
        control_boxes = self.page.locator(
            "[data-flashcard-controls] .btn:not(.hidden)"
        ).evaluate_all(
            """
            buttons => buttons.map(button => {
              const rect = button.getBoundingClientRect();
              return {x: rect.x, y: rect.y, width: rect.width, height: rect.height};
            })
            """
        )
        self.assertEqual(len(control_boxes), 3)
        self.assertTrue(
            all(
                abs(box["y"] - control_boxes[0]["y"]) <= 1
                and abs(box["width"] - control_boxes[0]["width"]) <= 1
                and abs(box["height"] - control_boxes[0]["height"]) <= 1
                for box in control_boxes
            )
        )
        self.assertEqual(self.page.locator("[data-study-keep]").count(), 0)
        self.assertEqual(
            self.page.locator("[data-study-learned]").count(), 0
        )
        self.assertFalse(front.is_visible())
        self.assertFalse(
            front.get_by_text("séance", exact=True).is_visible()
        )

        # Click the answer text itself: the middle of the card is occupied by
        # the card action buttons, which must never flip the card.
        back.get_by_text("showing", exact=True).click()
        front.get_by_text("séance", exact=True).wait_for()
        self.assertEqual(face_label.inner_text(), "Recto")
        self.assertFalse(back.is_visible())

        self.page.locator('[data-flashcard-order="back"]').click()
        self.assertEqual(
            self.page.locator(
                '[data-flashcard-order="back"]'
            ).get_attribute("aria-pressed"),
            "true",
        )
        back.get_by_text("showing", exact=True).wait_for()
        self.assertEqual(face_label.inner_text(), "Verso")
        self.assertFalse(front.is_visible())

        back.get_by_text("showing", exact=True).click()
        front.get_by_text("séance", exact=True).wait_for()
        self.assertEqual(face_label.inner_text(), "Recto")
        self.assertFalse(back.is_visible())
        self.assert_no_horizontal_overflow()

    def test_personal_notes_are_split_and_flashcards_use_arrow_keys(self):
        older = Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            title="Objectif ancien",
            body="Relire mes expressions.",
        )
        newer = Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            title="Objectif récent",
            body="Pratiquer dix minutes.",
        )
        general = Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            quote="Expression générale",
            body="Note rattachée à une source.",
            source_path="/vocabulaire/",
        )

        self.page.goto(self.live_server_url + reverse("study:general_notes"))
        self.page.get_by_text(general.body, exact=True).first.wait_for()
        self.assertEqual(
            self.page.get_by_text(newer.body, exact=True).count(),
            0,
        )
        self.page.locator(".notes-mobile-scope summary").click()
        self.page.get_by_role(
            "link",
            name="Personnelles 2",
            exact=True,
        ).click()
        self.page.wait_for_url(
            self.live_server_url + reverse("study:custom_notes")
        )
        self.page.get_by_text(newer.body, exact=True).first.wait_for()
        self.assertEqual(
            self.page.get_by_text(general.body, exact=True).count(),
            0,
        )
        self.assertEqual(self.page.locator("#highlights-tab").count(), 0)

        self.page.get_by_role("link", name="Flashcards", exact=True).click()
        visible_card = self.page.locator("[data-study-card]:not(.hidden)")
        face_label = visible_card.locator("[data-flashcard-face-label]")
        self.assertEqual(visible_card.get_attribute("data-study-id"), str(newer.pk))
        self.assertIn(
            "ArrowUp",
            visible_card.get_attribute("aria-keyshortcuts"),
        )

        self.page.keyboard.press("ArrowDown")
        self.assertEqual(face_label.inner_text(), "Verso")
        self.page.keyboard.press("ArrowUp")
        self.assertEqual(face_label.inner_text(), "Recto")
        self.page.keyboard.press("ArrowRight")
        self.assertEqual(
            visible_card.get_attribute("data-study-id"),
            str(older.pk),
        )
        self.page.keyboard.press("ArrowLeft")
        self.assertEqual(
            visible_card.get_attribute("data-study-id"),
            str(newer.pk),
        )
        self.page.locator('[data-flashcard-order="front"]').click()
        self.page.keyboard.press("ArrowRight")
        self.assertEqual(
            visible_card.get_attribute("data-study-id"),
            str(older.pk),
        )

        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        prompt = self.page.locator("#card-front .prompt-text")
        prompt.wait_for()
        first_prompt = prompt.text_content()
        shared_card = self.page.locator("[data-review-card]")
        shared_face = self.page.locator("[data-flashcard-face-label]")
        self.assertIn(
            "ArrowDown",
            shared_card.get_attribute("aria-keyshortcuts"),
        )

        self.page.locator('[data-flashcard-order="front"]').click()
        self.page.keyboard.press("ArrowDown")
        self.assertEqual(shared_face.inner_text(), "Verso")
        self.page.keyboard.press("ArrowUp")
        self.assertEqual(shared_face.inner_text(), "Recto")
        self.page.keyboard.press("ArrowDown")
        self.page.keyboard.press("ArrowRight")
        self.page.wait_for_function(
            """
            previous => {
              const prompt = document.querySelector("#card-front .prompt-text");
              return prompt && prompt.textContent !== previous;
            }
            """,
            arg=first_prompt,
        )
        current_prompt = prompt.text_content()

        self.page.keyboard.press("ArrowLeft")
        self.page.wait_for_function(
            """
            expected => {
              const prompt = document.querySelector("#card-front .prompt-text");
              return prompt && prompt.textContent === expected;
            }
            """,
            arg=first_prompt,
        )
        self.page.keyboard.press("ArrowRight")
        self.page.wait_for_function(
            """
            expected => {
              const prompt = document.querySelector("#card-front .prompt-text");
              return prompt && prompt.textContent === expected;
            }
            """,
            arg=current_prompt,
        )

    def test_note_and_highlight_actions_read_the_visible_item(self):
        self.context.add_init_script(
            """
            (() => {
              window.__annotationSpoken = "";
              const voices = [{
                name: "Audrey Premium",
                voiceURI: "fr-premium",
                lang: "fr-FR",
                localService: true,
                default: true,
              }];
              const synthesis = {
                getVoices: () => voices,
                addEventListener: () => {},
                cancel: () => {},
                resume: () => {},
                speak: utterance => {
                  window.__annotationSpoken = utterance.text;
                },
              };
              class FakeUtterance {
                constructor(text) {
                  this.text = text;
                  this.lang = "";
                  this.rate = 1;
                  this.pitch = 1;
                  this.voice = null;
                }
              }
              Object.defineProperty(window, "speechSynthesis", {
                configurable: true,
                value: synthesis,
              });
              Object.defineProperty(window, "SpeechSynthesisUtterance", {
                configurable: true,
                value: FakeUtterance,
              });
            })();
            """
        )
        selected_note = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="Rappel important",
            quote="Il faut nuancer cette affirmation.",
            body="Employer cependant pour nuancer.",
        )
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Cependant, il faut reconnaître cette limite.",
            source_path=response_detail_url(self.first.response),
            start_offset=0,
            end_offset=45,
        )
        notes_url = reverse(
            "study:task_notes",
            args=[self.part.slug, self.task.slug],
        )

        self.page.goto(self.live_server_url + notes_url)
        note_card = self.page.locator(
            ".annotation-card",
            has_text="Rappel important",
        )
        note_read = note_card.locator("[data-read-aloud]")
        self.assertEqual(
            note_read.get_attribute("aria-label"), "Lire le français"
        )
        self.assertGreaterEqual(note_read.bounding_box()["width"], 44)
        note_read.click()
        self.page.wait_for_function(
            "() => window.__annotationSpoken.includes('nuancer cette affirmation')"
        )
        spoken_note = self.page.evaluate("window.__annotationSpoken")
        self.assertEqual(
            spoken_note,
            f"{selected_note.quote} — {selected_note.title}",
        )
        self.assertIn("Rappel important", spoken_note)
        self.assertNotIn("cependant", spoken_note)
        self.assertEqual(note_read.get_attribute("aria-pressed"), "true")
        note_read.click()
        self.assertEqual(note_read.get_attribute("aria-pressed"), "false")

        self.page.goto(self.live_server_url + notes_url + "?tab=highlights")
        highlight_card = self.page.locator(
            ".annotation-card",
            has_text="Cependant, il faut reconnaître cette limite.",
        )
        highlight_read = highlight_card.locator(
            "[data-read-aloud]"
        )
        self.assertEqual(
            highlight_read.get_attribute("aria-label"),
            "Lire le français",
        )
        highlight_read.click()
        self.page.wait_for_function(
            "() => window.__annotationSpoken.includes('reconnaître cette limite')"
        )
        self.assertEqual(highlight_read.get_attribute("aria-pressed"), "true")

        # A free-standing note can read its optional French title.
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="Note libre",
            body="A reminder written in my own words.",
        )
        self.page.goto(self.live_server_url + notes_url)
        free_note = self.page.locator(
            ".annotation-card",
            has_text="Note libre",
        )
        self.assertEqual(
            free_note.locator("[data-read-aloud]").count(), 1
        )

    def test_study_deck_removes_only_known_cards_at_the_end(self):
        Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            title="Première",
            body="Contenu un",
            study_later=True,
        )
        Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            title="Deuxième",
            body="Contenu deux",
            study_later=True,
        )
        self.page.goto(
            self.live_server_url + reverse("study:annotation_study")
        )
        self.page.locator("[data-study-card]:not(.hidden)").wait_for()

        # Tick the first card off as « terminé », leave the second alone.
        with self.page.expect_response(
            lambda response: "/terminer/" in response.url
        ):
            self.page.locator(
                "[data-study-card]:not(.hidden) "
                '[data-study-flag="completed"]'
            ).click()
        self.page.locator("[data-study-next]").click()
        self.page.locator("[data-study-next]").click()

        self.page.locator("[data-study-done]:not(.hidden)").wait_for()
        clear = self.page.locator("[data-study-clear]")
        clear.wait_for(state="visible")
        self.assertIn("1", clear.inner_text())

        # Nothing leaves the pack before the learner confirms.
        self.assertEqual(
            Annotation.objects.filter(
                user=self.user, study_later=True
            ).count(),
            2,
        )

        clear.click()
        self.page.locator("[data-study-clear]").wait_for(state="hidden")

        # Only the « Je le connais » card is removed; the kept one stays.
        self.assertEqual(
            Annotation.objects.filter(
                user=self.user, study_later=True
            ).count(),
            1,
        )

    def test_notes_custom_select_filters_and_custom_confirm_deletes(self):
        note = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="À supprimer",
            body="Contenu supprimable",
        )
        notes_url = reverse(
            "study:task_notes", args=[self.part.slug, self.task.slug]
        )
        self.page.goto(self.live_server_url + notes_url)

        mobile_filters = self.page.locator(".notes-status-filter")
        self.assertEqual(mobile_filters.count(), 4)
        self.assertTrue(
            all(
                box["height"] >= 44
                for box in mobile_filters.evaluate_all(
                    """
                    filters => filters.map(filter => {
                      const rect = filter.getBoundingClientRect();
                      return {height: rect.height};
                    })
                    """
                )
            )
        )
        self.page.locator(
            '.notes-status-filter[data-status="done"]'
        ).click()
        self.page.wait_for_url("**status=done**")

        # Desktop retains the accessible custom listbox.
        self.page.set_viewport_size({"width": 900, "height": 720})
        self.page.goto(self.live_server_url + notes_url)
        self.assertEqual(
            self.page.locator("#notes-status").get_attribute("aria-hidden"),
            "true",
        )
        trigger = self.page.locator(".custom-select__button")
        trigger.wait_for(state="visible")
        expect(trigger).to_have_accessible_name(
            "Filtrer par statut Tous les statuts"
        )
        trigger.click()
        expect(self.page.get_by_role(
            "listbox", name="Filtrer par statut"
        )).to_be_visible()
        self.page.keyboard.press("Shift+Tab")
        expect(self.page.locator(
            ".notes-filter-form button[type='submit']"
        )).to_be_focused()
        expect(trigger).to_have_attribute("aria-expanded", "false")
        trigger.click()
        self.page.locator(
            '.custom-select__option[data-value="done"]'
        ).click()
        self.page.wait_for_url("**status=done**")

        # Deleting a note now happens in place — no full page reload.
        self.page.goto(self.live_server_url + notes_url)
        url_before = self.page.url
        self.page.locator(
            f'.annotation-card[data-annotation-item="{note.pk}"]'
        ).wait_for(state="visible")
        self.page.locator(
            'form[action$="/supprimer/"] button[type="submit"]'
        ).first.click()
        dialog = self.page.locator("[data-confirm-dialog]")
        dialog.wait_for(state="visible")
        self.page.get_by_text("Supprimer cette note ?").wait_for()
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        delete_button = self.page.locator(
            'form[action$="/supprimer/"] button[type="submit"]'
        ).first
        expect(delete_button).to_be_focused()
        expect(delete_button).to_be_enabled()
        delete_button.click()
        self.page.locator("[data-confirm-accept]").click()
        self.page.locator(
            f'[data-annotation-item="{note.pk}"]'
        ).first.wait_for(state="detached")
        self.assertEqual(self.page.url, url_before)
        self.assertFalse(
            Annotation.objects.filter(pk=note.pk).exists()
        )
        self.page.locator("[data-notes-recall]").wait_for(state="hidden")

    def test_notes_recall_matches_language_in_cards_and_table(self):
        note = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="Titre facultatif",
            quote="Passage capturé en français.",
            body="The written note is in English.",
        )
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Un surlignage français.",
        )
        notes_url = reverse(
            "study:task_notes", args=[self.part.slug, self.task.slug]
        )
        self.page.goto(self.live_server_url + notes_url)

        controls = self.page.locator("[data-notes-recall]")
        french_button = controls.locator('[data-recall-column="french"]')
        english_button = controls.locator('[data-recall-column="english"]')
        card = self.page.locator(f'[data-annotation-item="{note.pk}"]')
        french_cells = card.locator('[data-recall-cell="french"]')
        french_content = french_cells.locator("[data-recall-content]")
        english_cell = card.locator('[data-recall-cell="english"]')
        english_content = english_cell.locator("[data-recall-content]")

        self.assertTrue(controls.is_visible())
        self.assertTrue(french_button.is_visible())
        self.assertTrue(english_button.is_visible())
        self.assertEqual(
            card.locator("h3.annotation-card__title").inner_text(),
            "Passage capturé en français.",
        )
        self.assertEqual(
            card.locator(".annotation-card__subtitle").inner_text(),
            "Titre facultatif",
        )
        self.assertEqual(card.locator("blockquote").count(), 0)
        self.assertEqual(french_cells.count(), 2)

        french_button.click()
        self.assertTrue(
            all(
                value != "none"
                for value in french_content.evaluate_all(
                    "elements => elements.map(element => "
                    "getComputedStyle(element).filter)"
                )
            )
        )
        french_cells.first.click()
        self.assertTrue(
            all(
                value == "none"
                for value in french_content.evaluate_all(
                    "elements => elements.map(element => "
                    "getComputedStyle(element).filter)"
                )
            )
        )

        english_button.click()
        self.assertEqual(french_button.get_attribute("aria-pressed"), "false")
        self.assertNotEqual(
            english_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        english_cell.focus()
        self.page.keyboard.press("Space")
        self.assertEqual(
            english_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )

        self.page.get_by_role("button", name="Tableau").click()
        # One node per annotation, so table mode keeps the recall state the
        # card was left in.
        table_row = self.page.locator(f'[data-annotation-item="{note.pk}"]')
        self.assertEqual(table_row.count(), 1)
        table_english = table_row.locator('[data-recall-cell="english"]')
        table_english_content = table_english.locator("[data-recall-content]")
        table_row.wait_for(state="visible")
        self.assertEqual(
            table_english_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )

        english_button.click()
        english_button.click()
        self.assertNotEqual(
            table_english_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        table_english.click()
        self.assertEqual(
            english_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        self.page.get_by_role("button", name="Cartes").click()
        self.assert_no_horizontal_overflow()

        self.page.goto(self.live_server_url + notes_url + "?tab=highlights")
        controls = self.page.locator("[data-notes-recall]")
        self.assertTrue(
            controls.locator('[data-recall-column="french"]').is_visible()
        )
        self.assertFalse(
            controls.locator('[data-recall-column="english"]').is_visible()
        )

    def test_new_note_paste_and_close_saves_clipboard_in_body(self):
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {
                readText: () => Promise.resolve(
                  "Clipboard text for **Votre note**."
                ),
              },
            });
            """
        )
        notes_url = reverse("study:custom_notes")
        self.page.goto(self.live_server_url + notes_url)
        self.page.get_by_role("button", name="Nouvelle note").click()

        dialog = self.page.locator("#note-create-dialog")
        dialog.wait_for(state="visible")
        dialog.get_by_label("Titre (facultatif)").fill("Titre français")
        paste_close = dialog.get_by_role(
            "button",
            name="Coller et fermer",
            exact=True,
        )
        self.assertTrue(paste_close.locator("use").get_attribute("href").endswith(
            "#icon-clipboard-paste"
        ))
        paste_close.click()

        note_card = self.page.locator(
            ".annotation-card",
            has_text="Clipboard text for Votre note.",
        )
        note_card.wait_for(state="visible")
        self.assertEqual(
            Annotation.objects.get(
                user=self.user,
                title="Titre français",
            ).body,
            "Clipboard text for **Votre note**.",
        )
        self.assertFalse(dialog.is_visible())
        self.assert_no_horizontal_overflow()

    def test_new_note_ignores_clipboard_read_from_closed_dialog(self):
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {
                readText: () => new Promise(resolve => {
                  window.__clipboardResolvers =
                    window.__clipboardResolvers || [];
                  window.__clipboardResolvers.push(resolve);
                }),
              },
            });
            """
        )
        notes_url = reverse("study:custom_notes")
        self.page.goto(self.live_server_url + notes_url)
        self.page.get_by_role("button", name="Nouvelle note").click()

        dialog = self.page.locator("#note-create-dialog")
        dialog.wait_for(state="visible")
        dialog.get_by_label("Titre (facultatif)").fill("Ancienne session")
        dialog.get_by_role(
            "button",
            name="Coller et fermer",
            exact=True,
        ).click()
        self.page.wait_for_function(
            "() => (window.__clipboardResolvers || []).length === 1"
        )
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        dialog.wait_for(state="hidden")

        self.page.get_by_role("button", name="Nouvelle note").click()
        dialog.wait_for(state="visible")
        dialog.get_by_label("Titre (facultatif)").fill("Nouvelle session")
        note_body = dialog.get_by_label("Votre note")
        note_body.fill("")
        self.page.evaluate(
            "window.__clipboardResolvers[0]('Texte devenu obsolète.')"
        )
        self.page.wait_for_timeout(100)

        self.assertTrue(dialog.is_visible())
        self.assertEqual(note_body.input_value(), "")
        self.assertFalse(
            Annotation.objects.filter(user=self.user).exists()
        )

        dialog.get_by_role(
            "button",
            name="Coller et fermer",
            exact=True,
        ).click()
        self.page.wait_for_function(
            "() => window.__clipboardResolvers.length === 2"
        )
        self.page.evaluate(
            "window.__clipboardResolvers[1]('Texte de la nouvelle session.')"
        )
        self.page.locator(
            ".annotation-card",
            has_text="Texte de la nouvelle session.",
        ).wait_for()
        self.assertEqual(
            Annotation.objects.get(
                user=self.user,
                title="Nouvelle session",
            ).body,
            "Texte de la nouvelle session.",
        )

    def _pagination_annotations(self, count, **values):
        defaults = {
            "user": self.user,
            "task": self.task,
            "kind": AnnotationKind.NOTE,
            "body": "Matching note body",
            "created_at": timezone.now() - timezone.timedelta(days=30),
        }
        return Annotation.objects.bulk_create(
            Annotation(**{**defaults, "title": f"Matching entry {index}", **values})
            for index in range(count)
        )

    def test_notes_and_highlights_sort_independently_inside_each_period(self):
        midnight = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        expected = {}
        for tab, kind in (("notes", AnnotationKind.NOTE), ("highlights", AnnotationKind.HIGHLIGHT)):
            expected[tab] = {}
            for period, days in (("today", 0), ("week", 3)):
                newer = self._pagination_annotations(
                    1, kind=kind, body="Period matching body", quote="Period passage",
                    study_later=True, created_at=midnight - timezone.timedelta(days=days) + timezone.timedelta(hours=2),
                )[0]
                older = self._pagination_annotations(
                    1, kind=kind, body="Period matching body", quote="Period passage",
                    study_later=True, created_at=midnight - timezone.timedelta(days=days) + timezone.timedelta(hours=1),
                )[0]
                expected[tab][period] = [older.pk, newer.pk]
        url = reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        self.page.goto(self.live_server_url + url + "?q=Period&status=study&tab=notes")

        def identifiers(tab, period):
            return self.page.locator(
                f'[aria-labelledby="{tab}-{period}-heading"] [data-annotation-item]'
            ).evaluate_all("rows => rows.map(row => Number(row.dataset.annotationItem))")

        today = self.page.locator('[data-annotation-period-sort="today"]')
        week = self.page.locator('[data-annotation-period-sort="week"]')
        expect(today).to_have_attribute("data-sort-direction", "desc")
        self.assertEqual(identifiers("notes", "today"), expected["notes"]["today"][::-1])
        today.click()
        expect(today).to_have_attribute("data-sort-direction", "asc")
        self.assertEqual(identifiers("notes", "today"), expected["notes"]["today"])
        self.assertEqual(identifiers("notes", "week"), expected["notes"]["week"][::-1])
        week.click()
        expect(week).to_have_attribute("data-sort-direction", "asc")
        self.assertEqual(identifiers("notes", "week"), expected["notes"]["week"])
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.assert_no_horizontal_overflow()
        self.page.get_by_role("button", name="Tableau", exact=True).click()
        self.page.locator(".notes-filter-form button[type=submit]").click()
        expect(self.page.get_by_role("button", name="Tableau", exact=True)).to_have_attribute(
            "aria-pressed", "true",
        )
        params = parse_qs(urlsplit(self.page.url).query)
        self.assertEqual(params["sort_today"], ["asc"])
        self.assertEqual(params["sort_week"], ["asc"])
        self.assertEqual(params["q"], ["Period"])
        self.assertEqual(params["status"], ["study"])
        self.page.locator("#highlights-tab").click()
        self.assertEqual(identifiers("highlights", "today"), expected["highlights"]["today"])
        self.assertEqual(identifiers("highlights", "week"), expected["highlights"]["week"])
        week.click()
        expect(week).to_have_attribute("data-sort-direction", "desc")
        self.assertEqual(identifiers("highlights", "week"), expected["highlights"]["week"][::-1])
        self.assertEqual(identifiers("highlights", "today"), expected["highlights"]["today"])
        self.assert_no_horizontal_overflow()
        self.page.set_viewport_size({"width": 1183, "height": 844})
        self.assert_no_horizontal_overflow()

    def test_notes_later_page_navigation_edit_recall_and_filtered_actions(self):
        notes = self._pagination_annotations(102)
        self._pagination_annotations(
            61, kind=AnnotationKind.HIGHLIGHT, quote="Matching passage"
        )
        url = reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        self.page.goto(
            self.live_server_url + url + "?q=Matching&status=todo&tab=notes"
        )
        expect(self.page.locator("[data-annotation-item]")).to_have_count(50)
        expect(self.page.locator('[data-tab-count="notes"]')).to_have_text("102")
        expect(self.page.locator('[data-tab-count="highlights"]')).to_have_text("61")
        self.page.get_by_role("link", name="Suivant", exact=True).click()
        expect(self.page.locator(".collection-pagination__summary")).to_have_text(
            "Page 2 sur 3"
        )
        page_two = self.page.url
        expect(self.page.locator("[data-annotation-item]")).to_have_count(50)
        self.assertEqual(
            parse_qs(urlsplit(page_two).query),
            {
                "q": ["Matching"], "status": ["todo"],
                "tab": ["notes"], "page": ["2"],
            },
        )
        self.assert_no_horizontal_overflow()

        self.page.get_by_role("link", name="Flashcards", exact=True).click()
        expect(self.page.locator("[data-study-card]")).to_have_count(102)
        self.page.get_by_role(
            "link", name="Retour aux notes", exact=True
        ).first.click()
        self.page.wait_for_url(page_two)

        row = self.page.locator(f'[data-annotation-item="{notes[51].pk}"]')
        self.page.locator(
            '[data-notes-recall] [data-recall-column="english"]'
        ).click()
        content = row.locator('[data-recall-cell="english"] [data-recall-content]')
        self.assertNotEqual(
            content.evaluate("element => getComputedStyle(element).filter"), "none"
        )
        self.page.get_by_role("button", name="Tableau", exact=True).click()
        expect(row).to_have_count(1)
        self.assertNotEqual(
            content.evaluate("element => getComputedStyle(element).filter"), "none"
        )
        row.locator('[data-recall-cell="english"]').click()
        self.assertEqual(
            content.evaluate("element => getComputedStyle(element).filter"), "none"
        )

        row.get_by_role("button", name="Modifier la note").click()
        dialog = self.page.locator("#note-edit-dialog")
        dialog.get_by_label("Votre note").fill("Matching edited body")
        dialog.get_by_role("button", name="Enregistrer", exact=True).click()
        expect(row.locator(".annotation-card__body")).to_have_text(
            "Matching edited body"
        )
        self.assertEqual(urlsplit(self.page.url).query, urlsplit(page_two).query)
        self.assertEqual(urlsplit(self.page.url).fragment, urlsplit(page_two).fragment)
        expect(
            self.page.get_by_role("button", name="Tableau", exact=True)
        ).to_have_attribute("aria-pressed", "true")
        expect(self.page.locator('[data-hero-count="notes"]')).to_have_text("102")

        for action, note, expected_count in (
            ("study", notes[51], "101"),
            ("complete", notes[50], "100"),
            ("delete", notes[49], "99"),
        ):
            item = self.page.locator(f'[data-annotation-item="{note.pk}"]')
            item.locator(f'form[data-annotation-action="{action}"] button').click()
            if action == "delete":
                self.page.locator("[data-confirm-accept]").click()
            expect(self.page.locator('[data-tab-count="notes"]')).to_have_text(
                expected_count
            )
            expect(item).to_have_count(0)
            self.assertEqual(urlsplit(self.page.url).query, urlsplit(page_two).query)
        expect(self.page.locator("[data-annotation-item]")).to_have_count(49)
        expect(self.page.locator('[data-hero-count="study"]')).to_have_text("1")
        expect(self.page.locator("[data-study-queue-count]")).to_have_text("1")
        expect(self.page.locator('[data-hero-count="highlights"]')).to_have_text("61")
        for count in self.page.locator(
            f'[data-scope-count="task:{self.task.pk}"]'
        ).all():
            expect(count).to_have_text("162")
        self.assert_no_horizontal_overflow()

        self.page.get_by_role("tab", name="Surlignages").click()
        self.assertNotIn("page", parse_qs(urlsplit(self.page.url).query))
        expect(self.page.locator("[data-annotation-item]")).to_have_count(50)
        expect(self.page.locator('[data-annotation-kind="note"]')).to_have_count(0)
        self.page.get_by_role("link", name="Suivant", exact=True).click()
        expect(self.page.locator("[data-annotation-item]")).to_have_count(11)
        self.page.get_by_role("link", name="Précédent", exact=True).click()
        expect(self.page.locator("[data-annotation-item]")).to_have_count(50)
        self.page.get_by_role("link", name="Suivant", exact=True).click()
        self.page.locator("#notes-search").fill("Matching entry 60")
        self.page.get_by_role("button", name="Rechercher", exact=True).click()
        self.assertNotIn("page", parse_qs(urlsplit(self.page.url).query))
        expect(self.page.locator("[data-annotation-item]")).to_have_count(1)
        flashcards = self.page.get_by_role("link", name="Flashcards", exact=True)
        actions = self.page.locator(".notes-toolbar__actions")
        self.assertAlmostEqual(
            flashcards.bounding_box()["width"], actions.bounding_box()["width"],
            delta=1,
        )

    def test_notes_final_page_removals_refill_and_clamp(self):
        url = reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        for action, kind in (
            ("complete", AnnotationKind.NOTE),
            ("study", AnnotationKind.NOTE),
            ("delete", AnnotationKind.HIGHLIGHT),
        ):
            with self.subTest(action=action):
                Annotation.objects.filter(user=self.user).delete()
                self._pagination_annotations(
                    51, kind=kind, quote="Matching passage"
                )
                tab = "highlights" if kind == AnnotationKind.HIGHLIGHT else "notes"
                self.page.goto(
                    self.live_server_url + url
                    + f"?q=Matching&status=todo&tab={tab}&page=2"
                )
                expect(self.page.locator("[data-annotation-item]")).to_have_count(1)
                self.page.evaluate("window.__notesPageRetained = true")
                self.page.locator(
                    '[data-notes-recall] [data-recall-column="french"]'
                ).click()
                self.page.locator(
                    f'form[data-annotation-action="{action}"] button'
                ).click()
                if action == "delete":
                    self.page.locator("[data-confirm-accept]").click()
                self.page.wait_for_url(
                    self.live_server_url + url
                    + f"?q=Matching&status=todo&tab={tab}&page=1"
                )
                expect(self.page.locator("[data-annotation-item]")).to_have_count(50)
                expect(
                    self.page.locator(f'[data-tab-count="{tab}"]')
                ).to_have_text("50")
                expect(self.page.locator(".collection-pagination")).to_have_count(0)
                self.assertTrue(self.page.evaluate("window.__notesPageRetained === true"))
                expect(self.page.locator("[data-annotation-list]")).to_have_attribute(
                    "data-recall-column", "french"
                )
                expect(self.page.locator(
                    '[data-recall-cell="french"] [data-recall-content]'
                ).first).to_have_css("filter", "blur(5px)")

    def test_paginated_note_status_changes_keep_blur_reveals_and_view_without_navigation(self):
        url = reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        for kind, status, action in (
            (AnnotationKind.NOTE, "todo", "complete"),
            (AnnotationKind.NOTE, "todo", "study"),
            (AnnotationKind.NOTE, "done", "complete"),
            (AnnotationKind.NOTE, "study", "study"),
            (AnnotationKind.HIGHLIGHT, "todo", "complete"),
            (AnnotationKind.HIGHLIGHT, "study", "study"),
        ):
            with self.subTest(kind=kind, status=status, action=action):
                Annotation.objects.filter(user=self.user).delete()
                notes = self._pagination_annotations(
                    102, kind=kind, quote="Texte français",
                    completed_at=timezone.now() if status == "done" else None,
                    study_later=status == "study",
                )
                tab = "highlights" if kind == AnnotationKind.HIGHLIGHT else "notes"
                column = "english" if kind == AnnotationKind.NOTE and status == "done" else "french"
                content_selector = f'[data-recall-cell="{column}"] [data-recall-content]'
                self.page.goto(
                    self.live_server_url + url
                    + f"?q=Matching&status={status}&tab={tab}&page=2"
                )
                self.page.evaluate("window.__notesPageRetained = true")
                self.page.get_by_role("button", name="Tableau", exact=True).click()
                self.page.locator(
                    f'[data-notes-recall] [data-recall-column="{column}"]'
                ).click()
                revealed = self.page.locator(f'[data-annotation-item="{notes[50].pk}"]')
                revealed.locator(f'[data-recall-cell="{column}"]').first.click()
                hidden = self.page.locator(f'[data-annotation-item="{notes[49].pk}"]')
                changed = self.page.locator(f'[data-annotation-item="{notes[51].pk}"]')
                changed.locator(f'form[data-annotation-action="{action}"] button').click()
                expect(changed).to_have_count(0)
                expect(self.page.locator("[data-annotation-item]")).to_have_count(50)
                expect(self.page.locator(f'[data-tab-count="{tab}"]')).to_have_text("101")
                self.assertTrue(self.page.evaluate("window.__notesPageRetained === true"))
                expect(self.page.locator("[data-annotation-list]")).to_have_attribute(
                    "data-recall-column", column
                )
                expect(self.page.get_by_role("button", name="Tableau", exact=True)).to_have_attribute(
                    "aria-pressed", "true"
                )
                expect(revealed.locator(content_selector).first).to_have_css("filter", "none")
                expect(hidden.locator(content_selector).first).to_have_css("filter", "blur(5px)")
                added = self.page.locator(f'[data-annotation-item="{notes[1].pk}"]')
                expect(added).to_have_count(1)
                expect(added.locator(content_selector).first).to_have_css("filter", "blur(5px)")
                if kind == AnnotationKind.NOTE:
                    added.get_by_role("button", name="Modifier la note").click()
                    dialog = self.page.locator("#note-edit-dialog")
                    expect(dialog).to_be_visible()
                    expect(dialog.get_by_label("Titre (facultatif)")).to_have_value(notes[1].title)
                    dialog.get_by_role("button", name="Annuler", exact=True).click()
                self.assert_no_horizontal_overflow()

    def test_paginated_note_refill_failure_reports_saved_action_without_losing_blur(self):
        notes = self._pagination_annotations(51)
        url = reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        full_url = self.live_server_url + url + "?status=todo&page=2"
        self.page.goto(full_url)
        self.page.evaluate("window.__notesPageRetained = true")
        self.page.locator('[data-notes-recall] [data-recall-column="french"]').click()
        self.page.route(full_url, lambda route: route.fulfill(status=503, body="Unavailable"))
        row = self.page.locator(f'[data-annotation-item="{notes[0].pk}"]')
        row.locator('form[data-annotation-action="complete"] button').click()
        expect(self.page.locator("[data-annotation-toast]")).to_contain_text(
            "Action enregistrée, mais la liste n’a pas pu être actualisée."
        )
        expect(row.locator('form[data-annotation-action="complete"] button')).to_be_enabled()
        expect(row.locator(".annotation-card__done")).to_be_visible()
        self.assertTrue(self.page.evaluate("window.__notesPageRetained === true"))
        expect(self.page.locator("[data-annotation-list]")).to_have_attribute(
            "data-recall-column", "french"
        )
        notes[0].refresh_from_db()
        self.assertTrue(notes[0].completed)

    def test_notes_distinguish_rounded_fields_and_dialogs_from_action_buttons(self):
        Annotation.objects.create(
            user=self.user, task=self.task, kind=AnnotationKind.NOTE,
            title="Une note française", body="An English note",
        )
        url = reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        self.page.goto(self.live_server_url + url)
        for width in (390, 1183):
            self.page.set_viewport_size({"width": width, "height": 844})
            for selector in (
                ".notes-toolbar button:not(.custom-select__button)",
                ".notes-toolbar__actions .btn",
                ".annotation-card__actions button",
                "#note-create-dialog button",
                "#note-edit-dialog button",
                ".selection-note-panel button",
                ".translation-panel .panel-action",
            ):
                with self.subTest(width=width, selector=selector):
                    radii = self.page.locator(selector).evaluate_all(
                        "buttons => buttons.map(button => parseFloat("
                        "getComputedStyle(button).borderTopLeftRadius))"
                    )
                    self.assertTrue(radii)
                    self.assertTrue(all(radius >= 50 for radius in radii), radii)
            for selector in (
                "#notes-search", ".notes-toolbar .custom-select__button",
                "#note-edit-title-input", "#note-edit-body", "#note-create-dialog select",
            ):
                with self.subTest(width=width, field=selector):
                    radius = self.page.locator(selector).evaluate(
                        "el => parseFloat(getComputedStyle(el).borderTopLeftRadius)"
                    )
                    self.assertGreater(radius, 0)
                    self.assertLess(radius, 16)  # Less than half a compact field's height.
            for selector in (
                "#note-create-dialog", "#note-edit-dialog",
                ".selection-note-panel", ".translation-panel",
            ):
                self.assertGreater(
                    self.page.locator(selector).evaluate(
                        "element => parseFloat(getComputedStyle(element).borderTopLeftRadius)"
                    ), 0,
                )
            self.page.locator('[data-dialog-open="note-create-dialog"]').click()
            dialog = self.page.locator("#note-create-dialog")
            icon = dialog.locator(".form-dialog__icon")
            expect(icon).to_have_css("border-radius", "50%")
            box = icon.bounding_box()
            self.assertAlmostEqual(box["width"], box["height"], delta=0.5)
            dialog.locator(".form-dialog__close").click()
            self.assert_no_horizontal_overflow()

    def test_translation_google_link_is_round_and_neutral_in_both_themes(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        )
        external = self.page.locator("[data-translation-fallback]")
        logo = external.locator('[data-icon="google"]')
        expect(logo).to_have_count(1)
        fills = logo.locator("path").evaluate_all(
            "paths => paths.map(path => path.getAttribute('fill').toUpperCase())"
        )
        self.assertEqual(sorted(fills), ["#34A853", "#4285F4", "#EA4335", "#FBBC05"])
        for width in (390, 1183):
            self.page.set_viewport_size({"width": width, "height": 844})
            for theme in ("light", "dark"):
                self.page.evaluate(
                    "theme => { document.documentElement.dataset.theme = theme; }", theme,
                )
                for suggested in (False, True):
                    with self.subTest(width=width, theme=theme, suggested=suggested):
                        styles = external.evaluate(
                            """(element, suggested) => {
                              element.closest("[data-translation-panel]").classList.remove("hidden");
                              element.style.transition = "none";
                              const label = element.querySelector("[data-translation-fallback-label]");
                              element.classList.toggle("is-suggested", suggested);
                              label.classList.toggle("sr-only", !suggested);
                              label.textContent = suggested ? "Open Google Translate" : "Google Translate";
                              const probe = document.createElement("span");
                              probe.style.backgroundColor = "var(--surface)";
                              element.parentElement.append(probe);
                              const expected = getComputedStyle(probe);
                              const style = getComputedStyle(element);
                              const box = element.getBoundingClientRect();
                              const logo = getComputedStyle(element.querySelector('[data-icon="google"]'));
                              const values = {
                                radius: parseFloat(style.borderTopLeftRadius),
                                width: box.width,
                                height: box.height,
                                background: style.backgroundColor,
                                expectedBackground: expected.backgroundColor,
                                logoStroke: logo.stroke,
                                overflows: element.scrollWidth > element.clientWidth + 1,
                              };
                              probe.remove();
                              return values;
                            }""",
                            suggested,
                        )
                        self.assertGreater(styles["height"], 0)
                        self.assertGreaterEqual(
                            styles["radius"], min(styles["width"], styles["height"]) / 2,
                        )
                        if suggested:
                            self.assertGreater(styles["width"], styles["height"] * 3)
                        else:
                            self.assertAlmostEqual(styles["width"], styles["height"], delta=1)
                        self.assertEqual(styles["background"], styles["expectedBackground"])
                        self.assertEqual(styles["logoStroke"], "none")
                        self.assertFalse(styles["overflows"])

    def test_translation_deepl_link_is_round_and_neutral_in_both_themes(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        )
        external = self.page.locator("[data-translation-deepl]")
        expect(external.locator('[data-icon="deepl"]')).to_have_count(1)
        for width in (320, 390, 1183):
            self.page.set_viewport_size({"width": width, "height": 844})
            for theme in ("light", "dark"):
                self.page.evaluate(
                    "theme => { document.documentElement.dataset.theme = theme; }", theme,
                )
                for suggested in (False, True):
                    with self.subTest(width=width, theme=theme, suggested=suggested):
                        styles = external.evaluate(
                            """(element, suggested) => {
                              const panel = element.closest("[data-translation-panel]");
                              panel.classList.remove("hidden");
                              element.style.transition = "none";
                              const label = element.querySelector("[data-translation-deepl-label]");
                              element.classList.toggle("is-suggested", suggested);
                              label.classList.toggle("sr-only", !suggested);
                              label.textContent = suggested ? "Open DeepL" : "DeepL";
                              const probe = document.createElement("span");
                              probe.style.backgroundColor = "var(--surface)";
                              element.parentElement.append(probe);
                              const expected = getComputedStyle(probe).backgroundColor;
                              probe.remove();
                              const style = getComputedStyle(element);
                              const box = element.getBoundingClientRect();
                              const footer = element.parentElement.getBoundingClientRect();
                              return {
                                radius: parseFloat(style.borderTopLeftRadius),
                                width: box.width, height: box.height,
                                background: style.backgroundColor, expected,
                                logoStroke: getComputedStyle(element.querySelector('[data-icon="deepl"]')).stroke,
                                overflows: element.scrollWidth > element.clientWidth + 1,
                                inside: box.left >= footer.left - 1 && box.right <= footer.right + 1,
                              };
                            }""",
                            suggested,
                        )
                        self.assertGreaterEqual(
                            styles["radius"], min(styles["width"], styles["height"]) / 2,
                        )
                        if suggested:
                            self.assertGreater(styles["width"], styles["height"] * 2.5)
                        else:
                            self.assertAlmostEqual(styles["width"], styles["height"], delta=1)
                        self.assertEqual(styles["background"], styles["expected"])
                        self.assertEqual(styles["logoStroke"], "none")
                        self.assertFalse(styles["overflows"])
                        self.assertTrue(styles["inside"])
        self.assertEqual(external.get_attribute("target"), "_blank")
        self.assertIn("noopener", external.get_attribute("rel").split())

    def test_new_note_from_later_page_preserves_its_filters_and_page(self):
        self._pagination_annotations(51)
        url = reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        self.page.goto(
            self.live_server_url + url
            + "?q=Matching&status=todo&tab=notes&page=2"
        )
        self.page.get_by_role("button", name="Nouvelle note").click()
        dialog = self.page.locator("#note-create-dialog")
        dialog.get_by_label("Groupe", exact=True).select_option(str(self.task.pk))
        dialog.get_by_label("Titre (facultatif)").fill("Matching new note")
        dialog.get_by_label("Votre note").fill("Matching freshly written body")
        dialog.get_by_role(
            "button", name="Enregistrer", exact=True,
        ).click()
        expect(dialog).to_be_hidden()
        expect(self.page.locator("[data-hero-count='notes']")).to_have_text("52")
        expect(self.page.locator("[data-annotation-item]")).to_have_count(2)
        self.assertEqual(parse_qs(urlsplit(self.page.url).query).get("page"), ["2"])
        self.assertEqual(urlsplit(self.page.url).fragment, "")
        expect(self.page.locator(".collection-pagination__summary")).to_have_text(
            "Page 2 sur 2"
        )

    def test_annotation_search_opens_an_older_note_on_its_actual_page(self):
        old = self._pagination_annotations(1, title="Unique search target")[0]
        self._pagination_annotations(101)
        self.page.goto(
            self.live_server_url + reverse("study:annotation_search")
            + "?q=Unique+search+target"
        )
        expect(self.page.locator("[data-annotation-item]")).to_have_count(1)
        self.page.get_by_role("link", name="Ouvrir dans mes notes").click()
        expect(self.page.locator(".collection-pagination__summary")).to_have_text(
            "Page 3 sur 3"
        )
        item = self.page.locator(f"#note-{old.pk}")
        expect(item).to_be_visible()
        self.assertEqual(urlsplit(self.page.url).fragment, f"note-{old.pk}")
        expect(self.page.locator("[data-annotation-item]")).to_have_count(2)

    def test_notes_pagination_links_work_without_javascript(self):
        notes = self._pagination_annotations(
            51, created_at=timezone.now() - timezone.timedelta(days=90),
        )
        url = reverse("study:task_notes", args=[self.part.slug, self.task.slug])
        context = self.browser.new_context(
            java_script_enabled=False, service_workers="block",
            storage_state=self.context.storage_state(),
        )
        try:
            page = context.new_page()
            page.goto(self.live_server_url + url)
            expect(page.locator("[data-annotation-item]")).to_have_count(50)
            page.get_by_role("link", name="Suivant", exact=True).click()
            expect(page.locator("[data-annotation-item]")).to_have_count(1)
            expect(
                page.locator('[aria-current="page"][aria-label="Page 2"]')
            ).to_be_visible()
            page.get_by_role("link", name="Précédent", exact=True).click()
            expect(page.locator("[data-annotation-item]")).to_have_count(50)
            page.locator('[data-annotation-period-sort="earlier"]').click()
            expect(page.locator('[data-annotation-period-sort="earlier"]')).to_have_attribute(
                "data-sort-direction", "asc",
            )
            expect(page.locator("[data-annotation-item]").first).to_have_attribute(
                "data-annotation-item", str(notes[0].pk),
            )
            page.get_by_role("link", name="Suivant", exact=True).click()
            expect(page.locator("[data-annotation-item]")).to_have_count(1)
            expect(page.locator("[data-annotation-item]")).to_have_attribute(
                "data-annotation-item", str(notes[-1].pk),
            )
        finally:
            context.close()

    def test_note_edit_keeps_its_dialog_and_draft_until_save_settles(self):
        note = Annotation.objects.create(
            user=self.user, task=self.task, kind=AnnotationKind.NOTE,
            title="Note à modifier", body="Ancien contenu.",
        )
        self.page.goto(self.live_server_url + reverse(
            "study:task_notes", args=[self.part.slug, self.task.slug]
        ))
        self.page.locator(f'[data-annotation-edit="{note.pk}"]').click()
        dialog = self.page.locator("#note-edit-dialog")
        body = dialog.get_by_label("Votre note")
        body.fill("Brouillon à conserver.")
        form = dialog.locator("form")
        form.locator("input[name='csrfmiddlewaretoken']").evaluate(
            "input => { input.value = 'outdated-token'; }"
        )
        endpoint = self.live_server_url + form.get_attribute("action")
        pending = []
        self.page.route(endpoint, lambda route: pending.append(route))
        dialog.get_by_role("button", name="Enregistrer").click()
        expect(dialog.get_by_role("button", name="Enregistrer")).to_be_disabled()
        self.page.keyboard.press("Escape")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role("button", name="Annuler")).to_be_disabled()
        expect(body).to_have_attribute("readonly", "")
        form.evaluate("form => form.requestSubmit()")
        self.assertEqual(len(pending), 1)
        self.assertNotIn(
            "csrfmiddlewaretoken=outdated-token",
            pending[0].request.post_data or "",
        )
        pending[0].fulfill(
            status=503, content_type="application/json",
            body=json.dumps({"error": "Enregistrement indisponible."}),
        )
        expect(dialog.locator("[data-annotation-edit-error]")).to_have_text(
            "Enregistrement indisponible."
        )
        expect(body).to_have_value("Brouillon à conserver.")
        expect(body).to_be_editable()
        expect(dialog.get_by_role("button", name="Annuler")).to_be_enabled()
        self.page.unroute(endpoint)
        dialog.get_by_role("button", name="Enregistrer").click()
        expect(dialog).to_be_hidden()
        expect(self.page.locator(f"#note-{note.pk}")).to_contain_text(
            "Brouillon à conserver."
        )
        note.refresh_from_db()
        self.assertEqual(note.body, "Brouillon à conserver.")

    def test_notes_action_failures_stay_in_place_and_allow_explicit_retry(self):
        note = Annotation.objects.create(
            user=self.user, task=self.task, kind=AnnotationKind.NOTE,
            title="Note conservée", body="Ne pas perdre cette note.",
        )
        notes_url = self.live_server_url + reverse(
            "study:task_notes", args=[self.part.slug, self.task.slug]
        )
        for action in ("study", "complete", "pin", "delete"):
            with self.subTest(action=action):
                self.page.goto(notes_url)
                form = self.page.locator(
                    f'[data-annotation-item="{note.pk}"] '
                    f'form[data-annotation-action="{action}"]'
                )
                endpoint = self.live_server_url + form.get_attribute("action")
                requests = []

                def unavailable(route):
                    requests.append(route.request)
                    route.fulfill(
                        status=503, content_type="application/json",
                        body=json.dumps({"error": "Service indisponible."}),
                    )

                self.page.route(endpoint, unavailable)
                form.locator("button").click()
                if action == "delete":
                    self.page.locator("[data-confirm-accept]").click()
                expect(self.page.locator("[data-annotation-toast]")).to_have_text(
                    "Service indisponible."
                )
                expect(form.locator("button")).to_be_enabled()
                self.assertEqual(self.page.url, notes_url)
                self.assertEqual(len(requests), 1)
                self.assertTrue(Annotation.objects.filter(pk=note.pk).exists())
                self.page.unroute(endpoint, unavailable)

                self.page.route(endpoint, lambda route: route.fulfill(
                    status=200, json={"id": note.pk}
                ))
                form.locator("button").click()
                if action == "delete":
                    self.page.locator("[data-confirm-accept]").click()
                expect(self.page.locator("[data-annotation-toast]")).to_have_text(
                    "La réponse du serveur est incomplète."
                )
                expect(form.locator("button")).to_be_enabled()
                if action != "delete":
                    expect(form.locator("button")).to_have_attribute(
                        "aria-pressed", "false"
                    )
                self.assertTrue(Annotation.objects.filter(pk=note.pk).exists())
                self.page.unroute(endpoint)

                form.locator("button").click()
                if action == "delete":
                    self.page.locator("[data-confirm-accept]").click()
                    expect(form).to_have_count(0)
                else:
                    expect(form.locator("button")).to_have_attribute(
                        "aria-pressed", "true"
                    )
                self.assertEqual(self.page.url, notes_url)

    def test_notes_actions_apply_in_place(self):
        note = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="Note vivante",
            body="corps",
        )
        notes_url = reverse(
            "study:task_notes", args=[self.part.slug, self.task.slug]
        )
        self.page.goto(self.live_server_url + notes_url)
        url_before = self.page.url
        self.page.evaluate("window.__notesPageRetained = true")
        self.page.locator('[data-notes-recall] [data-recall-column="french"]').click()

        card = self.page.locator(
            f'.annotation-card[data-annotation-item="{note.pk}"]'
        )
        card.wait_for(state="visible")
        study_hero = self.page.locator('[data-hero-count="study"]')
        self.assertEqual(study_hero.inner_text().strip(), "0")

        # "À étudier" toggles in place: badge appears, hero count grows,
        # and the page never navigates.
        study_button = card.locator(
            'form[data-annotation-action="study"] button'
        )
        study_button.click()
        card.locator(".annotation-card__study").wait_for(state="visible")
        self.assertEqual(self.page.url, url_before)
        self.assertEqual(study_hero.inner_text().strip(), "1")
        note.refresh_from_db()
        self.assertTrue(note.study_later)

        # Toggling back removes the badge and decrements the count.
        study_button.click()
        card.locator(".annotation-card__study").wait_for(state="detached")
        self.assertEqual(study_hero.inner_text().strip(), "0")
        note.refresh_from_db()
        self.assertFalse(note.study_later)

        # "Terminé" adds the done badge in place as well.
        done_button = card.locator(
            'form[data-annotation-action="complete"] button'
        )
        done_button.click()
        card.locator(".annotation-card__done").wait_for(state="visible")
        self.assertEqual(self.page.url, url_before)
        note.refresh_from_db()
        self.assertTrue(note.completed)
        done_button.click()
        expect(card.locator(".annotation-card__done")).to_have_count(0)
        self.assertTrue(self.page.evaluate("window.__notesPageRetained === true"))
        expect(card.locator('[data-recall-cell="french"] [data-recall-content]')).to_have_css(
            "filter", "blur(5px)"
        )

    def test_note_pin_and_edit_reconcile_groups_and_search_without_navigation(self):
        note = Annotation.objects.create(
            user=self.user, kind=AnnotationKind.NOTE,
            title="Matching ancien", body="Texte original.",
            created_at=timezone.now() - timezone.timedelta(days=40),
        )
        url = self.live_server_url + reverse("study:custom_notes") + "?q=Matching&sort_earlier=asc"
        self.page.goto(url)
        self.page.evaluate("window.__notesRetained = true")
        self.page.get_by_role("button", name="Tableau", exact=True).click()
        self.page.locator('[data-notes-recall] [data-recall-column="english"]').click()
        card = self.page.locator(f"#note-{note.pk}")
        card.locator('[data-recall-cell="english"]').click()
        card.get_by_role("button", name="Épingler la note", exact=True).click()
        expect(self.page.locator("#notes-pinned-heading")).to_have_count(1)
        expect(card.locator('[data-recall-cell="english"] [data-recall-content]')).to_have_css(
            "filter", "none"
        )
        card.get_by_role("button", name="Désépingler la note", exact=True).click()
        expect(self.page.locator("#notes-earlier-heading")).to_have_count(1)
        expect(self.page.locator("#notes-pinned-heading")).to_have_count(0)
        card.get_by_role("button", name="Modifier la note", exact=True).click()
        dialog = self.page.locator("#note-edit-dialog")
        dialog.get_by_label("Titre (facultatif)").fill("Autre titre")
        dialog.get_by_role("button", name="Enregistrer", exact=True).click()
        expect(dialog).to_be_hidden()
        expect(card).to_have_count(0)
        expect(self.page.locator('[data-hero-count="notes"]')).to_have_text("0")
        expect(self.page.locator('[data-scope-count="custom"]').first).to_have_text("1")
        self.assertEqual(self.page.url, url)
        self.assertTrue(self.page.evaluate("window.__notesRetained"))
        note.refresh_from_db()
        self.assertEqual(note.title, "Autre titre")
        self.assertFalse(note.is_pinned)

    def test_concurrent_note_actions_discard_stale_refresh_and_keep_drafts(self):
        notes = self._pagination_annotations(52)
        url = self.live_server_url + reverse(
            "study:task_notes", args=[self.part.slug, self.task.slug]
        ) + "?q=Matching&status=todo&page=2"
        self.page.goto(url)
        self.page.evaluate("""() => {
            window.__notesRetained = true;
            const originalFetch = window.fetch;
            let held = false;
            window.fetch = (url, options) => originalFetch(url, options).then(response => {
                if (!held && url === location.href && (!options.method || options.method === "GET")) {
                    held = true;
                    return new Promise(resolve => {
                        window.__releaseNoteSnapshot = () => resolve(response);
                    });
                }
                return response;
            });
        }""")
        self.page.locator(f"#note-{notes[0].pk}").get_by_role(
            "button", name="Ajouter à étudier", exact=True
        ).click()
        self.page.wait_for_function("() => typeof window.__releaseNoteSnapshot === 'function'")
        self.page.locator(f"#note-{notes[1].pk}").get_by_role(
            "button", name="Marquer comme terminé", exact=True
        ).click()
        expect(self.page.locator(f"#note-{notes[1].pk} .annotation-card__done")).to_be_visible()
        self.page.locator("#notes-search").fill("Recherche non envoyée")
        self.page.get_by_role("button", name="Nouvelle note", exact=True).click()
        dialog = self.page.locator("#note-create-dialog")
        dialog.get_by_label("Votre note").fill("Un brouillon indépendant.")
        self.page.evaluate("window.__releaseNoteSnapshot()")
        expect(self.page.locator("[data-annotation-item]")).to_have_count(50)
        expect(self.page.locator('[data-tab-count="notes"]')).to_have_text("50")
        expect(self.page.locator(".collection-pagination")).to_have_count(0)
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label("Votre note")).to_have_value("Un brouillon indépendant.")
        expect(self.page.locator("#notes-search")).to_have_value("Recherche non envoyée")
        self.assertEqual(parse_qs(urlsplit(self.page.url).query), {
            "q": ["Matching"], "status": ["todo"], "tab": ["notes"], "page": ["1"],
        })
        self.assertTrue(self.page.evaluate("window.__notesRetained"))
        notes[0].refresh_from_db()
        notes[1].refresh_from_db()
        self.assertTrue(notes[0].study_later)
        self.assertTrue(notes[1].completed)

    def test_pinning_on_later_notes_page_refills_without_following_the_pin(self):
        notes = self._pagination_annotations(51)
        url = self.live_server_url + reverse(
            "study:task_notes", args=[self.part.slug, self.task.slug]
        ) + "?q=Matching&status=todo&page=2"
        self.page.goto(url)
        self.page.evaluate("window.__notesRetained = true")
        self.page.locator(f"#note-{notes[0].pk}").get_by_role(
            "button", name="Épingler la note", exact=True
        ).click()
        expect(self.page.locator(f"#note-{notes[0].pk}")).to_have_count(0)
        expect(self.page.locator(f"#note-{notes[1].pk}")).to_have_count(1)
        expect(self.page.locator('[data-hero-count="notes"]')).to_have_text("51")
        expect(self.page.locator(".collection-pagination__summary")).to_have_text("Page 2 sur 2")
        self.assertEqual(self.page.url, url)
        self.assertTrue(self.page.evaluate("window.__notesRetained"))
        notes[0].refresh_from_db()
        self.assertTrue(notes[0].is_pinned)

    def test_note_creation_errors_and_saved_refresh_failure_never_duplicate_a_note(self):
        url = self.live_server_url + reverse("study:custom_notes")
        self.page.goto(url)
        self.page.evaluate("window.__notesRetained = true")
        self.page.get_by_role("button", name="Nouvelle note", exact=True).click()
        dialog = self.page.locator("#note-create-dialog")
        dialog.get_by_label("Votre note").fill("Brouillon privé.")
        requests = []
        self.page.route(url, lambda route: requests.append(route))
        dialog.get_by_role("button", name="Enregistrer", exact=True).click()
        expect(dialog.get_by_role("button", name="Enregistrer", exact=True)).to_be_disabled()
        self.page.keyboard.press("Escape")
        expect(dialog).to_be_visible()
        dialog.locator("form").evaluate("form => form.requestSubmit()")
        self.assertEqual(len(requests), 1)
        requests[0].fulfill(status=503, json={"error": "Échec temporaire."})
        expect(dialog.locator("[data-annotation-create-error]")).to_have_text("Échec temporaire.")
        expect(dialog.get_by_label("Votre note")).to_have_value("Brouillon privé.")
        self.assertEqual(Annotation.objects.filter(user=self.user).count(), 0)
        self.page.unroute(url)

        def fail_refresh(route):
            if route.request.method == "GET":
                route.fulfill(status=503, body="Unavailable")
            else:
                route.continue_()

        self.page.route(url, fail_refresh)
        dialog.get_by_role("button", name="Enregistrer", exact=True).click()
        expect(dialog).to_be_hidden()
        expect(self.page.locator("[data-annotation-toast]")).to_contain_text("Action enregistrée")
        self.assertEqual(Annotation.objects.filter(user=self.user, body="Brouillon privé.").count(), 1)
        self.page.get_by_role("button", name="Nouvelle note", exact=True).click()
        expect(dialog.get_by_label("Votre note")).to_have_value("")
        self.assertTrue(self.page.evaluate("window.__notesRetained"))

    def test_search_study_bookmarks_refill_results_and_preserve_unsubmitted_filters(self):
        notes = self._pagination_annotations(101, study_later=True)
        url = self.live_server_url + reverse("study:annotation_search") + "?q=Matching&study=1"
        self.page.goto(url)
        self.page.evaluate("window.__notesRetained = true")
        self.page.get_by_role("search").locator('input[name="q"]').fill("Recherche en cours")
        card = self.page.locator(f"#annotation-{notes[-1].pk}")
        card.get_by_role("button", name="Retirer de l’étude", exact=True).click()
        expect(card).to_have_count(0)
        expect(self.page.locator("[data-annotation-item]")).to_have_count(100)
        expect(self.page.locator(f"#annotation-{notes[0].pk}")).to_have_count(1)
        expect(self.page.locator("[data-annotation-result-count]")).to_have_text("100 éléments")
        expect(self.page.locator("[data-annotation-result-limit]")).not_to_be_visible()
        expect(self.page.get_by_role("search").locator('input[name="q"]')).to_have_value("Recherche en cours")
        self.assertEqual(self.page.url, url)
        self.assertTrue(self.page.evaluate("window.__notesRetained"))
        notes[-1].refresh_from_db()
        self.assertFalse(notes[-1].study_later)

    def test_note_plain_forms_create_edit_and_update_markers_without_javascript(self):
        context = self.browser.new_context(
            java_script_enabled=False, service_workers="block",
            storage_state=self.context.storage_state(),
        )
        self.addCleanup(context.close)
        page = context.new_page()
        page.goto(self.live_server_url + reverse("study:custom_notes"))
        create = page.locator("noscript details").first
        create.locator("summary").click()
        create.get_by_label("Votre note").fill("Corps sans JavaScript.")
        create.get_by_role("button", name="Enregistrer", exact=True).click()
        note = Annotation.objects.get(user=self.user, body="Corps sans JavaScript.")
        card = page.locator(f"#note-{note.pk}")
        edit = card.locator("noscript details")
        edit.locator("summary").click()
        edit.get_by_label("Votre note").fill("Corps corrigé sans JavaScript.")
        edit.get_by_role("button", name="Enregistrer", exact=True).click()
        for label in ("Épingler la note", "Ajouter à étudier", "Marquer comme terminé"):
            card.get_by_role("button", name=label, exact=True).click()
        note.refresh_from_db()
        self.assertEqual(note.body, "Corps corrigé sans JavaScript.")
        self.assertTrue(note.is_pinned and note.study_later and note.completed)

    def test_notes_actions_apply_in_place_in_table_mode(self):
        recent = [
            Annotation.objects.create(
                user=self.user,
                task=self.task,
                kind=AnnotationKind.NOTE,
                title=f"Ligne {index}",
                body=f"corps {index}",
            )
            for index in range(2)
        ]
        older = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="Ligne ancienne",
            body="corps ancien",
        )
        Annotation.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timezone.timedelta(days=30)
        )
        notes_url = reverse(
            "study:task_notes", args=[self.part.slug, self.task.slug]
        )
        self.page.set_viewport_size({"width": 1200, "height": 900})
        self.page.goto(self.live_server_url + notes_url)
        self.page.get_by_role("button", name="Tableau").click()
        url_before = self.page.url

        row = self.page.locator(
            f'[data-annotation-item="{recent[0].pk}"]'
        )
        row.wait_for(state="visible")
        # Table mode reuses the card node, so there is still only one of it.
        self.assertEqual(row.count(), 1)
        self.assertEqual(
            row.evaluate("element => getComputedStyle(element).display"),
            "grid",
        )
        sections = self.page.locator(".notes-date-section")
        self.assertEqual(sections.count(), 2)
        self.assertEqual(
            sections.first.locator(".notes-date-section__count")
            .inner_text()
            .strip(),
            "2",
        )

        study_hero = self.page.locator('[data-hero-count="study"]')
        row.locator('form[data-annotation-action="study"] button').click()
        row.locator(".annotation-card__study").wait_for(state="visible")
        self.assertEqual(study_hero.inner_text().strip(), "1")
        self.assertEqual(self.page.url, url_before)

        row.locator('form[data-annotation-action="complete"] button').click()
        row.locator(".annotation-card__done").wait_for(state="visible")
        recent[0].refresh_from_db()
        self.assertTrue(recent[0].completed)

        # The edit dialog reads its values from the same node.
        row.get_by_role("button", name="Modifier la note").click()
        edit_dialog = self.page.locator("#note-edit-dialog")
        edit_dialog.wait_for(state="visible")
        self.assertEqual(
            edit_dialog.get_by_label("Titre (facultatif)").input_value(),
            "Ligne 0",
        )
        edit_dialog.get_by_role("button", name="Annuler", exact=True).click()
        edit_dialog.wait_for(state="hidden")

        # Deleting drops the one node and recounts its date section.
        row.locator('form[data-annotation-action="delete"] button').click()
        self.page.locator("[data-confirm-accept]").click()
        row.wait_for(state="detached")
        self.assertEqual(
            sections.first.locator(".notes-date-section__count")
            .inner_text()
            .strip(),
            "1",
        )
        self.assertEqual(
            self.page.locator('[data-tab-count="notes"]').inner_text().strip(),
            "2",
        )
        self.assertEqual(self.page.url, url_before)

        # Emptying a section removes it; emptying the tab shows the empty state.
        for annotation in (recent[1], older):
            node = self.page.locator(
                f'[data-annotation-item="{annotation.pk}"]'
            )
            node.locator('form[data-annotation-action="delete"] button').click()
            self.page.locator("[data-confirm-accept]").click()
            node.wait_for(state="detached")
        self.assertEqual(sections.count(), 0)
        self.page.locator("#notes-panel .empty").wait_for(state="visible")
        expect(self.page.locator("[data-collection-view-toggle]")).not_to_be_visible()
        self.assertEqual(self.page.url, url_before)
        self.assert_no_horizontal_overflow()

    def test_notes_status_filter_removes_toggled_item_in_place(self):
        note = Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            title="À classer",
            body="corps",
        )
        notes_url = reverse(
            "study:task_notes", args=[self.part.slug, self.task.slug]
        )
        self.page.goto(self.live_server_url + notes_url + "?status=todo")
        url_before = self.page.url
        card = self.page.locator(
            f'.annotation-card[data-annotation-item="{note.pk}"]'
        )
        card.wait_for(state="visible")
        tab = self.page.locator('[data-tab-count="notes"]')
        self.assertEqual(tab.inner_text().strip(), "1")

        # Marking it done drops it from the "À faire" filter, no reload.
        card.locator(
            'form[data-annotation-action="complete"] button'
        ).click()
        self.page.locator(
            f'[data-annotation-item="{note.pk}"]'
        ).first.wait_for(state="detached")
        self.assertEqual(self.page.url, url_before)
        self.assertEqual(tab.inner_text().strip(), "0")
        self.page.locator("#notes-panel .empty").wait_for(state="visible")
        note.refresh_from_db()
        self.assertTrue(note.completed)

    def test_mobile_expression_lots_and_highlighted_answers(self):
        category = PhraseCategory.objects.create(
            slug="browser-vocab",
            name="Vocabulaire mobile",
            content_key="test-category:browser-vocab",
            order=1,
        )
        prompt = self.first.response.prompts.get(is_canonical=True)
        for _ in range(16):
            phrase = factories.make_phrase(
                category=category,
                tier="response",
            )
            phrase.source_prompts.add(prompt)
            factories.make_phrase_card(user=self.user, phrase=phrase)

        for _ in range(50):
            phrase = factories.make_phrase(
                category=category,
                tier="subject",
            )
            phrase.source_prompts.add(prompt)
            factories.make_phrase_card(user=self.user, phrase=phrase)

        shared_phrases = []
        for _ in range(16):
            phrase = factories.make_phrase(
                category=category,
                tier="shared",
            )
            shared_phrases.append(phrase)
            factories.make_phrase_card(user=self.user, phrase=phrase)
            factories.make_phrase_card(
                user=self.user,
                phrase=phrase,
                card_type=CardType.PHRASE_RECOGNITION,
            )

        self.page.set_viewport_size({"width": 320, "height": 568})
        response_url = response_detail_url(self.first.response)
        self.page.goto(self.live_server_url + response_url)
        self.page.get_by_role(
            "link",
            name="Lot 1 · 10 expressions",
        ).wait_for()
        self.page.get_by_role(
            "link",
            name="Lot 2 · 6 expressions",
        ).wait_for()
        vocabulary_lots = self.page.locator(
            ".response-batches--vocabulary .response-batch"
        )
        self.assertEqual(vocabulary_lots.count(), 5)
        self.assertEqual(
            self.page.locator(
                ".response-batches--expressions .response-batch"
            ).count(),
            2,
        )
        lot_layouts = vocabulary_lots.evaluate_all(
            """
            lots => lots.map(lot => {
              const style = getComputedStyle(lot);
              return {
                fits: lot.scrollWidth <= lot.clientWidth + 1,
                height: lot.getBoundingClientRect().height,
                borders: [
                  style.borderTopColor,
                  style.borderRightColor,
                  style.borderBottomColor,
                  style.borderLeftColor,
                ],
                pseudoContent: getComputedStyle(lot, '::before').content,
              };
            })
            """
        )
        self.assertTrue(all(item["fits"] for item in lot_layouts))
        self.assertTrue(all(item["height"] <= 72 for item in lot_layouts))
        self.assertTrue(
            all(len(set(item["borders"])) == 1 for item in lot_layouts)
        )
        self.assertTrue(
            all(item["pseudoContent"] == "none" for item in lot_layouts)
        )

        subject_controls = self.page.locator(
            '[data-recall-controls="response-subject-vocabulary-recall-catalog"]'
        )
        related_controls = self.page.locator(
            '[data-recall-controls="response-related-vocabulary-recall-catalog"]'
        )
        subject_controls.wait_for()
        related_controls.wait_for()
        subject_french = self.page.locator(
            '#response-subject-vocabulary-recall-catalog '
            '[data-recall-cell="french"]'
        ).first
        subject_french_content = subject_french.locator(
            "[data-recall-content]"
        )
        related_french_content = self.page.locator(
            '#response-related-vocabulary-recall-catalog '
            '[data-recall-cell="french"] [data-recall-content]'
        ).first
        subject_controls.locator(
            '[data-recall-column="french"]'
        ).click()
        self.assertNotEqual(
            subject_french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        self.assertEqual(
            related_french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        subject_french.click()
        self.assertEqual(
            subject_french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        self.assert_no_horizontal_overflow()

        for phrase in shared_phrases:
            phrase.source_prompts.add(prompt)
        category_url = reverse(
            "study:task_vocabulary_category",
            args=[
                prompt.theme.task.part.slug,
                prompt.theme.task.slug,
                category.slug,
            ],
        )
        self.page.goto(self.live_server_url + category_url)
        self.open_vocabulary_lots(2)
        self.assertEqual(
            self.page.locator(".batch-card").count(),
            2,
        )
        self.assertEqual(
            self.page.locator(".phrase__ex mark").count(),
            len(shared_phrases),
        )

        recall_controls = self.page.locator(
            '[data-recall-controls="vocabulary-recall-catalog"]'
        )
        recall_controls.wait_for()
        cards_button = self.page.locator(
            '[data-collection-view-option="cards"]'
        )
        table_button = self.page.locator(
            '[data-collection-view-option="table"]'
        )
        cards_button.click()
        french_cell = self.page.locator(
            '#vocabulary-recall-catalog [data-recall-cell="french"]'
        ).first
        french_content = french_cell.locator("[data-recall-content]")
        recall_controls.locator('[data-recall-column="french"]').click()
        self.assertNotEqual(
            french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        table_button.click()
        self.assertNotEqual(
            french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        french_cell.click()
        self.assertEqual(
            french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        cards_button.click()
        self.assertEqual(
            french_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )

        recall_controls.locator('[data-recall-column="meaning"]').click()
        meaning_cell = self.page.locator(
            '#vocabulary-recall-catalog [data-recall-cell="meaning"]'
        ).first
        meaning_content = meaning_cell.locator("[data-recall-content]")
        self.assertNotEqual(
            meaning_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        meaning_cell.press("Enter")
        self.assertEqual(
            meaning_content.evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        self.assert_no_horizontal_overflow()

        batch_url = self.page.locator(".batch-card").first.get_attribute("href")
        self.assertTrue(batch_url)
        self.page.goto(self.live_server_url + batch_url)
        expect(self.page.locator("html")).to_have_attribute("data-collection-view-mode", "table")
        expect(self.page.locator("#vocabulary-recall-catalog .phrase")).to_have_count(10)
        self.page.get_by_role("link", name="Pratiquer ce lot", exact=True).click()
        self.page.locator("#card-front > *").first.wait_for()
        self.assert_no_horizontal_overflow()
        self.page.locator("#reveal").click()
        self.page.wait_for_function(
            "() => !document.querySelector('#card-back').classList.contains('hidden')"
        )
        highlighted = self.page.locator("#card-back mark").first
        self.assertGreater(self.page.locator("#card-back mark").count(), 0)
        self.assertEqual(
            highlighted.text_content(),
            shared_phrases[0].anchor,
        )
        self.assert_no_horizontal_overflow()

    def test_home_navigation_cards_are_compact_and_responsive(self):
        dashboard_url = self.live_server_url + reverse("study:dashboard")
        expected = [
            ("learn", reverse("study:learn")),
            ("comprehension", reverse("study:comprehension_hub")),
            ("expression", reverse("study:expression")),
            ("notes", reverse("study:notes_overview")),
            ("simulation", reverse("study:simulation")),
        ]

        self.page.set_viewport_size({"width": 1110, "height": 700})
        self.page.emulate_media(reduced_motion="reduce")
        self.page.goto(dashboard_url)
        cards = self.page.locator("[data-home-destination]")
        expect(cards).to_have_count(5)
        self.assertEqual(
            cards.evaluate_all(
                """
                cards => cards.map(card => [
                  card.dataset.homeDestination,
                  new URL(card.href).pathname,
                  card.tagName,
                ])
                """
            ),
            [[key, path, "A"] for key, path in expected],
        )
        desktop_tiles = cards.evaluate_all(
            """
            cards => cards.map(card => {
              const box = card.getBoundingClientRect();
              const style = getComputedStyle(card);
              return {
                x: box.x,
                y: box.y,
                width: box.width,
                height: box.height,
                background: style.backgroundImage,
                radii: [
                  parseFloat(style.borderTopLeftRadius),
                  parseFloat(style.borderTopRightRadius),
                  parseFloat(style.borderBottomRightRadius),
                  parseFloat(style.borderBottomLeftRadius),
                ],
              };
            })
            """
        )
        self.assertAlmostEqual(desktop_tiles[0]["y"], desktop_tiles[1]["y"], delta=2)
        self.assertAlmostEqual(desktop_tiles[2]["y"], desktop_tiles[3]["y"], delta=2)
        self.assertAlmostEqual(
            desktop_tiles[0]["width"], desktop_tiles[1]["width"], delta=2
        )
        self.assertAlmostEqual(
            desktop_tiles[2]["width"], desktop_tiles[3]["width"], delta=2
        )
        self.assertTrue(
            all(130 <= tile["height"] <= 150 for tile in desktop_tiles),
            desktop_tiles,
        )
        self.assertEqual(
            {tile["background"] for tile in desktop_tiles},
            {"none"},
        )
        self.assertTrue(
            all(
                min(tile["radii"]) == 0
                and max(tile["radii"]) == 0
                for tile in desktop_tiles
            ),
            desktop_tiles,
        )
        expect(
            self.page.locator(
                ".home-today, .home-queue, .home-skills, .home-spotlight"
            )
        ).to_have_count(0)
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 860, "height": 700})
        self.page.mouse.move(0, 0)
        tablet_tiles = cards.evaluate_all(
            """
            cards => cards.map(card => {
              const box = card.getBoundingClientRect();
              return {y: box.y, width: box.width, height: box.height};
            })
            """
        )
        self.assertAlmostEqual(tablet_tiles[0]["y"], tablet_tiles[1]["y"], delta=2)
        self.assertAlmostEqual(
            tablet_tiles[0]["width"], tablet_tiles[1]["width"], delta=2
        )
        self.assertTrue(
            all(150 <= tile["height"] <= 175 for tile in tablet_tiles),
            tablet_tiles,
        )
        self.assert_no_horizontal_overflow()

        for width, columns, minimum, maximum in (
            (760, 2, 145, 165),
            (390, 1, 90, 105),
            (320, 1, 90, 105),
        ):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 700})
                self.page.mouse.move(0, 0)
                self.assertEqual(
                    self.page.locator(".home-destinations").evaluate(
                        "grid => getComputedStyle(grid).gridTemplateColumns.split(' ').length"
                    ),
                    columns,
                )
                heights = cards.evaluate_all(
                    "cards => cards.map(card => card.getBoundingClientRect().height)"
                )
                self.assertTrue(
                    all(minimum <= height <= maximum for height in heights),
                    heights,
                )
                self.assert_no_horizontal_overflow()

    def install_course_fixture(self):
        catalog = course_catalog()
        for target in ("study.views.learning.load_course_catalog", "study.views.course.load_course_catalog"):
            loader = mock.patch(target, return_value=catalog)
            loader.start()
            self.addCleanup(loader.stop)
        return catalog

    def test_learning_progress_rejects_malformed_payloads_and_restores_filter_focus(self):
        lesson = self.install_course_fixture().lessons[0]
        self.page.goto(self.live_server_url + reverse("study:learn"))
        self.page.locator("[data-learning-search]").fill(lesson.title)
        active_filter = self.page.locator(
            "[data-learning-status-filter='unfinished']"
        )
        active_filter.click()
        row = self.page.locator(f'[data-learning-lesson-id="{lesson.id}"]')
        check = row.locator("[data-learning-card-check]")
        total = self.page.locator("[data-learning-completed-total]")
        original_total = total.inner_text()
        original_status = row.get_attribute("data-learning-status")
        form = row.locator("[data-learning-card-progress]")
        endpoint = self.live_server_url + form.get_attribute("action")
        for payload in ({}, {"completed": "false"}):
            with self.subTest(payload=payload):
                def malformed(route):
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps(payload),
                    )
                self.page.route(endpoint, malformed)
                check.click()
                expect(self.page.locator(
                    "[data-learning-progress-error]"
                )).to_be_visible()
                expect(check).to_be_enabled()
                expect(check).to_have_attribute("aria-checked", "false")
                expect(row).to_have_attribute(
                    "data-learning-status", original_status
                )
                expect(total).to_have_text(original_total)
                self.page.unroute(endpoint, malformed)
        check.focus()
        self.page.keyboard.press("Space")
        expect(row).to_be_hidden()
        expect(active_filter).to_be_focused()
        self.assertIsNotNone(LearningLessonProgress.objects.get(
            user=self.user, lesson_id=lesson.id
        ).completed_at)

    def test_learning_progress_does_not_steal_focus_after_filtering(self):
        lesson = self.install_course_fixture().lessons[0]
        self.page.goto(self.live_server_url + reverse("study:learn"))
        search = self.page.locator("[data-learning-search]")
        search.fill(lesson.title)
        self.page.locator("[data-learning-status-filter='unfinished']").click()
        row = self.page.locator(f'[data-learning-lesson-id="{lesson.id}"]')
        form = row.locator("[data-learning-card-progress]")
        endpoint = self.live_server_url + form.get_attribute("action")
        pending = []

        def delayed(route):
            pending.append(route)

        self.page.route(endpoint, delayed)
        check = row.locator("[data-learning-card-check]")
        check.click()
        expect(check).to_be_disabled()
        search.focus()
        self.assertEqual(len(pending), 1)
        route = pending[0]
        route.fulfill(response=route.fetch())
        expect(row).to_be_hidden()
        expect(search).to_be_focused()
        self.page.unroute(endpoint, delayed)

    def test_course_filters_navigation_completion_and_responsive_examples(self):
        self.install_course_fixture()
        self.page.set_viewport_size({"width": 1200, "height": 800})
        self.page.goto(self.live_server_url + reverse("study:learn"))
        expect(self.page.locator("html")).to_have_attribute("data-collection-view-mode", "table")
        self.page.get_by_role("button", name="Tableau").click()
        expect(self.page.locator("[data-learning-module-details][open]")).to_have_count(0)
        expect(self.page.locator(".area-hero__metrics dt").first).to_have_text("Catégories")
        expect(self.page.locator("[data-learning-module-filter='all']")).to_have_text("Toutes les catégories")
        expect(self.page.locator(".learn-toolbar .learn-reading-note")).to_have_count(1)
        expect(self.page.locator(".learn-page > p")).to_have_count(0)
        level_filter = self.page.get_by_role("combobox", name="Niveau CEFR", exact=True)
        expect(level_filter).to_have_css("border-radius", "6px")
        self.assertEqual(level_filter.evaluate("element => element.tagName"), "SELECT")
        level_filter.focus()
        expect(level_filter).to_be_focused()
        for width in (320, 390):
            self.page.set_viewport_size({"width": width, "height": 844})
            search_top = self.page.locator("[data-learning-search]").evaluate(
                "element => element.getBoundingClientRect().top + window.scrollY"
            )
            self.assertLess(search_top, 650)
            self.assert_no_horizontal_overflow()
        self.page.locator("[data-learning-level-filter]").select_option("A2")
        self.page.locator("[data-learning-search]").fill("ecole")
        expect(self.page.locator("[data-learning-lesson]:visible")).to_have_count(1)
        self.assertIn("level=A2", self.page.url)
        row = self.page.locator("[data-learning-lesson]:visible")
        for width in (320, 390, 768, 1200):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
            check = row.locator("[data-learning-card-check]")
            self.assertLess(check.evaluate("button => parseFloat(getComputedStyle(button, '::before').width)"), 20)
        row.locator(".learn-lesson-card__body strong a").click()
        self.page.wait_for_url("**/apprendre/cours/a2-foundations/?level=A2")
        expect(self.page.locator(".learn-lesson-nav a")).to_have_count(0)
        example = self.page.locator(".learn-example").first
        expect(example.locator("blockquote strong")).to_have_count(2)
        expect(example.locator("blockquote")).to_have_css("font-weight", "400")
        expect(example.locator("blockquote strong").first).to_have_css(
            "font-weight", "700"
        )
        self.assertEqual(example.locator("blockquote").inner_text().count("\n"), 1)
        self.assertNotIn("**", example.locator("[data-read-aloud-text]").text_content())
        expect(self.page.locator("[data-annotation-root]").first).to_have_attribute(
            "data-annotation-source-key", "learn:a2-foundations:rule"
        )
        self.page.locator("[data-learning-completion-button]").click()
        expect(self.page.locator("[data-learning-completion-button]")).to_have_attribute("aria-pressed", "true")
        self.assertFalse(CourseAttempt.objects.filter(user=self.user).exists())
        for width in (320, 390, 768, 1200):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
        self.page.get_by_role("link", name="Toutes les leçons").click()
        expect(self.page.locator("[data-learning-level-filter]")).to_have_value("A2")
        self.page.locator("[data-learning-status-filter='done']").click()
        expect(self.page.locator("[data-learning-lesson]:visible")).to_have_count(1)
        self.page.locator("[data-learning-search]").fill("subjonctif")
        expect(self.page.locator("[data-learning-empty]")).to_be_visible()
        self.page.get_by_role("link", name="Bibliothèque de référence", exact=True).click()
        self.page.wait_for_url("**/apprendre/?scope=reference&q=subjonctif")
        expect(self.page.locator("[data-learning-level-filter]")).to_have_count(0)
        expect(self.page.locator(".area-hero__metrics dt").first).to_have_text("Parcours")
        expect(self.page.locator("[data-learning-module-filter='all']")).to_have_text("Tous les parcours")
        expect(self.page.locator(".learn-page > p")).to_have_text(
            "The small check marks reading completion only, not assessed grammar control or an official level."
        )
        self.assertGreater(self.page.locator("[data-learning-lesson]:visible").count(), 0)

    def test_course_sidebar_and_explicit_french_mentions(self):
        lesson = next(
            lesson for lesson in load_course_catalog().lessons
            if lesson.id == "a1-sentence-foundations"
        )
        reference = load_learning_catalog().lessons[0]
        LearningLessonProgress.objects.bulk_create([
            LearningLessonProgress(user=self.user, lesson_id=reading.id)
            for reading in (lesson, reference)
        ])
        self.page.goto(self.live_server_url + reverse("study:learn"))
        self.page.locator("[data-learning-search]").fill("conversational on from nous")
        row = self.page.locator("[data-learning-lesson]:visible")
        expect(row).to_have_count(1)
        row.locator(".learn-lesson-card__body strong a").click()
        self.page.wait_for_url("**" + reverse("study:course_lesson", args=[lesson.slug]))
        sidebar = self.page.get_by_role("complementary", name="Lesson overview")
        article = self.page.locator(".learn-lesson-content")
        expect(sidebar.locator(":scope > p code")).to_have_text(["on", "nous"])
        expect(sidebar.get_by_role("link", name="Practise this lesson")).to_have_count(1)
        point = self.page.locator("#on-everyone .learn-key-points li").nth(1)
        expect(point).to_have_text("Do not assume that on always includes the speaker.")
        expect(point.locator("code")).to_have_text("on")
        expect(point.locator("code")).to_have_attribute("lang", "fr")
        expect(self.page.locator("#on-everyone h2 code")).to_have_text("On")
        self.assertNotIn("`", article.inner_text())
        self.assertNotIn("`", sidebar.inner_text())
        self.assertIn(
            "every person on Earth",
            self.page.locator("#everyone-world > p").inner_text(),
        )
        self.assertNotIn(
            "on", self.page.locator("#everyone-world > p code").all_text_contents(),
        )
        for width in (960, 1024, 1440):
            self.page.set_viewport_size({"width": width, "height": 900})
            self.page.evaluate("window.scrollTo(0, 0)")
            side_box, text_box = sidebar.bounding_box(), article.bounding_box()
            self.assertGreater(side_box["x"], text_box["x"] + text_box["width"])
            self.assertAlmostEqual(side_box["y"], text_box["y"], delta=2)
            self.assertLess(side_box["width"], text_box["width"])
            self.assert_no_horizontal_overflow()
        for width in (320, 390, 768, 959):
            self.page.set_viewport_size({"width": width, "height": 900})
            self.page.evaluate("window.scrollTo(0, 0)")
            side_box, text_box = sidebar.bounding_box(), article.bounding_box()
            self.assertLessEqual(side_box["y"] + side_box["height"], text_box["y"])
            expect(sidebar).to_have_css("position", "relative")
            self.assert_no_horizontal_overflow()
        self.page.set_viewport_size({"width": 1200, "height": 360})
        self.page.evaluate("window.scrollTo(0, 1000)")
        expect(sidebar).to_have_css("position", "sticky")
        side_box = sidebar.bounding_box()
        nav_box = self.page.locator(".nav").bounding_box()
        self.assertGreaterEqual(side_box["y"], nav_box["y"] + nav_box["height"])
        self.assertLessEqual(side_box["y"] + side_box["height"], 360)
        self.assertTrue(sidebar.evaluate("el => el.scrollHeight > el.clientHeight"))
        practice_link = sidebar.get_by_role("link", name="Practise this lesson")
        practice_link.focus()
        expect(practice_link).to_be_in_viewport()
        self.page.keyboard.press("Enter")
        self.page.wait_for_url("**" + reverse("study:course_practice", args=[lesson.slug]))
        guidance = self.page.locator(".course-guidance")
        guidance.locator("summary").click()
        expect(guidance.locator("dt code")).to_have_text("On")
        self.page.get_by_role("button", name="Learning practice", exact=True).click()
        self.page.wait_for_url("**/apprendre/pratique/*/")
        scope = self.page.locator(".course-selection")
        scope.locator("summary").click()
        expect(scope.locator("code")).to_have_text("On")
        self.assertNotIn("`", scope.inner_text())
        self.page.goto(self.live_server_url + reverse("study:learn_lesson", args=[reference.slug]))
        expect(self.page.locator(".course-reading-layout")).to_have_count(0)
        expect(self.page.locator(".course-reading-intro")).to_have_count(0)
        with self.browser.new_context(
            storage_state=self.context.storage_state(), java_script_enabled=False,
            viewport={"width": 1200, "height": 800},
        ) as context:
            page = context.new_page()
            page.goto(self.live_server_url + reverse("study:course_lesson", args=[lesson.slug]))
            aside = page.get_by_role("complementary", name="Lesson overview")
            body = page.locator(".learn-lesson-content").bounding_box()
            self.assertGreater(aside.bounding_box()["x"], body["x"] + body["width"])
            aside.get_by_role("link", name="Practise this lesson").click()
            page.wait_for_url("**" + reverse("study:course_practice", args=[lesson.slug]))

    def test_bundled_course_search_and_examples_render_across_levels(self):
        catalog = load_course_catalog()
        lessons = [
            next(
                lesson for lesson in catalog.lessons if lesson.cefr_level == level
            )
            for level in ("A1", "A2", "B1", "B2", "C1-preparation")
        ]
        # Keep this rendering journey read-only; starting and completing a
        # reading session have separate browser coverage.
        LearningLessonProgress.objects.bulk_create([
            LearningLessonProgress(user=self.user, lesson_id=lesson.id) for lesson in lessons
        ])
        for lesson in lessons:
            level = lesson.cefr_level
            with self.subTest(level=level):
                self.page.goto(self.live_server_url + reverse("study:learn"))
                self.page.locator("[data-learning-level-filter]").select_option(level)
                self.page.locator("[data-learning-search]").fill(lesson.title)
                expect(
                    self.page.locator("[data-learning-lesson]:visible")
                ).to_have_count(1)
                self.assert_no_horizontal_overflow()

                self.page.goto(
                    self.live_server_url
                    + reverse("study:course_lesson", args=[lesson.slug])
                    + f"?level={level}"
                )
                expect(self.page.locator("h1")).to_have_text(lesson.title)
                expect(self.page.locator("[data-annotation-root]")).to_have_count(
                    len(lesson.sections)
                )
                self.assertNotIn(
                    "`", self.page.locator(".course-reading-layout").inner_text(),
                )
                expect(
                    self.page.locator(".course-reading-layout code:not([lang='fr'])")
                ).to_have_count(0)
                examples = [
                    example
                    for section in lesson.sections
                    for example in section.examples
                ]
                rendered = self.page.locator(".learn-example blockquote")
                expect(rendered).to_have_count(len(examples))
                for index, example in enumerate(examples):
                    text = rendered.nth(index).inner_text()
                    self.assertNotIn("**", text)
                    self.assertEqual(text.count("\n"), example.french.count("\n"))
                for width in (320, 768, 1200):
                    self.page.set_viewport_size({"width": width, "height": 844})
                    self.assert_no_horizontal_overflow()

                self.page.get_by_role("link", name="Practise this lesson").click()
                self.page.wait_for_url(
                    "**" + reverse("study:course_practice", args=[lesson.slug])
                )
                expect(
                    self.page.get_by_role("heading", name="Practise this lesson")
                ).to_be_visible()
                guidance = self.page.locator(".course-guidance")
                guidance.locator("summary").click()
                self.assertNotIn("`", guidance.inner_text())
                self.page.set_viewport_size({"width": 320, "height": 844})
                self.assert_no_horizontal_overflow()
        self.assertFalse(CourseAttempt.objects.filter(user=self.user).exists())

    def test_course_practice_hints_check_and_production_without_client_keys(self):
        catalog = self.install_course_fixture()
        lesson = catalog.lessons[0]
        self.page.goto(self.live_server_url + reverse("study:course_practice", args=[lesson.slug]))
        self.assertNotIn("Private check feedback", self.page.content())
        self.assertNotIn(lesson.production_task.model_answer, self.page.content())
        self.page.get_by_role("button", name="Learning practice", exact=True).click()
        self.page.wait_for_url("**/apprendre/pratique/*/")
        practice = CourseAttempt.objects.get(user=self.user, mode="practice")
        first = practice.snapshot["items"][0]
        self.page.locator(f"#item-{first['id']}").get_by_role("button", name="Reveal a hint / answer").click()
        expect(self.page.locator(f"#item-{first['id']} .course-feedback")).to_be_visible()
        self.assertIn(first["explanation"], self.page.locator("body").inner_text())
        self.assertNotIn("Private check feedback", self.page.content())
        self.page.get_by_role("link", name="Practice and history").click()
        self.page.get_by_role("button", name="Start / resume check").click()
        self.page.wait_for_url("**/apprendre/pratique/*/")
        attempt = CourseAttempt.objects.get(user=self.user, mode="check")
        self.assertNotIn("Private check feedback", self.page.content())
        expect(self.page.get_by_role("button", name="Reveal a hint / answer")).to_have_count(0)
        for width in (320, 390, 768, 1200):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
        for item in attempt.snapshot["items"]:
            field = self.page.locator(f"[name='answer-{item['id']}']")
            if item["kind"] == "choice":
                self.page.locator(f"[name='answer-{item['id']}'][value='école']").check()
            else:
                field.fill("L’ÉCOLE.")
        self.page.get_by_role("button", name="Submit all answers once").click()
        expect(self.page.get_by_role("heading", name="First submitted results")).to_be_visible()
        expect(self.page.locator(".course-feedback")).to_have_count(8)
        attempt.refresh_from_db()
        self.assertTrue(attempt.criterion_met)
        self.page.reload()
        expect(self.page.locator(".course-check-form")).to_have_count(0)
        self.page.get_by_role("link", name="Practice and history").click()
        expect(self.page.get_by_role("button", name="Start / resume review")).to_have_count(0)
        self.page.locator("#production-body").fill("Il y a une école et une maison.")
        self.page.get_by_role("button", name="Save and self-review").click()
        expect(self.page.get_by_role("heading", name="One possible model")).to_be_visible()
        self.page.get_by_role("button", name="I have reviewed my response").click()
        expect(self.page.get_by_text("No assessment score awarded.", exact=False)).to_be_visible()
        self.assertIsNotNone(CourseProduction.objects.get(user=self.user).self_reviewed_at)
        for width in (320, 390, 768, 1200):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()

    def test_course_section_guidance_is_compact_accessible_and_completed_only(self):
        lesson = sectioned_course_lesson()
        empty = replace(lesson.sections[0], id="new-teaching", title="New teaching without questions")
        lesson = replace(lesson, sections=(*lesson.sections, empty))
        for target in ("study.views.learning.load_course_catalog", "study.views.course.load_course_catalog"):
            loader = mock.patch(target, return_value=build_course_catalog([lesson]))
            loader.start()
            self.addCleanup(loader.stop)
        focused = replace(lesson, practice=tuple(
            item for item in lesson.practice if item.pool != "practice" or item.section_id == "section-0"
        ))
        practice = start_attempt(self.user, focused, "practice")
        for item in practice.snapshot["items"]:
            practice_event(
                self.user, practice.pk, item["id"], "answer",
                "" if item["kind"] == "text" else "maison",
            )
        self.page.goto(self.live_server_url + reverse("study:course_practice", args=[lesson.slug]))
        guidance = self.page.get_by_role("region", name="Section / item evidence")
        summary = guidance.locator("summary")
        expect(summary).to_have_text("Sections and practice focus (4)")
        expect(guidance.locator("details")).not_to_have_attribute("open", "")
        for width in (320, 390, 768, 1200):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assertLess(guidance.bounding_box()["height"], 350)
            self.assert_no_horizontal_overflow()
        summary.focus()
        self.page.keyboard.press("Enter")
        expect(guidance.locator("details")).to_have_attribute("open", "")
        expect(guidance.get_by_text("Recent incorrect or blank first answers", exact=False)).to_have_count(1)
        expect(guidance.get_by_text("Learning focus:", exact=False)).to_have_count(4)
        expect(guidance.get_by_text("No completed check / review item evidence.", exact=False)).to_have_count(4)
        expect(guidance.get_by_text("No check items.", exact=False)).to_be_visible()
        for width in (320, 390, 768, 1200):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
        guidance.get_by_role("link", name="Teaching section 1").click()
        self.page.wait_for_url("**/apprendre/cours/a1-foundations/#section-0")
        expect(self.page.locator("#section-0")).to_be_in_viewport()
        expect(self.page.locator(".course-guidance")).to_have_count(0)
        self.page.get_by_role("link", name="Practise this lesson").click()
        self.page.get_by_role("button", name="Learning practice", exact=True).click()
        self.page.wait_for_url("**/apprendre/pratique/*/")
        scope = self.page.locator(".course-selection")
        expect(scope.locator("summary")).to_have_text("Session scope: 1/4 teaching sections sampled")
        scope.locator("summary").click()
        expect(scope.get_by_text("Includes previously seen learning questions.", exact=False)).to_be_visible()
        self.assertNotIn("Private check feedback", self.page.content())
        self.page.get_by_role("link", name="Practice and history").click()
        self.page.get_by_role("button", name="Start / resume check").click()
        self.page.wait_for_url("**/apprendre/pratique/*/")
        attempt = CourseAttempt.objects.get(user=self.user, mode="check")
        for item in attempt.snapshot["items"]:
            if item["kind"] == "text":
                self.page.locator(f"[name='answer-{item['id']}']").fill(item["answers"][0])
            else:
                self.page.locator(f"[name='answer-{item['id']}'][value='école']").check()
        practice_url = self.live_server_url + reverse("study:course_practice", args=[lesson.slug])
        other_tab = self.context.new_page()
        other_tab.goto(practice_url)
        other_tab.locator(".course-guidance summary").click()
        expect(other_tab.get_by_text("No completed check / review item evidence.", exact=False)).to_have_count(4)
        self.assertNotIn("Private check feedback", other_tab.content())
        self.page.get_by_role("button", name="Submit all answers once").click()
        expect(self.page.get_by_role("heading", name="First submitted results")).to_be_visible()
        other_tab.reload()
        other_tab.locator(".course-guidance summary").click()
        expect(other_tab.get_by_text("latest first answers correct", exact=False)).to_have_count(3)
        expect(other_tab.get_by_text("No completed check / review item evidence.", exact=False)).to_have_count(1)
        for width in (320, 390, 768, 1200):
            other_tab.set_viewport_size({"width": width, "height": 844})
            self.assertLessEqual(other_tab.evaluate(
                "document.documentElement.scrollWidth - window.innerWidth"
            ), 1)
        self.assertNotIn("Private check feedback", other_tab.content())
        other_tab.close()

    def test_learn_nested_table_and_completion_controls(self):
        self.page.set_viewport_size({"width": 1200, "height": 800})
        self.page.goto(self.live_server_url + reverse("study:learn") + "?scope=reference")

        self.page.get_by_role("button", name="Tableau").click()
        expect(self.page.locator("html")).to_have_attribute(
            "data-collection-view-mode",
            "table",
        )
        modules = self.page.locator("[data-learning-module-details]")
        module_count = len(load_learning_catalog().modules)
        self.assertEqual(modules.count(), module_count)
        icon_colours = self.page.locator(
            ".learn-module .t1-theme__glyph .ui-icon"
        ).evaluate_all("icons => icons.map(icon => getComputedStyle(icon).color)")
        self.assertEqual(len(set(icon_colours)), 1)
        self.assertEqual(
            self.page.locator("[data-learning-module-details][open]").count(),
            0,
        )

        first_module = modules.first
        summaries = modules.locator(":scope > summary")
        compact_rows = summaries.evaluate_all(
            """summaries => {
              const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
              return summaries.every(summary =>
                summary.getBoundingClientRect().height <= 3.7 * rem
                && getComputedStyle(summary.querySelector('.t1-theme__description')).display === 'none'
              );
            }"""
        )
        self.assertTrue(compact_rows)
        self.assertEqual(
            self.page.locator(".learn-module__progress-track").count(),
            0,
        )
        module_total = first_module.locator("[data-learning-lesson]").count()
        expect(first_module.locator(".t1-theme__count")).to_have_text(
            f"{module_total} leçons"
        )
        module_status = first_module.locator("[data-learning-module-status]")
        expect(module_status).to_have_text(f"0/{module_total}")
        expect(module_status).to_have_class("progress-status progress-status--new")
        first_module.locator(":scope > summary").click()
        expect(first_module).to_have_attribute("open", "")
        self.assertGreater(
            first_module.locator("[data-learning-lesson]:visible").count(),
            0,
        )

        first_card = first_module.locator("[data-learning-lesson]").first
        check = first_card.locator("[data-learning-card-check]")
        self.assertEqual(check.get_attribute("aria-checked"), "false")
        check.click()
        expect(check).to_have_attribute("aria-checked", "true")
        expect(module_status).to_have_text(f"1/{module_total}")
        expect(module_status).to_have_class("progress-status progress-status--active")
        self.assertEqual(
            first_card.locator("[data-learning-card-status]").inner_text(),
            "Terminée",
        )
        self.assertTrue(
            first_card.locator(".subject-completion-check").evaluate(
                "form => form.classList.contains('is-complete')"
            )
        )
        self.page.reload()
        first_module.locator(":scope > summary").click()
        expect(check).to_have_attribute("aria-checked", "true")
        expect(first_card.locator("[data-learning-card-status]")).to_have_text(
            "Terminée"
        )
        check.click()
        expect(check).to_have_attribute("aria-checked", "false")
        expect(module_status).to_have_text(f"0/{module_total}")
        expect(module_status).to_have_class("progress-status progress-status--active")

        summary = first_module.locator(":scope > summary")
        summary.focus()
        summary.press("Enter")
        expect(first_card).not_to_be_visible()
        summary.press("Space")
        expect(first_card).to_be_visible()

        search = self.page.locator("[data-learning-search]")
        search.fill("subjonctif présent et passé")
        expect(
            self.page.locator("[data-learning-module-details][open]:visible")
        ).to_have_count(1)
        self.assertEqual(
            self.page.locator("[data-learning-lesson]:visible").count(),
            1,
        )

        search.fill("")
        self.page.get_by_role("button", name="Cartes").click()
        expect(self.page.locator("html")).to_have_attribute(
            "data-collection-view-mode",
            "cards",
        )
        self.assertEqual(
            self.page.locator("[data-learning-module-details][open]").count(),
            module_count,
        )
        expect(first_module.locator(".t1-theme__description")).to_be_visible()
        first_module.locator(":scope > summary").click()
        expect(first_card).not_to_be_visible()
        search.fill("articles et le genre")
        expect(first_card).to_be_visible()
        search.fill("")
        self.assert_no_horizontal_overflow()

        target_id = first_card.get_attribute("id")
        first_card.locator(".learn-lesson-card__body strong a").click()
        self.page.locator(".learn-content-section").wait_for()
        self.assertGreaterEqual(self.page.locator(".learn-example").count(), 4)
        self.assertEqual(
            self.page.locator(
                ".learn-outline, .learn-vocabulary-item, "
                ".learn-practice, .learn-takeaways"
            ).count(),
            0,
        )
        self.assertEqual(
            self.page.locator(
                ".learn-lesson-hero__identity > div > p"
            ).count(),
            1,
        )
        self.page.evaluate(
            "() => localStorage.setItem('collectionViewMode', 'table')"
        )
        self.page.get_by_role("link", name="Bibliothèque de référence").click()
        expect(self.page.locator("html")).to_have_attribute(
            "data-collection-view-mode",
            "table",
        )
        target = self.page.locator(f"#{target_id}")
        expect(target).to_be_visible()
        expect(
            target.locator(
                "xpath=ancestor::*[@data-learning-module-details][1]"
            )
        ).to_have_attribute("open", "")
        self.assert_no_horizontal_overflow()

    def test_learn_module_badge_updates_when_all_lessons_are_completed(self):
        lessons = load_learning_catalog().modules[0].lessons
        LearningLessonProgress.objects.bulk_create(
            [
                LearningLessonProgress(
                    user=self.user,
                    lesson_id=lesson.id,
                    completed_at=timezone.now(),
                )
                for lesson in lessons[1:]
            ]
        )
        self.page.goto(self.live_server_url + reverse("study:learn") + "?scope=reference")
        self.page.get_by_role("button", name="Tableau").click()
        module = self.page.locator("[data-learning-module-details]").first
        module.locator(":scope > summary").click()
        badge = module.locator("[data-learning-module-status]")
        check = module.locator("[data-learning-card-check]").first
        check.click()
        expect(badge).to_have_text(f"{len(lessons)}/{len(lessons)}")
        expect(badge).to_have_class("progress-status progress-status--done")
        self.page.reload()
        expect(badge).to_have_class("progress-status progress-status--done")
        module.locator(":scope > summary").click()
        check.click()
        expect(badge).to_have_text(f"{len(lessons) - 1}/{len(lessons)}")
        expect(badge).to_have_class("progress-status progress-status--active")

    def test_learn_table_disclosure_works_without_learning_script(self):
        self.page.evaluate(
            "() => localStorage.setItem('collectionViewMode', 'table')"
        )
        self.page.route("**/study/js/learning/learning.js*", lambda route: route.abort())
        self.page.goto(self.live_server_url + reverse("study:learn") + "?scope=reference")

        module = self.page.locator("[data-learning-module-details]").first
        lesson = module.locator("[data-learning-lesson]").first
        expect(lesson).not_to_be_visible()
        module.locator(":scope > summary").click()
        expect(lesson).to_be_visible()
        module.locator(":scope > summary").click()
        expect(lesson).not_to_be_visible()

    def test_learn_mobile_layout_and_new_lesson_examples(self):
        self.page.goto(self.live_server_url + reverse("study:learn") + "?scope=reference")
        self.page.get_by_role("button", name="Tableau").click()
        modules = self.page.locator("[data-learning-module-details]")
        modules.first.locator(":scope > summary").click()
        for width in (320, 390, 768):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.assert_no_horizontal_overflow()
                check = modules.first.locator("[data-learning-card-check]").first
                expect(check).to_be_visible()
                circle_width = check.evaluate(
                    "button => parseFloat(getComputedStyle(button, '::before').width)"
                )
                self.assertLess(circle_width, 20)

        self.page.set_viewport_size({"width": 390, "height": 844})
        for slug in (
            "time-clauses-conjunctions",
            "daily-school-work",
            "daily-description-personality",
        ):
            with self.subTest(lesson=slug):
                response = self.page.goto(
                    self.live_server_url
                    + reverse("study:learn_lesson", args=[slug])
                )
                self.assertEqual(response.status, 200, self.page.locator("body").inner_text())
                expect(self.page.locator(".learn-example").first).to_be_visible()
                self.assertGreaterEqual(self.page.locator(".learn-example").count(), 4)
                self.assertGreaterEqual(self.page.locator(".learn-mistake").count(), 2)
                self.assert_no_horizontal_overflow()

    def test_learn_bilingual_lists_preserve_line_breaks(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:learn_lesson", args=["writing-punctuation-typography"])
        )
        example = self.page.locator(".learn-example").filter(
            has_text="Pour préparer le dossier, il faut"
        )
        expect(example).to_have_count(1)
        for selector in ("blockquote", "figcaption > span"):
            with self.subTest(language=selector):
                text = example.locator(selector)
                expect(text).to_have_css("white-space", "pre-line")
                self.assertEqual(text.inner_text().count("\n"), 3)
        for width in (320, 768, 1200):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.assert_no_horizontal_overflow()

    def test_learn_country_reference_remains_readable_on_mobile(self):
        self.page.goto(
            self.live_server_url
            + reverse("study:learn_lesson", args=["lexicon-country-nationalities"])
        )
        references = self.page.locator('[id^="country-reference-"]')
        expect(references).to_have_count(5)
        expect(references.locator(".learn-key-points li")).to_have_count(51)
        for width in (320, 390, 1200):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.assert_no_horizontal_overflow()

    def test_mobile_notes_scope_picker_reveals_the_active_scope(self):
        for order, slug in enumerate(
            ("tache-0", "tache-1", "tache-2"),
            start=1,
        ):
            task = factories.make_task(part=self.part, slug=slug)
            task.order = order
            task.save(update_fields=["order"])
        self.task.order = 99
        self.task.save(update_fields=["order"])

        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.goto(
            self.live_server_url
            + reverse(
                "study:task_notes",
                args=[self.part.slug, self.task.slug],
            )
        )
        self.assertFalse(self.page.locator(".notes-scope-nav").is_visible())
        picker = self.page.locator(".notes-mobile-scope")
        picker.wait_for(state="visible")
        self.assertIn(
            "EO · Tache 3",
            picker.locator("summary").inner_text(),
        )
        picker.locator("summary").click()
        self.page.wait_for_function(
            """() => {
              const menu = document.querySelector(
                '.notes-mobile-scope__menu'
              );
              const active = menu && menu.querySelector('.is-active');
              if (!active) return false;
              const menuBox = menu.getBoundingClientRect();
              const activeBox = active.getBoundingClientRect();
              return activeBox.top >= menuBox.top - 1 &&
                activeBox.bottom <= menuBox.bottom + 1;
            }"""
        )
        scope_layout = picker.locator(
            ".notes-mobile-scope__menu"
        ).evaluate(
            """menu => {
              const menuBox = menu.getBoundingClientRect();
              const activeBox = menu.querySelector(
                '.is-active'
              ).getBoundingClientRect();
              return {
                menuTop: menuBox.top,
                menuBottom: menuBox.bottom,
                activeTop: activeBox.top,
                activeBottom: activeBox.bottom,
                activeHeight: activeBox.height,
              };
            }"""
        )
        self.assertGreaterEqual(
            scope_layout["activeTop"],
            scope_layout["menuTop"] - 1,
        )
        self.assertLessEqual(
            scope_layout["activeBottom"],
            scope_layout["menuBottom"] + 1,
        )
        self.assertGreaterEqual(scope_layout["activeHeight"], 48)
        self.assert_no_horizontal_overflow()

    def test_mobile_oral_audio_controls_are_circular_and_operable(self):
        oral_test = factories.make_comprehension_test(
            question_count=1,
            mode=ComprehensionMode.ORALE,
        )
        self.page.add_init_script(
            """
            class FakeSpeechSynthesisUtterance {
              constructor(text) {
                this.text = text;
              }
            }
            const fakeSpeechSynthesis = {
              speaking: false,
              pending: false,
              paused: false,
              getVoices() {
                return [{
                  name: 'Amélie',
                  voiceURI: 'test-fr',
                  lang: 'fr-FR',
                  localService: true,
                  default: true,
                }];
              },
              addEventListener() {},
              speak(utterance) {
                if (this.failNext) {
                  this.failNext = false;
                  throw new Error("Speech unavailable");
                }
                this.lastUtterance = utterance;
                this.speaking = true;
              },
              cancel() {
                this.speaking = false;
                this.pending = false;
                this.paused = false;
              },
              resume() {
                this.paused = false;
              },
            };
            Object.defineProperty(window, 'speechSynthesis', {
              configurable: true,
              value: fakeSpeechSynthesis,
            });
            Object.defineProperty(window, 'SpeechSynthesisUtterance', {
              configurable: true,
              value: FakeSpeechSynthesisUtterance,
            });
            """
        )
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.goto(
            self.live_server_url
            + reverse(
                "study:comprehension_oral_question_study",
                args=[oral_test.slug, 1],
            )
        )

        dialogue = self.page.locator(
            '[data-eo3-toggle][data-co-audio-target="dialogue"]'
        )
        dialogue.wait_for()
        dialogue.dispatch_event(
            "pointerdown",
            {
                "pointerId": 51,
                "pointerType": "pen",
                "isPrimary": True,
                "button": 0,
            },
        )
        dialogue.dispatch_event(
            "pointerup",
            {
                "pointerId": 51,
                "pointerType": "pen",
                "isPrimary": True,
                "button": 0,
            },
        )
        expect(self.page.locator("[data-co-audio-target]")).to_have_count(1)
        name = "Écouter le dialogue puis la question en français"
        expect(dialogue).to_have_accessible_name(name)
        expect(dialogue).to_have_attribute("title", name)
        expect(dialogue).to_have_text("")
        self.assertGreaterEqual(dialogue.bounding_box()["width"], 48)
        self.assertGreaterEqual(dialogue.bounding_box()["height"], 48)
        stop = self.page.get_by_role("button", name="Arrêter la lecture", exact=True)
        stop_metrics = stop.evaluate(
            """element => {
              const style = getComputedStyle(element);
              return {
                width: parseFloat(style.width),
                height: parseFloat(style.height),
                radius: style.borderTopLeftRadius,
              };
            }"""
        )
        self.assertGreaterEqual(stop_metrics["width"], 48)
        self.assertAlmostEqual(
            stop_metrics["width"],
            stop_metrics["height"],
            delta=0.5,
        )
        self.assertEqual(stop_metrics["radius"], "50%")
        player = self.page.locator("[data-co-audio-reader]")
        speed = player.locator("[data-eo3-speed-toggle]")
        self.assertGreaterEqual(speed.bounding_box()["height"], 48)
        speed.click()
        menu = player.get_by_role("menu")
        expect(menu).to_be_visible()
        bounds = menu.bounding_box()
        self.assertGreaterEqual(bounds["x"], 0)
        self.assertLessEqual(bounds["x"] + bounds["width"], 320)
        self.assertGreaterEqual(bounds["y"], 0)
        self.assertLessEqual(bounds["y"] + bounds["height"], 568)
        self.page.keyboard.press("Escape")
        expect(speed).to_be_focused()

        self.assertTrue(dialogue.is_enabled())
        self.assertFalse(stop.is_enabled())
        self.page.evaluate("speechSynthesis.failNext = true")
        dialogue.click()
        expect(dialogue).to_have_attribute("aria-pressed", "false")
        expect(stop).to_be_disabled()
        expect(player.get_by_role("status")).to_be_visible()
        expect(player.get_by_role("status")).to_have_text(
            "Lecture indisponible. Vérifiez la voix de l’appareil."
        )
        dialogue.click()
        self.assertEqual(dialogue.get_attribute("aria-pressed"), "true")
        self.assertTrue(stop.is_enabled())
        stop.click()
        self.assertEqual(dialogue.get_attribute("aria-pressed"), "false")
        self.assertFalse(stop.is_enabled())
        self.assert_no_horizontal_overflow()

    def test_written_expression_sections_and_notes_tabs_are_centered(self):
        Command()._import_sections(load_sections())
        self.page.set_viewport_size({"width": 1200, "height": 800})

        self.page.goto(self.live_server_url + reverse("study:expression"))
        self.page.locator(
            ".home-destination--ee",
            has_text="Écrite",
        ).click()
        self.page.locator("h1", has_text="Expression écrite").wait_for()
        expect(self.page.locator(".home-destination--soon")).to_have_count(0)
        expect(self.page.locator("a[data-expression-task]")).to_have_count(3)
        self.assert_no_horizontal_overflow()

        Annotation.objects.create(user=self.user, task=self.task, kind=AnnotationKind.NOTE,
                                  title="Une note", body="A note", study_later=True)
        self.page.goto(
            self.live_server_url + reverse("study:notes_overview")
        )
        tabs_box = self.page.locator(".notes-tabs").bounding_box()
        main_box = self.page.locator("#main").bounding_box()
        self.assertAlmostEqual(
            tabs_box["x"] + tabs_box["width"] / 2,
            main_box["x"] + main_box["width"] / 2,
            delta=1,
        )
        self.assertLess(tabs_box["width"], 280)
        for selector in (".notes-recall", ".notes-view-controls .collection-view-toggle"):
            box = self.page.locator(selector).bounding_box()
            self.assertAlmostEqual(box["y"] + box["height"] / 2,
                                   tabs_box["y"] + tabs_box["height"] / 2, delta=1)
        actions = self.page.locator(".notes-toolbar__actions .btn:visible")
        self.assertLessEqual(actions.first.bounding_box()["height"], 34)
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.assertGreaterEqual(actions.first.bounding_box()["height"], 44)
        self.assert_no_horizontal_overflow()

    def test_text_and_icon_controls_have_distinct_shapes(self):
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.NOTE,
            body="Note utilisée pour vérifier les contrôles mobiles.",
        )
        Annotation.objects.create(
            user=self.user,
            task=self.task,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Passage utilisé pour vérifier les contrôles mobiles.",
            source_path="/",
            start_offset=0,
            end_offset=53,
        )
        self.page.set_viewport_size({"width": 1200, "height": 800})
        self.page.goto(
            self.live_server_url + reverse("study:notes_overview")
        )

        compose_metrics = self.page.get_by_role(
            "button", name="Nouvelle note"
        ).evaluate(
            """element => {
              const style = getComputedStyle(element);
              return {
                height: parseFloat(style.height),
                radius: parseFloat(style.borderTopLeftRadius),
              };
            }"""
        )
        self.assertGreaterEqual(
            compose_metrics["radius"], compose_metrics["height"] / 2 - 1
        )

        search_metrics = self.page.locator(".search-form .btn--icon").evaluate(
            """element => {
              const style = getComputedStyle(element);
              return {
                width: parseFloat(style.width),
                height: parseFloat(style.height),
                radius: style.borderTopLeftRadius,
                color: style.color,
                iconColor: getComputedStyle(
                  element.querySelector('.btn__icon')
                ).color,
              };
            }"""
        )
        self.assertAlmostEqual(
            search_metrics["width"], search_metrics["height"], delta=0.5
        )
        self.assertEqual(search_metrics["radius"], "50%")
        self.assertNotEqual(
            search_metrics["iconColor"], search_metrics["color"]
        )

        tab_metrics = self.page.locator(".notes-tab").first.evaluate(
            """element => {
              const style = getComputedStyle(element);
              return {
                height: parseFloat(style.height),
                radius: parseFloat(style.borderTopLeftRadius),
              };
            }"""
        )
        self.assertGreaterEqual(
            tab_metrics["radius"], tab_metrics["height"] / 2 - 1
        )

        self.page.set_viewport_size({"width": 320, "height": 568})
        search_input_box = self.page.locator(
            ".notes-toolbar .search-form__input"
        ).bounding_box()
        search_button = self.page.locator(
            ".notes-toolbar .search-form .btn--icon"
        )
        search_button_box = search_button.bounding_box()
        self.assertGreaterEqual(search_input_box["width"], 200)
        self.assertLess(search_input_box["x"], search_button_box["x"])
        self.assertAlmostEqual(
            search_input_box["y"] + search_input_box["height"] / 2,
            search_button_box["y"] + search_button_box["height"] / 2,
            delta=1,
        )
        self.assertAlmostEqual(
            search_button_box["width"], search_button_box["height"], delta=0.5
        )
        self.assertEqual(
            search_button.evaluate(
                "element => getComputedStyle(element).borderTopLeftRadius"
            ),
            "50%",
        )

        action_boxes = self.page.locator(
            ".notes-toolbar__actions .btn:visible"
        ).evaluate_all(
            """elements => elements.map(element => {
              const rect = element.getBoundingClientRect();
              return {
                y: rect.y,
                width: rect.width,
                height: rect.height,
              };
            })"""
        )
        self.assertEqual(len(action_boxes), 2)
        self.assertAlmostEqual(action_boxes[0]["y"], action_boxes[1]["y"], delta=1)
        self.assertAlmostEqual(
            action_boxes[0]["width"], action_boxes[1]["width"], delta=1
        )
        status_boxes = self.page.locator(
            ".notes-status-filter"
        ).evaluate_all(
            """elements => elements.map(element => {
              const rect = element.getBoundingClientRect();
              return {width: rect.width, height: rect.height};
            })"""
        )
        self.assertEqual(len(status_boxes), 4)
        self.assertTrue(
            all(
                box["width"] >= 120 and box["height"] >= 44
                for box in status_boxes
            )
        )

        tabs_box = self.page.locator(".notes-tabs").bounding_box()
        view_toolbar_box = self.page.locator(
            ".notes-view-controls > .collection-view-toolbar"
        ).bounding_box()
        self.assertAlmostEqual(
            tabs_box["y"] + tabs_box["height"] / 2,
            view_toolbar_box["y"] + view_toolbar_box["height"] / 2,
            delta=1,
        )
        view_button_metrics = self.page.locator(
            ".notes-view-controls .collection-view-toggle button"
        ).evaluate_all(
            """elements => elements.map(element => {
              const style = getComputedStyle(element);
              return {
                width: parseFloat(style.width),
                height: parseFloat(style.height),
                radius: style.borderTopLeftRadius,
              };
            })"""
        )
        self.assertEqual(len(view_button_metrics), 2)
        self.assertTrue(
            all(
                abs(item["width"] - item["height"]) <= 0.5
                and item["radius"] == "50%"
                for item in view_button_metrics
            )
        )
        self.assert_no_horizontal_overflow()

        self.page.goto(
            self.live_server_url
            + reverse("study:notes_overview")
            + "?tab=highlights"
        )
        self.assertEqual(
            self.page.locator("#highlights-tab").get_attribute(
                "aria-selected"
            ),
            "true",
        )
        highlight_action = self.page.locator(
            ".notes-toolbar__actions--highlights .btn:visible"
        )
        self.assertEqual(highlight_action.count(), 1)
        self.assertGreaterEqual(highlight_action.bounding_box()["width"], 280)
        self.assertGreaterEqual(
            self.page.locator(
                ".notes-toolbar .search-form__input"
            ).bounding_box()["width"],
            200,
        )
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 1200, "height": 800})
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        # Deck controls are the shared rounded rectangles of the Notes
        # standard: same height and radius, and clearly not icon circles.
        reveal = self.page.locator("#reveal")
        control_metrics = self.page.locator(
            "#previous-card, #reveal"
        ).evaluate_all(
            """elements => elements.map(element => {
              const style = getComputedStyle(element);
              return {
                height: parseFloat(style.height),
                radius: parseFloat(style.borderTopLeftRadius),
              };
            })"""
        )
        self.assertEqual(len(control_metrics), 2)
        self.assertEqual(
            len({metrics["radius"] for metrics in control_metrics}), 1
        )
        self.assertEqual(
            len({metrics["height"] for metrics in control_metrics}), 1
        )
        for metrics in control_metrics:
            self.assertGreaterEqual(metrics["radius"], 10)
            self.assertLess(metrics["radius"], metrics["height"] / 2 - 1)
        reveal.click()
        grade_metrics = self.page.locator(".grade").first.evaluate(
            """element => {
              const style = getComputedStyle(element);
              return {
                height: parseFloat(style.height),
                radius: parseFloat(style.borderTopLeftRadius),
              };
            }"""
        )
        self.assertEqual(grade_metrics["radius"], control_metrics[0]["radius"])
        self.assertEqual(grade_metrics["height"], control_metrics[0]["height"])

        self.page.set_viewport_size({"width": 320, "height": 568})
        toggle = self.page.get_by_role("button", name="Ouvrir le menu")
        toggle_metrics = toggle.evaluate(
            """element => {
              const style = getComputedStyle(element);
              return {
                width: parseFloat(style.width),
                height: parseFloat(style.height),
                radius: style.borderTopLeftRadius,
              };
            }"""
        )
        self.assertAlmostEqual(
            toggle_metrics["width"], toggle_metrics["height"], delta=0.5
        )
        self.assertEqual(toggle_metrics["radius"], "50%")
        self.assert_no_horizontal_overflow()

    def test_stats_dashboard_stays_balanced_on_desktop_and_mobile(self):
        self.page.set_viewport_size({"width": 1110, "height": 700})
        self.page.goto(self.live_server_url + reverse("study:stats"))

        grid_box = self.page.locator(".stats-kpis").bounding_box()
        tiles = self.page.locator(".stats-kpi")
        self.assertEqual(tiles.count(), 3)
        last_tile_box = tiles.last.bounding_box()
        self.assertAlmostEqual(
            last_tile_box["x"] + last_tile_box["width"],
            grid_box["x"] + grid_box["width"],
            delta=1,
        )
        chart_panels = self.page.locator(".stats-chart-grid .stats-panel")
        self.assertEqual(chart_panels.count(), 2)
        self.assertAlmostEqual(
            chart_panels.first.bounding_box()["y"],
            chart_panels.last.bounding_box()["y"],
            delta=1,
        )
        self.assertEqual(
            self.page.locator(".stats-theme").first.evaluate(
                "row => getComputedStyle(row, '::before').content"
            ),
            "none",
        )
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 320, "height": 568})
        self.assertEqual(
            self.page.locator(".stats-kpis").evaluate(
                "grid => getComputedStyle(grid).gridTemplateColumns.split(' ').length"
            ),
            1,
        )
        self.assertLessEqual(
            self.page.locator(".stats-hero").evaluate(
                "hero => hero.scrollWidth"
            ),
            self.page.locator(".stats-hero").evaluate(
                "hero => hero.clientWidth"
            ),
        )
        self.assert_no_horizontal_overflow()

    def test_comprehension_matches_the_expression_hub_layout(self):
        Command()._import_sections(load_sections())
        factories.make_comprehension_test(mode="orale")
        links = self.page.locator(".area-section .home-destinations > a.home-destination")

        def layout(route):
            self.page.goto(self.live_server_url + reverse(route))
            expect(links).to_have_count(2)
            self.assert_no_horizontal_overflow()
            return links.evaluate_all("""links => links.map(link => {
                const style = getComputedStyle(link);
                return [link.offsetLeft, link.offsetWidth, style.minHeight, style.padding];
            })""")

        for width in (320, 1280):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 800})
                self.assertEqual(layout("study:expression"), layout("study:comprehension_hub"))
                expect(links.locator("strong")).to_have_text(["Écrite", "Orale"])
                expect(links.locator(".home-destination__icon svg")).to_have_count(2)
                expect(links.locator(".home-destination__arrow")).to_have_count(2)
                icons = links.locator(".home-destination__icon")
                expect(icons.last).not_to_have_css("color", icons.first.evaluate("icon => getComputedStyle(icon).color"))

        links.last.focus()
        self.page.keyboard.press("Enter")
        expect(self.page).to_have_url(self.live_server_url + reverse("study:comprehension_oral_overview"))

    def test_mobile_comprehension_quiz_correction_and_results(self):
        self.disable_service_worker()
        test = factories.make_comprehension_test(question_count=2)
        self.page.set_viewport_size({"width": 320, "height": 568})

        self.page.goto(self.live_server_url + reverse("study:dashboard"))
        self.page.get_by_role("button", name="Ouvrir le menu").click()
        self.page.get_by_role(
            "link",
            name="Compréhension",
            exact=True,
        ).click()
        self.page.get_by_role(
            "heading",
            name="Compréhension",
            exact=True,
        ).wait_for()
        self.assert_no_horizontal_overflow()

        self.page.locator(
            ".home-destination--ce",
            has_text="Écrite",
        ).click()
        self.page.get_by_role(
            "heading",
            name="Compréhension écrite",
            exact=True,
        ).wait_for()
        batches = self.page.locator("[data-comprehension-batch-group]")
        self.assertEqual(batches.count(), 1)
        self.assert_no_horizontal_overflow()

        first_batch = batches.first
        if not first_batch.evaluate("element => element.open"):
            first_batch.locator(":scope > summary").click()
        expect(first_batch.locator(".ce-group-test-row").first).to_be_visible()
        self.assertEqual(first_batch.locator(".ce-group-test-row").count(), 5)
        row_checkbox = first_batch.locator(
            "[data-comprehension-completion-form] button"
        ).first
        self.assertEqual(row_checkbox.get_attribute("aria-checked"), "false")
        checkbox_metrics = row_checkbox.evaluate(
            """element => {
              const style = getComputedStyle(element);
              return {
                width: parseFloat(style.width),
                height: parseFloat(style.height),
                radius: style.borderTopLeftRadius,
              };
            }"""
        )
        self.assertAlmostEqual(
            checkbox_metrics["width"],
            checkbox_metrics["height"],
            delta=0.5,
        )
        radius = checkbox_metrics["radius"]
        self.assertTrue(
            radius == "50%"
            or float(radius.removesuffix("px")) >= checkbox_metrics["width"] / 2,
            radius,
        )
        row_checkbox.click()
        self.page.wait_for_load_state("networkidle")
        first_batch = self.page.locator(
            "[data-comprehension-batch-group]"
        ).first
        if not first_batch.evaluate("element => element.open"):
            first_batch.locator(":scope > summary").click()
        row_checkbox = first_batch.locator(
            "[data-comprehension-completion-form] button"
        ).first
        self.assertEqual(row_checkbox.get_attribute("aria-checked"), "true")
        self.assert_no_horizontal_overflow()

        self.assert_opens_in_current_tab(
            self.page.get_by_role("link", name="Découvrir le test").click,
            reverse("study:comprehension_test", args=[test.slug]),
        )
        self.disable_service_worker()
        self.page.get_by_role("heading", name=test.title).wait_for()
        detail_checkbox = self.page.locator(
            "[data-comprehension-completion-form] button"
        )
        self.assertEqual(detail_checkbox.get_attribute("aria-checked"), "true")
        detail_checkbox.click()
        expect(detail_checkbox).to_have_attribute("aria-checked", "false")
        rows = self.page.locator(".co-index .co-track")
        expect(rows).to_have_count(2)
        expect(rows.get_by_role("checkbox", checked=False)).to_have_count(2)
        self.assert_no_horizontal_overflow()

        rows.first.get_by_role("link").click()
        expect(self.page.locator(".co-heading")).to_contain_text("Lecture libre")
        expect(self.page.locator(".ce-document")).to_contain_text("Passage français 1.")
        expect(self.page.locator(".co-feedback")).to_have_count(0)
        self.page.get_by_role("button", name="Voir la réponse").click()
        expect(self.page.locator(".co-verdict")).to_contain_text("Correct explanation 1.")
        self.assertFalse(test.attempts.exists())
        self.assert_no_horizontal_overflow()

        self.page.get_by_role("link", name=test.title, exact=True).click()
        self.page.get_by_role("button", name="Nouvelle pratique").click()
        expect(self.page.locator("h1")).to_have_text("Question 1")
        self.assertEqual(
            self.page.get_by_text("English passage 1.").count(),
            0,
        )
        self.assert_no_horizontal_overflow()
        question_buttons = self.page.locator(".co-map a")
        expect(question_buttons).to_have_text(["1", "2"])
        question_box = question_buttons.first.bounding_box()
        self.assertLessEqual(question_box["width"], 40)
        self.assertAlmostEqual(
            question_box["width"],
            question_box["height"],
            delta=1,
        )
        choice = self.page.locator("button.co-choice", has_text="Choix B français 1")
        self.assertGreaterEqual(choice.bounding_box()["height"], 44)
        choice.click()
        expect(self.page.locator(".co-choice.is-correct")).to_contain_text("Choix A français 1")
        expect(self.page.locator(".co-choice.is-wrong")).to_contain_text("Choix B français 1")
        explanation = self.page.locator(".co-verdict")
        expect(explanation).to_contain_text("Correct explanation 1.")
        self.assertGreaterEqual(
            explanation.locator("p").first.evaluate(
                "element => parseFloat(getComputedStyle(element).fontSize)"
            ),
            16,
        )
        expect(self.page.locator(".co-why")).to_contain_text("Pourquoi pas B ?")
        self.page.get_by_text("Traduction anglaise", exact=True).click()
        self.page.get_by_text("English passage 1.").wait_for()
        self.assert_no_horizontal_overflow()

        self.page.get_by_role("link", name="Question suivante").click()
        correct_choice = self.page.locator(
            ".co-choice",
            has_text="Choix A français 2",
        )
        correct_choice.focus()
        correct_choice.press("Enter")
        results = self.page.get_by_role("link", name="Voir mes résultats")
        expect(results.locator('[data-icon="eye"]')).to_be_visible()
        self.assert_no_horizontal_overflow()

        results.click()
        self.page.get_by_role("heading", name="Correction détaillée").wait_for()
        self.page.get_by_text("Tentative terminée").wait_for()
        expect(self.page.get_by_role("link", name="Retour aux tests")).to_have_attribute(
            "href", reverse("study:comprehension_overview"),
        )
        results_checkbox = self.page.locator(
            "[data-comprehension-completion-form] button"
        )
        self.assertEqual(results_checkbox.get_attribute("aria-checked"), "false")
        results_checkbox.click()
        self.page.get_by_text("Terminé", exact=True).wait_for()
        self.assertEqual(results_checkbox.get_attribute("aria-checked"), "true")
        self.assertEqual(self.page.locator(".ce-review-item").count(), 2)
        map_cells = self.page.locator(".ce-results-map__grid a").evaluate_all(
            """
            cells => cells.map(cell => {
              const box = cell.getBoundingClientRect();
              return { width: box.width, height: box.height, radius: getComputedStyle(cell).borderRadius };
            })
            """
        )
        self.assertTrue(map_cells)
        self.assertTrue(all(cell["radius"] == "50%" for cell in map_cells))
        self.assertLessEqual(max(cell["width"] for cell in map_cells), 44)
        self.assertTrue(
            all(abs(cell["width"] - cell["height"]) <= 1 for cell in map_cells)
        )
        summary_heights = self.page.locator(
            ".ce-review-item > summary"
        ).evaluate_all(
            "summaries => summaries.map(item => item.getBoundingClientRect().height)"
        )
        self.assertLessEqual(max(summary_heights), 96)
        self.assert_no_horizontal_overflow()

        retry = self.page.get_by_role("button", name="Entraînement ciblé")
        restart = self.page.get_by_role("button", name="Refaire le test")
        box = retry.bounding_box()
        self.assertLessEqual(box["y"] + box["height"], restart.bounding_box()["y"])
        retry.click()
        expect(self.page.locator("h1")).to_have_text("Question 1")
        expect(self.page.locator(".co-heading")).to_contain_text("À revoir · 1 sur 1")

    def test_comprehension_batches_use_nested_tables_for_written_tests(self):
        self.disable_service_worker()
        Command()._import_comprehension_tests([reading_test()])
        self.page.set_viewport_size({"width": 1292, "height": 844})

        self.page.goto(self.live_server_url + reverse("study:comprehension_overview"))
        self.page.get_by_role("button", name="Tableau", exact=True).click()
        batches = self.page.locator("[data-comprehension-batch-group]")
        self.assertEqual(batches.count(), 1)
        self.assertTrue(batches.evaluate_all(
            "groups => groups.every(group => !group.open)"
        ))

        first_batch = batches.first
        first_row = first_batch.locator(".ce-group-test-row").first
        expect(first_row).not_to_be_visible()
        first_batch.locator(":scope > summary").click()
        expect(first_row).to_be_visible()
        expect(first_batch.locator(".collection-table-header--tests")).to_be_visible()
        self.assertEqual(first_batch.locator(".ce-group-test-row").count(), 5)
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 390, "height": 844})
        expect(first_row).to_be_visible()
        expect(first_batch.locator(".collection-table-header--tests")).not_to_be_visible()
        self.assert_no_horizontal_overflow()

        first_row.get_by_role("button", name="À refaire").click()
        expect(self.page.locator('[data-question-study-mode-count="ecrite"]').first).to_have_text("1")
        first_row.get_by_role("link", name="Quick review").click()
        self.page.get_by_role("link", name="39 · Library hours").click()
        self.page.get_by_role("button", name="Voir la réponse").click()
        self.page.get_by_text("Vocabulaire et expressions", exact=True).click()
        expect(self.page.get_by_role("cell", name="at noon", exact=True)).to_be_visible()
        self.assert_no_horizontal_overflow()
        self.assertFalse(ComprehensionTest.objects.get().attempts.exists())

    def test_reading_card_reveals_its_evidence_in_place(self):
        test = next(t for t in content.load_comprehension_tests() if t.slug == "ce-test-1")
        Command()._import_comprehension_tests([test])
        self.page.goto(self.live_server_url + reverse("study:comprehension_test", args=[test.slug]))
        expect(self.page.locator(".co-index")).to_have_count(2)
        expect(self.page.locator(".co-track")).to_have_count(39)
        self.page.get_by_role("button", name="Nouvelle pratique").click()
        card = self.page.locator(".ce-reading-card")
        expect(card).to_contain_text("Faites connaissance")
        expect(card.locator("img, mark")).to_have_count(0)
        passage = card.inner_text()
        expect(self.page.locator(".ce-document button")).to_have_count(0)
        choice = self.page.locator(".co-choice").first
        expect(card).to_have_css("background-color", choice.evaluate("el => getComputedStyle(el).backgroundColor"))
        expect(self.page.locator(".ce-document")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        self.assertEqual(self.page.locator(".ce-document > p").bounding_box()["x"], choice.bounding_box()["x"])
        size = card.evaluate("el => getComputedStyle(el).fontSize")
        card.tap()
        expect(card).to_have_css("font-size", size)
        self.assertEqual(self.context.pages, [self.page])
        expect(self.page.locator("[data-co-audio-reader], #co-transcript")).to_have_count(0)
        phrase = "Faites connaissance"
        start = card.text_content().index(phrase)
        self.select_prompt(target=card, start=start, end=start + len(phrase))
        self.page.locator("[data-highlight-selection]").tap()
        expect(card.locator(".user-highlight")).to_have_text(phrase)
        self.page.get_by_role("button", name="Voir la réponse").click()
        expect(card.locator("mark:not(.user-highlight)")).to_have_text([
            "Faites connaissance avec des gens du monde entier",
        ])
        expect(card.locator("mark .user-highlight")).to_have_text(phrase)
        self.assertEqual(card.inner_text(), passage)
        expect(self.page.locator(".co-verdict p em")).to_have_text(
            "“Faites connaissance avec des gens du monde entier”"
        )
        expect(self.page.locator(".co-verdict p strong")).to_have_text("meet people from other countries")
        for width in (1280, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assertTrue(card.evaluate("el => el.scrollWidth <= el.clientWidth"))
            self.assert_no_horizontal_overflow()
        self.page.get_by_role("link", name="Retour au test").click()
        self.page.locator(".co-cover").get_by_role("button", name="Continuer").click()
        expect(self.page.locator("h1")).to_have_text("Question 2")
        self.assertEqual(self.user.comprehension_attempts.get().answered_count, 1)

    def test_reading_header_resumes_the_last_paused_practice_but_not_reset_history(self):
        test = factories.make_comprehension_test()
        for count in (1, 2):
            latest = factories.make_comprehension_attempt(
                user=self.user, test=test, answered_questions=count, status=ComprehensionAttemptStatus.ABANDONED,
            )
        factories.make_comprehension_attempt(
            user=self.user, test=test, answered_questions=3, status=ComprehensionAttemptStatus.COMPLETED,
        )
        detail = self.live_server_url + reverse("study:comprehension_test", args=[test.slug])
        self.page.goto(detail)
        cover = self.page.locator(".co-cover")
        cover.get_by_role("button", name="Continuer").click()
        expect(self.page).to_have_url(self.live_server_url + reverse(
            "study:comprehension_question", args=[test.slug, latest.pk, 3],
        ))
        self.page.goto(self.live_server_url + reverse("study:comprehension_overview"))
        batch = self.page.locator("[data-comprehension-batch-group]").first
        batch.locator(":scope > summary").click()
        batch.get_by_role("button", name="Remettre ce test à commencer").click()
        batch.get_by_role("link", name="Découvrir le test").click()
        expect(cover.get_by_role("button", name="Nouvelle pratique")).to_be_visible()

    def test_reading_simulation_keeps_one_clock_and_saves_the_current_answer_at_zero(self):
        fixture = next(t for t in content.load_comprehension_tests() if t.slug == "ce-test-1")
        Command()._import_comprehension_tests([fixture])
        test = ComprehensionTest.objects.get(slug=fixture.slug)
        self.page.goto(self.live_server_url + reverse("study:comprehension_test", args=[test.slug]))
        self.page.locator(".co-cover").get_by_role("link", name="Simulation").click()
        self.page.get_by_role("button", name="Démarrer la simulation").click()
        timer = self.page.get_by_role("timer")
        expect(timer).to_have_count(1)
        expect(timer).to_have_text(re.compile(r"60:00|59:5\d"))
        expect(self.page.locator(".ce-reading-card")).to_contain_text("Faites connaissance")
        expect(self.page.locator(".ce-reading-card mark, .co-feedback, [data-co-audio-reader]")).to_have_count(0)
        for width in (1280, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
        test.attempts.update(started_at=timezone.now() - timedelta(minutes=10))
        self.page.get_by_role("radio").first.check()
        self.page.get_by_role("button", name="Suivante").click()
        expect(self.page.locator("h1")).to_have_text("Question 2")
        expect(timer).to_have_text(re.compile(r"50:00|49:5\d"))
        self.page.locator(".co-map").get_by_role("button", name="Question 1, terminée").click()
        expect(self.page.get_by_role("radio").first).to_be_checked()
        expect(timer).to_have_text(re.compile(r"50:00|49:5\d"))
        self.page.get_by_role("radio").last.check()
        self.page.get_by_role("button", name="Suivante").click()
        expect(self.page.locator("h1")).to_have_text("Question 2")
        self.page.locator(".co-map").get_by_role("button", name="Question 1, terminée").click()
        expect(self.page.get_by_role("radio").last).to_be_checked()
        test.attempts.update(started_at=timezone.now() - timedelta(minutes=59, seconds=57))
        self.page.locator(".co-map").get_by_role("button", name="Question 39").click()
        expect(self.page.locator("h1")).to_have_text("Question 39")
        self.page.get_by_role("radio").last.check()
        expect(timer).to_be_in_viewport()
        expect(self.page.get_by_role("progressbar")).to_have_attribute("value", "2")
        expect(self.page.locator(".ce-results-hero")).to_contain_text("36/699 pts")
        expect(self.page.locator(".ce-results-hero")).to_contain_text("37 sans réponse")
        self.page.locator("#question-1 > summary").click()
        expect(self.page.locator("#question-1 .ce-reading-card mark")).to_have_text([
            "Faites connaissance avec des gens du monde entier",
        ])
        expect(self.page.locator("#question-18 .ce-reading-card mark")).to_have_text([
            "ils parlent plus de leurs activités avec leurs parents",
        ])
        expect(self.page.locator("#question-1 .ce-document button")).to_have_count(0)
        self.assert_no_horizontal_overflow()

    def test_listening_quiz_hides_topics_and_reveals_on_choice_or_request(self):
        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([test])
        self.page.set_viewport_size({"width": 1280, "height": 844})
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_overview"))
        expect(self.page.locator("html")).to_have_attribute("data-collection-view-mode", "table")
        batch = self.page.locator("[data-comprehension-batch-group]").first
        batch.locator(":scope > summary").click()
        expect(batch.locator(".ce-group-test-row")).to_have_count(5)
        expect(batch.locator(".collection-table-header--tests")).to_be_visible()
        batch.get_by_role("link", name="Découvrir le test").click()
        expect(self.page.locator(".co-track")).to_have_count(39)
        test_width = self.page.locator(".co-cover").bounding_box()["width"]
        self.assertNotIn("Le français, une langue vivante", self.page.content())
        self.assert_no_horizontal_overflow()
        self.page.get_by_role("button", name="Nouvelle pratique").click()
        expect(self.page.locator("h1")).to_have_text("Question 1")
        # Older attempts saved the questions in notebook order, Q39 to Q1.
        attempt = self.user.comprehension_attempts.get()
        attempt.content_snapshot["questions"].reverse()
        attempt.save(update_fields=["content_snapshot"])
        self.page.get_by_role("link", name="Question 26", exact=True).click()
        expect(self.page.locator("h1")).to_have_text("Question 26")
        title = "Q26 — Le français, une langue vivante"
        self.assertNotIn(title, self.page.content())
        self.assertNotIn("Étienne", self.page.locator("main").inner_text())
        preview = self.page.get_by_role("button", name="Voir la transcription")
        expect(preview).to_be_visible()
        navigator = self.page.get_by_role("navigation", name="Accès direct aux questions")
        expect(navigator.get_by_role("link", name="Question 26", exact=True)).to_have_attribute("aria-current", "step")
        links = navigator.locator(".co-map a")
        expect(links).to_have_text([str(number) for number in range(1, 40)])
        question_width = navigator.bounding_box()["width"]
        self.assertLess(question_width, test_width)
        breadcrumb = self.page.get_by_role("navigation", name="Fil d’Ariane")
        heading = self.page.locator(".co-sheet .co-heading")
        player = self.page.locator("[data-eo3-player]")
        choice_list = self.page.locator(".co-choices")
        for width in (1280, 1024, 414, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            positions = links.evaluate_all("links => links.map(link => [link.offsetTop, link.offsetLeft])")
            self.assertEqual(positions, sorted(positions), width)
            if width >= 1024:
                self.assertEqual(sum(top == positions[0][0] for top, _ in positions), 20)
            layout = navigator.bounding_box()
            for section in (breadcrumb, heading, player, choice_list):
                box = section.bounding_box()
                self.assertAlmostEqual(box["x"], layout["x"], delta=1)
                self.assertAlmostEqual(box["width"], layout["width"], delta=1)
            self.assertLessEqual(layout["y"] + layout["height"], player.bounding_box()["y"])
            self.assertLessEqual(layout["height"], 140)
            self.assertLessEqual(player.bounding_box()["height"], 75)
            self.assert_no_horizontal_overflow()
        self.page.evaluate("window.listeningQuestion = true")
        preview.click()
        opened = self.page.locator(".co-notebook details[open]")
        transcript = self.page.get_by_text("Transcription et traduction", exact=True)
        expect(transcript).to_be_visible()
        expect(self.page.locator(".co-notebook details")).to_have_count(1)
        expect(opened.get_by_role("heading")).to_have_text(["Transcription française", "Traduction anglaise"])
        expect(self.page.locator(".co-feedback")).to_have_count(0)
        expect(navigator.get_by_role("progressbar")).to_have_attribute("value", "0")
        self.assertFalse(attempt.answers.exists())
        self.assert_no_horizontal_overflow()
        transcript.click()
        expect(preview).to_be_focused()
        preview.click()
        expect(transcript).to_be_visible()
        self.page.locator("button.co-choice").nth(1).click()
        expect(self.page.locator("h1")).to_have_text(title)
        self.assertTrue(self.page.evaluate("window.listeningQuestion === true"))
        expect(self.page.locator(".co-choice.is-wrong .co-letter")).to_have_text("B")
        expect(self.page.locator(".co-choice.is-correct .co-letter")).to_have_text("C")
        expect(navigator.get_by_role("progressbar")).to_have_attribute("value", "1")
        expect(self.page.locator(".co-why")).to_contain_text("Pourquoi pas B ?")
        expect(opened).to_have_count(0)
        transcript.click()
        expect(opened.get_by_role("heading")).to_have_text(["Transcription française", "Traduction anglaise"])
        expect(opened.get_by_text("Journaliste :", exact=True)).to_be_visible()
        expect(opened.get_by_text("Interviewer:", exact=True)).to_be_visible()
        transcript.click()
        expect(opened).to_have_count(0)
        self.page.get_by_text("Autres choix et indices décisifs", exact=True).click()
        expect(opened.get_by_role("heading")).to_have_text(["Les autres choix", "Indices décisifs"])
        expect(opened.locator('div[lang="en"] > p > strong:first-child')).to_have_text(["A.", "D."])
        expect(opened).to_contain_text("il évolue vite")
        self.page.set_viewport_size({"width": 320, "height": 720})
        self.page.get_by_text("Vocabulaire et expressions", exact=True).click()
        expect(self.page.locator(".co-notebook table").first).to_be_visible()
        self.assert_no_horizontal_overflow()
        self.page.get_by_role("link", name="Question suivante : Q27").click()
        expect(self.page.locator("h1")).to_have_text("Question 27")
        self.assertNotIn("Des cheveux contre la pollution marine", self.page.content())
        self.page.get_by_role("button", name="Voir la réponse").click()
        expect(self.page.locator("h1")).to_have_text("Q27 — Des cheveux contre la pollution marine")
        verdict = self.page.get_by_role("status").filter(has_text="0 point")
        expect(verdict).to_be_visible()
        last_choice = self.page.locator(".co-feedback .co-choice").last.bounding_box()
        self.assertGreater(verdict.bounding_box()["y"], last_choice["y"] + last_choice["height"])
        self.assertAlmostEqual(verdict.bounding_box()["width"], last_choice["width"], delta=1)
        expect(self.page.locator("button.co-choice")).to_have_count(0)
        self.assert_no_horizontal_overflow()

        self.page.set_viewport_size({"width": 1280, "height": 844})
        notebook = self.page.locator(".co-notebook")
        for section in (navigator, heading, player, choice_list, verdict, notebook):
            self.assertAlmostEqual(section.bounding_box()["width"], question_width, delta=1)

        navigator.get_by_role("link", name="Question 1", exact=True).click()
        expect(self.page.locator("h1")).to_have_text("Question 1")
        picture = self.page.locator(".co-picture")
        expect(picture).to_be_visible()
        self.assertTrue(picture.evaluate("image => image.decode().then(() => image.naturalWidth > 0)"))
        choices = self.page.locator("button.co-choice")
        expect(choices).to_have_text(list("ABCD"))
        for width in (1280, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assertTrue(choices.evaluate_all("""buttons => buttons.every(button => {
                const badge = button.querySelector('.co-letter').getBoundingClientRect();
                const left = button.getBoundingClientRect().left + button.clientLeft
                    + parseFloat(getComputedStyle(button).paddingLeft);
                return Math.abs(badge.left - left) < 1;
            })"""), width)
            boxes = choices.evaluate_all("buttons => buttons.map(button => button.getBoundingClientRect())")
            for previous, current in zip(boxes, boxes[1:]):
                self.assertEqual(current["left"], previous["left"])
                self.assertGreaterEqual(current["top"], previous["bottom"])
        self.assertNotIn("anniversaire", self.page.locator("main").inner_text())
        expect(navigator.locator("[aria-current]")).to_be_in_viewport(ratio=0.99)
        self.assert_no_horizontal_overflow()
        self.page.get_by_role("button", name="C", exact=True).click()
        expect(self.page.locator("h1")).to_have_text("Q1 — Bon anniversaire, maman !")
        expect(self.page.locator(".co-choice.is-correct")).to_contain_text("Bon anniversaire, maman.")
        expect(navigator.locator("[aria-current]")).to_be_in_viewport(ratio=0.99)
        transcript.click()
        expect(opened.get_by_text("C. Happy birthday, Mum.", exact=True)).to_be_visible()
        self.assert_no_horizontal_overflow()

    def test_comprehension_test_arrows_cross_batches_without_switching_modes(self):
        navigation = self.page.get_by_role("navigation", name="Navigation entre les tests")
        for mode, route in (
            (ComprehensionMode.ECRITE, "study:comprehension_test"),
            (ComprehensionMode.ORALE, "study:comprehension_oral_test"),
        ):
            with self.subTest(mode=mode):
                tests = [factories.make_comprehension_test(mode=mode, number=n) for n in (35, 36)]
                first, last = [reverse(route, args=[test.slug]) for test in tests]
                self.page.set_viewport_size({"width": 1280, "height": 844})
                self.page.goto(self.live_server_url + first)
                expect(navigation).to_have_count(2)
                expect(navigation.locator('[rel="prev"]')).to_have_count(0)
                forward = navigation.first.get_by_role("link", name="Test suivant")
                self.assert_opens_in_current_tab(forward.click, last)
                expect(navigation.locator(".custom-select__value")).to_have_text(["Test 36"] * 2)
                expect(navigation.locator('[rel="next"]')).to_have_count(0)
                picker = navigation.first.get_by_role("button", name="Choisir un test")
                picker.click()
                menu = navigation.first.get_by_role("listbox")
                self.assertLess(menu.bounding_box()["width"], 2 * picker.bounding_box()["width"])
                self.page.keyboard.press("Escape")
                self.page.set_viewport_size({"width": 320, "height": 568})
                self.assert_no_horizontal_overflow()
                back = navigation.last.get_by_role("link", name="Test précédent")
                self.assert_opens_in_current_tab(back.tap, first)

    def test_listening_quick_review_switches_tests_from_both_navigation_rows(self):
        Command()._import_comprehension_tests([t for t in content.load_comprehension_tests() if t.mode == "orale"][:3])
        first, second, third = [reverse("study:listening_quick_review", args=[f"co-test-{n}"]) for n in (1, 2, 3)]
        self.page.goto(self.live_server_url + first)
        navigation = self.page.get_by_role("navigation", name="Navigation entre les tests")
        expect(navigation).to_have_count(2)
        for width, row in ((1280, navigation.first), (320, navigation.last)):
            self.page.set_viewport_size({"width": width, "height": 844})
            expect(navigation.locator(".custom-select__value")).to_have_text(["Test 1"] * 2)
            expect(navigation.locator('[rel="prev"]')).to_have_count(0)
            row.get_by_role("button", name="Choisir un test").click()
            options = row.get_by_role("option")
            expect(options).to_have_text(["Test 1", "Test 2", "Test 3"])
            expect(row.get_by_role("listbox")).to_be_in_viewport(ratio=0.99)
            self.assert_no_horizontal_overflow()
            self.assert_opens_in_current_tab(options.last.click, third)
            expect(navigation.locator(".custom-select__value")).to_have_text(["Test 3"] * 2)
            expect(navigation.locator('[rel="next"]')).to_have_count(0)
            self.assert_opens_in_current_tab(row.get_by_role("link", name="Test précédent").click, second)
            expect(navigation.locator(".custom-select__value")).to_have_text(["Test 2"] * 2)
            self.assert_opens_in_current_tab(row.get_by_role("link", name="Test précédent").click, first)

    def test_listening_batch_actions_keep_the_test_visible_and_reset_progress(self):
        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, question_count=39)
        factories.make_comprehension_attempt(user=self.user, test=test, answered_questions=2)
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_overview"))
        batch = self.page.locator("[data-comprehension-batch-group]").first
        row = batch.locator(".comprehension-progress-row")
        for mode in ("Cartes", "Tableau"):
            self.page.get_by_role("button", name=mode, exact=True).click()
            batch.locator(":scope > summary").click()
            expect(row.get_by_role("button", name="Pratique : Test 1 · Continuer à la question 3")).to_be_visible()
            expect(row.get_by_role("link", name="Simulation : Test 1")).to_be_visible()
            review = row.locator(".ce-group-test-row__modes").get_by_role("link", name="Quick review")
            expect(review).to_be_visible()
            expect(row.get_by_role("button", name="À refaire")).to_be_visible()
            for width in (1280, 768, 701, 540, 521, 450, 390, 320):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.assert_no_horizontal_overflow()
                box = review.bounding_box()
                actions = row.locator(".ce-group-test-row__actions button").first.bounding_box()
                self.assertLessEqual(box["x"] + box["width"], actions["x"], (mode, width))
                self.assertGreater(row.get_by_role("progressbar").bounding_box()["width"], 0, (mode, width))
                self.assertTrue(row.evaluate("""row => {
                    const controls = [...row.querySelectorAll('button, .icon-button, a.btn')];
                    return controls.every(control => {
                        const rect = control.getBoundingClientRect();
                        return control.contains(document.elementFromPoint(
                            rect.left + rect.width / 2, rect.top + rect.height / 2
                        ));
                    });
                }"""), (mode, width))
        row.get_by_role("checkbox").click()
        expect(batch.locator(".t1-theme__meta .progress-status")).to_have_text("1/1")
        expect(row.get_by_role("checkbox")).to_be_checked()
        row.get_by_role("button", name="Remettre ce test à commencer").click()
        expect(row.locator(".progress-status")).to_have_text("À commencer")
        expect(row.get_by_role("checkbox")).not_to_be_checked()
        expect(row.get_by_role("link", name="Découvrir le test")).to_be_visible()
        expect(batch.locator(".t1-theme__meta .progress-status")).to_have_text("0/1")

    def test_listening_modes_resume_practice_and_end_simulation_at_zero(self):
        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, question_count=39)
        factories.make_comprehension_attempt(user=self.user, test=test, answered_questions=2)
        url = self.live_server_url + reverse("study:comprehension_oral_group", args=[1])
        self.page.goto(url)
        modes = self.page.locator(".ce-group-test-row__modes").first
        modes.get_by_role("button", name="Pratique").click()
        expect(self.page.locator("h1")).to_have_text("Question 3")
        expect(self.page.get_by_role("timer")).to_have_count(0)
        self.page.goto(url)
        modes.get_by_role("link", name="Simulation").click()
        setup = self.live_server_url + reverse("study:listening_simulation", query={"test": test.slug})
        expect(self.page).to_have_url(setup)
        self.assertFalse(test.attempts.filter(is_simulation=True).exists())
        self.page.get_by_role("button", name="Démarrer la simulation").click()
        expect(self.page.locator("h1")).to_have_text("Question 1")
        timer = self.page.get_by_role("timer", name="Temps restant")
        expect(timer).to_have_text(re.compile(r"35:00|34:5\d"))
        self.page.goto(url)
        resume = modes.get_by_role("link", name="Reprendre la simulation")
        expect(resume.locator('[data-icon="play"]')).to_be_visible()
        resume.click()
        expect(self.page).to_have_url(setup)
        self.page.locator(".lv-saved time").click()
        expect(timer).to_be_visible()
        test.attempts.filter(is_simulation=True).update(started_at=timezone.now() - timedelta(minutes=34, seconds=58))
        self.page.reload()
        expect(self.page.locator(".ce-results-hero")).to_contain_text("Simulation terminée")
        expect(self.page.locator(".ce-results-hero")).to_contain_text("39 sans réponse")
        expect(self.page.locator(".ce-results-hero .home-destination").first).to_have_attribute(
            "href", reverse("study:listening_simulation"),
        )
        self.page.get_by_role("link", name="Refaire la simulation").click()
        expect(self.page).to_have_url(setup)
        expect(self.page.locator(".lv-saved li")).to_have_count(1)
        self.page.locator(".lv-saved").get_by_text("0/39").click()
        expect(self.page.locator(".ce-results-hero")).to_contain_text("39 sans réponse")

    @override_settings(
        **AUDIO_SETTINGS, FRENCH_AUDIO_ENABLED=True, FRENCH_AUDIO_GENERATION_ENABLED=True,
        FRENCH_AUDIO_CHARACTER_BUDGET=10000,
    )
    def test_listening_test_header_continues_the_current_practice_beside_simulation(self):
        fixture = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([fixture])
        test = ComprehensionTest.objects.get(slug=fixture.slug)
        attempt = factories.make_comprehension_attempt(user=self.user, test=test, answered_questions=2)
        self.page.set_viewport_size({"width": 1280, "height": 844})
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_test", args=[test.slug]))
        cover = self.page.locator(".co-cover")
        practice = cover.get_by_role("button", name="Continuer")
        simulation = cover.get_by_role("link", name="Simulation")
        expect(simulation).to_have_attribute("href", reverse("study:listening_simulation", query={"test": test.slug}))
        expect(cover.get_by_label("Recommencer l’entraînement")).to_have_count(0)
        expect(self.page.locator(".co-history-row")).to_contain_text("En cours · 2/39")
        self.assertLessEqual(cover.bounding_box()["height"], 110)
        for width in (1280, 930, 768, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assertAlmostEqual(practice.bounding_box()["y"], simulation.bounding_box()["y"], delta=2)
            header = cover.bounding_box()
            audio = cover.locator("[data-co-series]").bounding_box()
            bookmark = cover.get_by_role("button", name="À refaire").bounding_box()
            status = cover.get_by_role("checkbox").bounding_box()
            self.assertLessEqual(audio["x"] + audio["width"], bookmark["x"])
            self.assertLess(bookmark["x"] + bookmark["width"], status["x"])
            self.assertAlmostEqual(bookmark["y"], status["y"], delta=1)
            self.assertAlmostEqual(bookmark["width"], status["width"], delta=1)
            self.assertAlmostEqual(status["x"] + status["width"], header["x"] + header["width"], delta=1)
            self.assert_no_horizontal_overflow()
        practice.click()
        expect(self.page.locator("h1")).to_have_text("Question 3")
        self.assertEqual(test.attempts.get(), attempt)

    def test_listening_test_skips_empty_highlight_fetch_but_restores_a_new_selection(self):
        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        source = reverse("study:annotations_for_source")
        requests = []
        self.page.on("request", lambda request: requests.append(urlsplit(request.url).path))
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_test", args=[test.slug]))
        self.assertNotIn(source, requests)
        heading = self.page.locator(".co-cover h1")
        highlight = self.save_current_prompt_highlight(heading)
        self.page.reload()
        expect(heading.locator(f'mark[data-highlight-id="{highlight}"]')).to_have_text(test.title)
        self.assertIn(source, requests)

    def test_listening_history_resumes_and_confirms_deletion_of_one_practice(self):
        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, question_count=39)
        first = factories.make_comprehension_attempt(
            user=self.user, test=test, answered_questions=2, status=ComprehensionAttemptStatus.ABANDONED,
        )
        factories.make_comprehension_attempt(user=self.user, test=test)
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_test", args=[test.slug]))
        self.page.locator(".co-cover").get_by_role("button", name="Continuer").click()
        expect(self.page.locator("h1")).to_have_text("Question 1")
        self.page.get_by_role("link", name="Retour au test").click()
        sessions = self.page.locator(".lv-saved li")
        expect(sessions).to_have_count(2)
        history = self.page.get_by_role("region", name="Historique · Pratique")
        expect(history.locator(".btn")).to_have_count(0)
        for theme, blue in (("dark", "rgb(143, 182, 255)"), ("light", "rgb(35, 88, 173)")):
            self.page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
            expect(history.locator("time").first).to_have_css("color", blue)
            expect(self.page.locator('.co-track [data-icon="headphones"]').first).to_have_css("color", blue)
        for width in (1280, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            box = history.bounding_box()
            self.assertLessEqual(box["y"] + box["height"], self.page.locator(".co-index-grid").bounding_box()["y"])
            self.assert_no_horizontal_overflow()
        sessions.last.get_by_text("En pause").click()
        expect(self.page.locator("h1")).to_have_text("Question 3")
        self.page.get_by_role("link", name="Retour au test").click()
        delete = sessions.first.get_by_role("button", name="Supprimer la séance")
        dialog = self.page.locator("[data-confirm-dialog]")
        delete.click()
        dialog.get_by_role("button", name="Annuler").click()
        expect(sessions).to_have_count(2)
        delete.click()
        dialog.locator("[data-confirm-accept]").click()
        expect(sessions).to_have_count(1)
        self.assertEqual(test.attempts.get(), first)
        sessions.first.locator("time").click()
        expect(self.page.locator("h1")).to_have_text("Question 3")
        completed = factories.make_comprehension_attempt(
            user=self.user, test=test, status=ComprehensionAttemptStatus.COMPLETED, answered_questions=39,
        )
        self.page.get_by_role("link", name="Retour au test").click()
        self.page.set_viewport_size({"width": 1280, "height": 844})
        expect(self.page.locator(".co-cover")).not_to_contain_text("Meilleur score")
        sessions.filter(has_text="39/39").click()
        expect(self.page).to_have_url(self.live_server_url + reverse(
            "study:comprehension_oral_results", args=[test.slug, completed.pk],
        ))

    def test_listening_reader_turns_the_test_table_but_not_when_tapping_a_marker(self):
        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, question_count=39)
        self.page.set_viewport_size({"width": 930, "height": 980})
        self.page.evaluate("localStorage.setItem('theme', 'reader')")
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_test", args=[test.slug]))
        marker = self.page.locator(".co-track").first.get_by_role("checkbox")
        expect(marker.locator("svg")).not_to_be_visible()
        marker.tap()
        expect(marker).to_be_checked()
        expect(marker.locator("svg")).to_be_visible()
        self.assertEqual(self.page.evaluate("scrollY"), 0)

        self.page.touchscreen.tap(922, 490)
        self.assertGreater(self.page.evaluate("scrollY"), 0)
        self.page.touchscreen.tap(8, 490)
        self.assertEqual(self.page.evaluate("scrollY"), 0)

    def test_listening_reader_keeps_bookmarks_distinct_from_keyboard_focus(self):
        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, question_count=2)
        factories.make_comprehension_attempt(
            user=self.user, test=test, answered_questions=2, status=ComprehensionAttemptStatus.COMPLETED,
        )
        ComprehensionQuestionStudy.objects.create(user=self.user, question=test.questions.get(number=1))
        self.page.set_viewport_size({"width": 930, "height": 1240})
        for theme in ("reader", "reader-dark"):
            with self.subTest(theme=theme):
                self.page.evaluate("theme => localStorage.setItem('theme', theme)", theme)
                self.page.goto(self.live_server_url + reverse("study:comprehension_oral_test", args=[test.slug]))
                history = self.page.locator(".lv-saved ul")
                expect(history).to_have_css("border-top-style", "solid")
                history.get_by_role("link").click()
                marked = self.page.locator(".ce-results-map__grid .is-to-study")
                expect(marked).to_have_css("box-shadow", "none")
                self.assertNotEqual(marked.evaluate("el => getComputedStyle(el, '::after').content"), "none")
                self.page.keyboard.press("Tab")
                summary = self.page.locator(".ce-review-item > summary").first
                summary.focus()
                expect(summary).to_have_css("outline-style", "solid")
                expect(summary).to_have_css("box-shadow", "none")
                self.page.get_by_role("link", name="Questions à refaire").click()
                row = self.page.locator(".ce-study-library__row")
                expect(row.get_by_role("button", name="Retirer des questions à refaire")).to_be_visible()
                expect(row.locator(".question-study__text")).not_to_be_visible()

    def test_listening_reader_applies_text_settings_from_quick_review_to_the_transcript(self):
        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([test])
        self.page.set_viewport_size({"width": 930, "height": 1240})
        self.page.evaluate("""() => {
            localStorage.setItem("theme", "reader");
            localStorage.setItem("layout", "tablet");
            localStorage.setItem("readerSize", "xl");
            localStorage.setItem("readerSpacing", "wide");
        }""")
        self.page.goto(self.live_server_url + reverse("study:listening_quick_review", args=[test.slug]))
        typography = "el => [getComputedStyle(el).fontSize, getComputedStyle(el).lineHeight]"
        sample = self.page.locator(".reader-settings__sample").evaluate(typography)
        expect(self.page.locator(".co-review")).to_have_css("border-left-style", "solid")
        clue = self.page.locator("#q26 td").first
        self.assertEqual(clue.evaluate(typography), sample)
        self.assertGreater(clue.bounding_box()["y"], self.page.locator("#q26 th").bounding_box()["y"])
        self.assert_no_horizontal_overflow()

        self.page.locator("#q26 a").tap()
        choice = self.page.locator("button.co-choice").nth(1)
        self.assertEqual(choice.evaluate(typography), sample)
        choice.tap()
        expect(self.page.locator(".co-why")).to_be_visible()
        for panel in (".co-verdict", ".co-why"):
            expect(self.page.locator(panel)).to_have_css("border-top-style", "solid")
        self.page.get_by_text("Transcription et traduction", exact=True).tap()
        for selector in (
            ".co-choice.is-correct", ".co-verdict p", ".co-why p", ".co-turn", '.co-notebook [lang="en"] > p',
        ):
            self.assertEqual(self.page.locator(selector).first.evaluate(typography), sample, selector)
        self.assert_no_horizontal_overflow()

    def test_listening_reader_scrolls_past_question_numbers_and_reveals_the_transcript(self):
        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([test])
        self.page.set_viewport_size({"width": 620, "height": 825})
        self.page.evaluate("""() => {
            localStorage.setItem("theme", "reader-dark");
            localStorage.setItem("layout", "tablet");
        }""")
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_test", args=[test.slug]))
        self.page.get_by_role("button", name="Nouvelle pratique").tap()
        numbers = self.page.locator(".co-map")
        expect(self.page.locator(".co-sheet .co-heading h1")).to_have_text("Question 1")
        expect(self.page.locator(".co-sheet .question-study__icon")).to_have_css("border-top-style", "solid")
        expect(self.page.locator(".co-picture")).to_have_css("filter", "grayscale(1)")
        expect(numbers.get_by_role("link", name="Question 39", exact=True)).to_be_in_viewport()
        expect(self.page.locator("button.co-choice").last).to_be_in_viewport(ratio=0.99)
        if self.browser.browser_type.name == "chromium":
            box = numbers.bounding_box()
            client = self.context.new_cdp_session(self.page)
            client.send("Input.synthesizeScrollGesture", {
                "x": 310, "y": round(box["y"] + box["height"] / 2), "yDistance": -110,
                "preventFling": True, "gestureSourceType": "touch",
            })
            self.page.wait_for_function("scrollY > 0")

        numbers.get_by_role("link", name="Question 26", exact=True).tap()
        player = self.page.locator("[data-co-audio-reader]")
        expect(player.locator("[data-eo3-nav]")).to_have_count(2)
        expect(player.get_by_role("link", name="Question précédente et lecture")).to_have_css("border-top-style", "solid")
        navigation = self.page.get_by_role("navigation", name="Navigation entre les questions")
        expect(navigation.get_by_role("link", name="Passer")).to_have_css("box-shadow", "none")
        speed = player.locator("[data-eo3-speed-toggle]")
        speed.tap()
        expect(player.locator("[data-eo3-speed]").first).to_have_css("border-top-style", "solid")
        menu = player.get_by_role("menu").bounding_box()
        trigger = speed.bounding_box()
        self.assertGreaterEqual(menu["y"], trigger["y"] + trigger["height"])
        self.assertLessEqual(menu["y"] + menu["height"], self.page.locator(".co-choices").bounding_box()["y"])
        self.page.keyboard.press("Escape")
        expect(speed).to_be_focused()
        self.page.get_by_role("button", name="Voir la réponse").tap()
        transcript = self.page.get_by_text("Transcription et traduction", exact=True)
        transcript.evaluate("el => scrollBy(0, el.getBoundingClientRect().bottom - innerHeight + 10)")
        transcript.tap()
        expect(self.page.locator(".co-turn").first).to_be_in_viewport(ratio=0.99)
        bar = player.bounding_box()
        self.assertGreaterEqual(bar["y"], self.page.locator("header.nav").bounding_box()["height"])
        self.assertGreaterEqual(transcript.bounding_box()["y"], bar["y"] + bar["height"])
        before = self.page.evaluate("scrollY")
        # WebKit's locator.tap() scrolls the sticky controls before dispatching the touch.
        for control in (speed, player.locator('[data-eo3-speed="1"]')):
            box = control.bounding_box()
            self.page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        expect(speed).to_be_focused()
        self.page.wait_for_function("y => Math.abs(scrollY - y) <= 2", arg=before)
        self.page.touchscreen.tap(612, 420)
        step = self.page.evaluate("scrollY") - before
        self.assertGreater(step, 0)
        self.assertLess(step, self.page.viewport_size["height"] - bar["y"] - bar["height"])
        expect(player).to_be_in_viewport(ratio=0.99)

    def test_listening_reader_keeps_both_clocks_visible_when_paging_through_exam_choices(self):
        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.evaluate("""() => {
            localStorage.setItem("theme", "reader-dark");
            localStorage.setItem("readerSize", "xl");
            localStorage.setItem("readerSpacing", "wide");
        }""")
        self.page.goto(self.live_server_url + reverse("study:listening_simulation", query={"test": test.slug}))
        self.page.get_by_role("button", name="Démarrer la simulation").tap()
        exam = self.page.get_by_role("timer", name="Temps restant")
        expect(exam).to_be_visible()
        self.page.touchscreen.tap(312, 280)
        self.assertGreater(self.page.evaluate("scrollY"), 0)
        self.assertGreaterEqual(exam.bounding_box()["y"], self.page.locator("header.nav").bounding_box()["height"])
        expect(self.page.get_by_role("timer", name="Temps de réponse")).to_be_in_viewport(ratio=0.99)
        expect(self.page.get_by_role("radio", checked=True)).to_have_count(0)
        last = self.page.get_by_role("radio").last
        last.tap()
        expect(last).to_be_checked()
        self.assert_no_horizontal_overflow()

    def test_listening_tables_share_one_bookmark_and_keep_completion_independent(self):
        Command()._import_comprehension_tests([t for t in content.load_comprehension_tests() if t.mode == "orale"])
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_overview"))
        batch = self.page.locator("[data-comprehension-batch-group]").first
        batch.locator(":scope > summary").click()
        tests = batch.locator(".comprehension-progress-row")
        expect(tests).to_have_count(5)
        retry = tests.first.get_by_role("button", name="À refaire")
        retry.click()
        expect(retry).to_have_attribute("aria-pressed", "true")
        expect(retry).to_be_enabled()
        expect(self.page.locator('[data-question-study-mode-count="orale"]')).to_have_text("39")
        expect(retry).to_have_css("color", "rgb(213, 31, 53)")
        expect(tests.last.get_by_role("button", name="À refaire")).to_have_attribute("aria-pressed", "false")
        tests.first.get_by_role("link", name="Quick review").click()
        expect(self.page.locator(".co-review tbody tr")).to_have_count(39)
        for width in (1280, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
        self.page.get_by_role("link", name="26 · French as a living language").click()
        expect(self.page.locator(".co-sheet")).to_contain_text("Sans score")
        self.page.get_by_role("link", name="Test 1", exact=True).click()
        tables = self.page.locator(".co-index")
        expect(tables).to_have_count(2)
        expect(tables.first.locator("tbody tr")).to_have_count(20)
        expect(tables.last.locator("tbody tr")).to_have_count(19)
        rows = tables.locator("tbody tr")
        expect(rows.locator("a > strong")).to_have_text([f"{i:02d}" for i in range(1, 40)])
        expect(rows.locator('a > [data-icon="headphones"]')).to_have_count(39)
        expect(rows.get_by_role("button")).to_have_count(39)
        question = rows.nth(25).get_by_role("link")
        expect(question).to_contain_text("French as a living language")
        expect(question).to_have_attribute(
            "href", reverse("study:comprehension_oral_question_study", args=["co-test-1", 26]),
        )
        marked = rows.locator('[data-question-study-button][aria-pressed="true"]')
        done = rows.locator('[aria-checked="true"]')
        count = self.page.locator("[data-question-study-test-count]")
        expect(marked).to_have_count(39)
        expect(count).to_have_text("39")
        for width in (1280, 930, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assert_no_horizontal_overflow()
            left, right = tables.first.bounding_box(), tables.last.bounding_box()
            if width >= 930:
                self.assertAlmostEqual(left["y"], right["y"], delta=1)
                self.assertLess(left["x"] + left["width"], right["x"])
            else:
                self.assertGreater(right["y"], left["y"] + left["height"])
            self.assertTrue(rows.first.evaluate("""row => [...row.querySelectorAll('button, a')].every(item => {
                const box = item.getBoundingClientRect();
                return item.contains(document.elementFromPoint(box.x+box.width/2, box.y+box.height/2));
            })"""))
            checkbox = rows.first.get_by_role("checkbox")
            button = checkbox.bounding_box()
            tick = checkbox.locator("svg").bounding_box()
            bookmark = rows.first.get_by_role("button").bounding_box()
            ring = rows.first.locator(".question-study__icon").bounding_box()
            self.assertLessEqual(ring["width"], 26)
            self.assertLessEqual(rows.first.bounding_box()["height"], 38)
            self.assertEqual(checkbox.evaluate("el => getComputedStyle(el, '::before').width"), f"{ring['width']:g}px")
            for axis, size in (("x", "width"), ("y", "height")):
                self.assertAlmostEqual(button[size], bookmark[size], delta=1)
                self.assertAlmostEqual(
                    tick[axis] + tick[size] / 2, button[axis] + button[size] / 2, delta=1,
                )
        cover = self.page.locator(".co-cover")
        cover.get_by_role("checkbox").click()
        expect(done).to_have_count(39)
        rows.first.get_by_role("checkbox").click()
        expect(done).to_have_count(38)
        rows.last.get_by_role("button", name="Retirer des questions à refaire").click()
        expect(count).to_have_text("38")
        self.page.reload()
        expect(marked).to_have_count(38)
        expect(done).to_have_count(38)
        cover.get_by_role("button", name="À refaire").click()
        expect(marked).to_have_count(0)
        expect(count).to_have_text("0")
        expect(done).to_have_count(38)
        rows.first.get_by_role("button", name="Ajouter aux questions à refaire").click()
        expect(count).to_have_text("1")
        cover.get_by_role("checkbox").click()
        expect(done).to_have_count(0)
        self.page.reload()
        expect(marked).to_have_count(1)
        expect(done).to_have_count(0)
        expect(rows.first.locator("[data-question-study-button]")).to_have_attribute("aria-pressed", "true")

    def test_comprehension_rows_keep_status_visible_on_narrow_phones(self):
        self.disable_service_worker()
        first = factories.make_comprehension_test(question_count=39)
        factories.make_comprehension_test(number=2, question_count=39)
        factories.make_comprehension_attempt(
            user=self.user,
            test=first,
            answered_questions=2,
        )
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(
            self.live_server_url + reverse("study:comprehension_overview")
        )
        self.page.get_by_role("button", name="Cartes", exact=True).click()
        first_batch = self.page.locator(
            "[data-comprehension-batch-group]"
        ).first
        if not first_batch.evaluate("element => element.open"):
            first_batch.locator(":scope > summary").click()
        rows = first_batch.locator(".comprehension-progress-row")
        expect(rows.first).to_be_visible()
        self.assertEqual(rows.count(), 2)

        for width in (390, 360, 320):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                layout = rows.evaluate_all(
                    """
                    rows => rows.map(row => {
                      const style = getComputedStyle(row);
                      const box = row.getBoundingClientRect();
                      const left = box.left + parseFloat(style.paddingLeft);
                      const right = box.right - parseFloat(style.paddingRight);
                      const rect = selector =>
                        row.querySelector(selector).getBoundingClientRect();
                      const label = row.querySelector('.ce-group-test-row__number');
                      const parts = [
                        '.ce-group-test-row__number',
                        '.progress-status',
                        '.ce-group-test-row__modes',
                      ].map(rect);
                      for (const control of row.querySelectorAll('button, .icon-button')) {
                        parts.push(control.getBoundingClientRect());
                      }
                      return {
                        labelClipped: label.scrollWidth > label.clientWidth,
                        inside: parts.every(
                          part => part.left >= left - 1 && part.right <= right + 1
                        ),
                        labelTop: label.getBoundingClientRect().top,
                        statusBottom: rect('.progress-status').bottom,
                      };
                    })
                    """
                )
                for row in layout:
                    self.assertFalse(row["labelClipped"])
                    self.assertTrue(row["inside"])
                    self.assertLess(row["labelTop"], row["statusBottom"])
                self.assert_no_horizontal_overflow()

    def test_mobile_oral_completion_control_uses_the_shared_flow(self):
        test = factories.make_comprehension_test(
            question_count=2,
            mode=ComprehensionMode.ORALE,
        )
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.goto(
            self.live_server_url
            + reverse("study:comprehension_oral_group", args=[1])
        )

        checkbox = self.page.locator(
            "[data-comprehension-completion-form] button"
        ).first
        self.assertEqual(checkbox.get_attribute("aria-checked"), "false")
        checkbox.click()
        self.page.wait_for_load_state("networkidle")
        checkbox = self.page.locator(
            "[data-comprehension-completion-form] button"
        ).first
        self.assertEqual(checkbox.get_attribute("aria-checked"), "true")
        self.assert_no_horizontal_overflow()

        self.assert_opens_in_current_tab(
            self.page.get_by_role("link", name="Découvrir le test").click,
            reverse("study:comprehension_oral_test", args=[test.slug]),
        )
        self.disable_service_worker()
        self.page.get_by_role("heading", name=test.title).wait_for()
        self.assertEqual(
            self.page.locator(
                "[data-comprehension-completion-form] button"
            ).get_attribute("aria-checked"),
            "true",
        )
        self.assert_no_horizontal_overflow()


    def test_last_question_highlights_in_full_when_selection_spills_out(self):
        command = Command()
        task_map = command._import_sections(load_sections())
        months = content.load_tache_two_subject_months()
        theme_map = command._import_themes(
            content.tache_two_themes(months),
            task_map,
        )
        family_map = command._import_families(
            content.tache_two_families(months)
        )
        responses = content.parse_tache_two_responses(months)
        response_map = command._import_responses(
            responses,
            theme_map,
            family_map,
        )
        command._import_prompts(
            responses,
            response_map,
            theme_map,
            family_map,
        )
        command._sync_cards(response_map, user=self.user)

        self.page.set_viewport_size({"width": 1280, "height": 850})
        self.page.goto(
            self.live_server_url
            + reverse(
                "study:task_subject_detail",
                args=["eo", "tache-2", "janvier", 1, 1],
            )
        )
        self.page.wait_for_load_state("networkidle")

        target = (
            self.page.locator("[data-tache-two-question]")
            .last.locator(".tache-two-question__content p")
            .first
        )
        expected = target.inner_text()

        # Triple-clicking the final question makes the browser end the range
        # in the sidebar, outside the annotation root.
        target.click(click_count=3)
        self.page.wait_for_timeout(300)
        self.assertNotEqual(
            self.page.evaluate("() => window.getSelection().toString()"),
            expected,
            "the selection is expected to spill past the question",
        )

        button = self.page.locator("[data-highlight-selection]")
        self.assertEqual(button.inner_text().strip(), "Highlight")
        with self.page.expect_response(
            lambda response: reverse("study:annotation_create") in response.url
        ) as created:
            button.click()
        self.assertEqual(created.value.status, 201)

        self.page.wait_for_timeout(600)
        self.assertEqual(
            self.page.locator("[data-user-highlight]").all_inner_texts(),
            [expected],
        )
        highlight = Annotation.objects.get(
            user=self.user,
            kind=AnnotationKind.HIGHLIGHT,
        )
        self.assertEqual(highlight.quote, expected)

    DECK_METRICS = """
        () => {
          const round = value => Math.round(value);
          const deck = document.querySelector('[data-flashcard-deck]');
          const toolbar = deck.querySelector('.flashcard-deck__toolbar');
          const controls = deck.querySelector('[data-flashcard-controls]');
          const card = deck.querySelector(
            '[data-flashcard-card]:not(.hidden):not(' +
            '.comprehension-vocabulary-phrase--inactive)'
          );
          const buttons = [...controls.querySelectorAll(
            '.flashcard-deck__control'
          )].filter(button => button.offsetParent !== null);
          const buttonStyle = getComputedStyle(buttons[0]);
          const controlStyle = getComputedStyle(controls);
          return {
            toolbarWidth: round(toolbar.getBoundingClientRect().width),
            controlsWidth: round(controls.getBoundingClientRect().width),
            cardWidth: round(card.getBoundingClientRect().width),
            cardMinHeight: getComputedStyle(card).minHeight,
            columns: controlStyle.gridTemplateColumns.split(' ').length,
            buttonCount: buttons.length,
            buttonRows: new Set(
              buttons.map(button => round(
                button.getBoundingClientRect().top
              ))
            ).size,
            buttonHeight: buttonStyle.height,
            buttonRadius: buttonStyle.borderTopLeftRadius,
            faceLabel: Boolean(
              card.querySelector('[data-flashcard-face-label]')
            ),
            flipHint: Boolean(card.querySelector('.flashcard-deck__flip-hint')),
            progressLive: deck.querySelector(
              '[data-flashcard-progress]'
            ).getAttribute('aria-live'),
            progressText: deck.querySelector(
              '[data-flashcard-progress]'
            ).textContent.trim(),
            faceSwitch: deck.querySelectorAll('[data-flashcard-order]').length,
            keyboardHint: Boolean(
              deck.querySelector('[data-flashcard-keyboard-hint]')
            ),
          };
        }
    """

    def _deck_metrics(self, url, before=None):
        self.page.goto(self.live_server_url + url)
        self.page.wait_for_load_state("networkidle")
        if before:
            before()
        self.page.locator(
            "[data-flashcard-card]:not(.hidden):not("
            ".comprehension-vocabulary-phrase--inactive)"
        ).first.wait_for()
        return self.page.evaluate(self.DECK_METRICS)

    def _make_comprehension_vocabulary(self, mode, number, per_group=2):
        """A published test whose questions carry two vocabulary groups."""
        test = factories.make_comprehension_test(
            number=number,
            question_count=per_group * 2,
            mode=mode,
        )
        questions = list(test.questions.order_by("number"))
        categories = [
            PhraseCategory.objects.get_or_create(
                slug=f"comprehension-{label}",
                defaults={
                    "name": f"Compréhension · {title}",
                    "content_key": f"test-category:comprehension-{label}",
                    "order": 90 + index,
                },
            )[0]
            for index, (label, title) in enumerate(
                (("mots", "Mots-clés"), ("reformulations", "Reformulations"))
            )
        ]
        phrases = []
        for index, question in enumerate(questions):
            phrase = factories.make_phrase(
                category=categories[index // per_group],
                tier="comprehension",
                lot_order=index + 1,
            )
            phrase.source_questions.add(question)
            factories.make_phrase_card(phrase=phrase, user=self.user)
            phrases.append(phrase)
        return test, phrases

    def _comprehension_deck_state(self):
        return self.page.evaluate(
            """
            () => {
              const deck = document.querySelector(
                '[data-comprehension-vocabulary-deck]'
              );
              const cards = [...deck.querySelectorAll(
                '[data-comprehension-vocabulary-phrase]'
              )];
              const visible = cards.filter(card => (
                getComputedStyle(card).display !== 'none'
                && card.getClientRects().length
              ));
              const active = visible[0] || null;
              const faceVisible = face => Boolean(
                face
                && getComputedStyle(face).display !== 'none'
                && face.getClientRects().length
              );
              const chrome = [...document.querySelectorAll(
                '.comprehension-vocabulary-flashcard-only'
              )].filter(node => (
                getComputedStyle(node).display !== 'none'
                && node.getClientRects().length
              ));
              return {
                total: cards.length,
                visible: visible.length,
                progress: deck.querySelector(
                  '[data-flashcard-progress]'
                ).textContent.trim(),
                fill: deck.querySelector(
                  '[data-flashcard-progress-bar]'
                ).style.width,
                previousDisabled: deck.querySelector(
                  '[data-flashcard-previous]'
                ).disabled,
                nextDisabled: deck.querySelector(
                  '[data-flashcard-next]'
                ).disabled,
                chromeVisible: chrome.length,
                front: active
                  ? faceVisible(active.querySelector('[data-flashcard-front]'))
                  : false,
                back: active
                  ? faceVisible(active.querySelector('[data-flashcard-back]'))
                  : false,
                text: active ? active.innerText.replace(/\\s+/g, ' ').trim() : '',
                faceLabel: active
                  ? active.querySelector(
                      '[data-flashcard-face-label]'
                    ).textContent.trim()
                  : '',
                width: active
                  ? Math.round(active.getBoundingClientRect().width)
                  : 0,
              };
            }
            """
        )

    def _swipe_active_comprehension_card(self, dx):
        box = self.page.locator(
            ".comprehension-vocabulary-phrase:not("
            ".comprehension-vocabulary-phrase--inactive)"
        ).bounding_box()
        start_x = box["x"] + box["width"] / 2
        start_y = box["y"] + box["height"] / 2
        self.page.evaluate(
            """
            ([x, y, dx]) => {
              const card = document.querySelector(
                '.comprehension-vocabulary-phrase:not(' +
                '.comprehension-vocabulary-phrase--inactive)'
              );
              const send = (type, clientX) => card.dispatchEvent(
                new PointerEvent(type, {
                  bubbles: true,
                  cancelable: true,
                  pointerId: 7,
                  pointerType: 'touch',
                  isPrimary: true,
                  clientX,
                  clientY: y,
                })
              );
              send('pointerdown', x);
              send('pointermove', x + dx / 2);
              send('pointermove', x + dx);
              send('pointerup', x + dx);
            }
            """,
            [start_x, start_y, dx],
        )

    def test_comprehension_vocabulary_deck_studies_one_card_at_a_time(self):
        cases = (
            (
                ComprehensionMode.ECRITE,
                "study:comprehension_test_vocabulary",
                31,
            ),
            (
                ComprehensionMode.ORALE,
                "study:comprehension_oral_test_vocabulary",
                32,
            ),
        )
        for mode, url_name, number in cases:
            with self.subTest(mode=mode):
                test, phrases = self._make_comprehension_vocabulary(
                    mode,
                    number=number,
                    per_group=6,
                )
                total = len(phrases)
                self.page.set_viewport_size({"width": 1280, "height": 900})
                self.page.goto(
                    self.live_server_url + reverse(url_name, args=[test.slug])
                )
                self.page.wait_for_load_state("networkidle")
                lots = self.open_vocabulary_lots((total + 9) // 10)
                self.page.get_by_role("button", name="Cartes").first.click()
                lots.last.click()
                expect(self.page.locator("html")).to_have_attribute("data-collection-view-mode", "table")
                expect(self.page.locator("[data-comprehension-vocabulary-phrase]")).to_have_count(total - 10)
                expect(self.page.locator("[data-comprehension-vocabulary-phrase]").filter(visible=True)).to_have_count(total - 10)
                self.assertIn(
                    "batch=2", self.page.get_by_role("link", name="Pratiquer ce lot").get_attribute("href"),
                )
                self.assert_no_horizontal_overflow()
                self.page.get_by_role("link", name="Toutes les fiches", exact=True).click()
                self.page.get_by_role("button", name="Cartes").first.click()
                self.page.wait_for_timeout(200)

                state = self._comprehension_deck_state()
                self.assertEqual(state["total"], total, state)
                self.assertEqual(state["visible"], 1, state)
                self.assertEqual(state["progress"], f"1 / {total}", state)
                self.assertTrue(state["previousDisabled"], state)
                self.assertFalse(state["nextDisabled"], state)
                self.assertTrue(state["front"], state)
                self.assertFalse(state["back"], state)
                self.assertEqual(state["faceLabel"], "Recto", state)
                self.assertIn(phrases[0].expression, state["text"])
                self.assertIn("Mots-clés", state["text"])
                self.assertNotIn(phrases[0].english_cue, state["text"])
                self.assertGreaterEqual(state["chromeVisible"], 3, state)
                self.assertLessEqual(state["width"], 820)

                flip = self.page.locator(
                    "[data-comprehension-vocabulary-deck] [data-flashcard-flip]"
                )
                flip.click()
                state = self._comprehension_deck_state()
                self.assertFalse(state["front"], state)
                self.assertTrue(state["back"], state)
                self.assertEqual(state["faceLabel"], "Verso", state)
                self.assertIn(phrases[0].english_cue, state["text"])
                self.assertIn(test.title, state["text"])

                # Verso first swaps the face order without losing the card.
                self.page.get_by_role("button", name="Verso", exact=True).click()
                state = self._comprehension_deck_state()
                self.assertTrue(state["back"], state)
                self.assertFalse(state["front"], state)
                self.assertEqual(state["progress"], f"1 / {total}", state)
                flip.click()
                state = self._comprehension_deck_state()
                self.assertTrue(state["front"], state)
                self.page.get_by_role(
                    "button", name="Recto", exact=True
                ).click()

                self.page.locator(
                    "[data-comprehension-vocabulary-deck] "
                    "[data-flashcard-next]"
                ).click()
                state = self._comprehension_deck_state()
                self.assertEqual(state["progress"], f"2 / {total}", state)
                self.assertEqual(state["visible"], 1, state)
                self.assertTrue(state["front"], state)
                self.assertIn(phrases[1].expression, state["text"])
                self.assertFalse(state["previousDisabled"], state)

                self.page.locator(
                    "[data-comprehension-vocabulary-deck] "
                    "[data-flashcard-previous]"
                ).click()
                self.assertEqual(
                    self._comprehension_deck_state()["progress"],
                    f"1 / {total}",
                )

                self.page.keyboard.press("ArrowRight")
                self.assertEqual(
                    self._comprehension_deck_state()["progress"],
                    f"2 / {total}",
                )
                self.page.keyboard.press("ArrowLeft")
                self.assertEqual(
                    self._comprehension_deck_state()["progress"],
                    f"1 / {total}",
                )

                # A left swipe advances, a right swipe steps back.
                self._swipe_active_comprehension_card(-140)
                self.assertEqual(
                    self._comprehension_deck_state()["progress"],
                    f"2 / {total}",
                )
                self._swipe_active_comprehension_card(140)
                state = self._comprehension_deck_state()
                self.assertEqual(state["progress"], f"1 / {total}", state)
                self.assertAlmostEqual(
                    float(state["fill"].rstrip("%")),
                    100 / total,
                    places=2,
                )

                read_aloud = self.page.locator(
                    ".comprehension-vocabulary-phrase:not("
                    ".comprehension-vocabulary-phrase--inactive) "
                    "[data-read-aloud]"
                )
                self.assertTrue(read_aloud.is_visible())
                self.assertTrue(read_aloud.is_enabled())
                self.page.evaluate(
                    """
                    () => {
                      window.__comprehensionSpoken = [];
                      window.speechSynthesis.cancel = () => {};
                      window.speechSynthesis.resume = () => {};
                      window.speechSynthesis.speak = utterance => {
                        window.__comprehensionSpoken.push(utterance.text);
                      };
                    }
                    """
                )
                read_aloud.click()
                self.page.wait_for_function(
                    "() => window.__comprehensionSpoken.length > 0"
                )
                self.assertIn(
                    phrases[0].expression,
                    self.page.evaluate(
                        "window.__comprehensionSpoken.join(' ')"
                    ),
                )
                read_aloud.click()

                # Recall blur keeps working inside the card.
                french_recall = self.page.locator(
                    '[data-recall-controls="vocabulary-recall-catalog"] '
                    '[data-recall-column="french"]'
                )
                french_cell = self.page.locator(
                    ".comprehension-vocabulary-phrase:not("
                    ".comprehension-vocabulary-phrase--inactive) "
                    '[data-recall-cell="french"]'
                )
                french_content = french_cell.locator("[data-recall-content]")
                french_recall.click()
                self.assertEqual(
                    french_cell.get_attribute("aria-pressed"), "false"
                )
                self.assertNotEqual(
                    french_content.evaluate(
                        "element => getComputedStyle(element).filter"
                    ),
                    "none",
                )
                french_cell.click()
                self.assertEqual(
                    french_cell.get_attribute("aria-pressed"), "true"
                )
                self.assertEqual(
                    french_content.evaluate(
                        "element => getComputedStyle(element).filter"
                    ),
                    "none",
                )
                self.assertEqual(
                    self._comprehension_deck_state()["progress"],
                    f"1 / {total}",
                )
                french_recall.click()

                self.assert_no_horizontal_overflow()

                # Table view returns every row, with every column intact.
                self.page.get_by_role("button", name="Tableau").first.click()
                self.page.wait_for_timeout(200)
                table = self.page.evaluate(
                    """
                    () => {
                      const rows = [...document.querySelectorAll(
                        '[data-comprehension-vocabulary-phrase]'
                      )];
                      const visible = rows.filter(row => (
                        getComputedStyle(row).display !== 'none'
                        && row.getClientRects().length
                      ));
                      const chrome = [...document.querySelectorAll(
                        '.comprehension-vocabulary-flashcard-only'
                      )].filter(node => (
                        getComputedStyle(node).display !== 'none'
                        && node.getClientRects().length
                      ));
                      const cellText = selector => visible.map(row => (
                        (row.querySelector(selector) || {}).textContent || ''
                      ).trim());
                      const stage = document.querySelector(
                        '.comprehension-vocabulary-stage'
                      );
                      return {
                        visible: visible.length,
                        chromeVisible: chrome.length,
                        expressions: cellText('.phrase__expr'),
                        cues: cellText('.phrase__cue'),
                        examples: cellText('.phrase__ex'),
                        links: visible.map(row => row.querySelectorAll(
                          '.phrase__foot a'
                        ).length),
                        headers: [...document.querySelectorAll(
                          '.comprehension-vocabulary-group '
                          + '[data-collection-table-header]'
                        )].filter(node => (
                          getComputedStyle(node).display !== 'none'
                        )).length,
                        stageWidth: Math.round(
                          stage.getBoundingClientRect().width
                        ),
                        rowWidth: Math.round(
                          visible[0].getBoundingClientRect().width
                        ),
                      };
                    }
                    """
                )
                self.assertEqual(table["visible"], total, table)
                self.assertEqual(table["chromeVisible"], 0, table)
                self.assertEqual(table["headers"], 2, table)
                self.assertGreater(table["stageWidth"], 820, table)
                self.assertGreater(table["rowWidth"], 820, table)
                for index, phrase in enumerate(phrases):
                    self.assertIn(phrase.expression, table["expressions"][index])
                    self.assertIn(phrase.english_cue, table["cues"][index])
                    self.assertTrue(table["examples"][index], table)
                    self.assertGreaterEqual(table["links"][index], 1, table)
                self.assert_no_horizontal_overflow()

                # Returning to cards keeps a single valid active card.
                self.page.get_by_role("button", name="Cartes").first.click()
                self.page.wait_for_timeout(200)
                state = self._comprehension_deck_state()
                self.assertEqual(state["visible"], 1, state)
                self.assertEqual(state["progress"], f"1 / {total}", state)
                self.assertTrue(state["front"], state)

                self.page.set_viewport_size({"width": 320, "height": 700})
                self.page.wait_for_timeout(150)
                state = self._comprehension_deck_state()
                self.assertEqual(state["visible"], 1, state)
                self.assertLessEqual(state["width"], 320)
                self.assertTrue(
                    self.page.locator(
                        "[data-comprehension-vocabulary-deck] "
                        "[data-flashcard-previous]"
                    ).is_visible()
                )
                self.assertTrue(
                    self.page.locator(
                        "[data-comprehension-vocabulary-deck] "
                        "[data-flashcard-next]"
                    ).is_visible()
                )
                self.assert_no_horizontal_overflow()
                self.page.set_viewport_size({"width": 1280, "height": 900})

    def test_comprehension_vocabulary_directory_has_no_direct_deck(self):
        test, _ = self._make_comprehension_vocabulary(
            ComprehensionMode.ECRITE,
            number=33,
        )
        self.page.set_viewport_size({"width": 1280, "height": 900})
        self.page.goto(
            self.live_server_url + reverse("study:comprehension_vocabulary")
        )
        self.page.wait_for_load_state("networkidle")

        self.assertEqual(
            self.page.locator("[data-comprehension-vocabulary-deck]").count(),
            0,
        )
        self.assertEqual(
            self.page.locator("[data-flashcard-deck]").count(),
            0,
        )
        self.page.get_by_role(
            "link",
            name=f"Voir les 50 entrées de {test.title}",
        ).click()
        self.page.wait_for_url(
            self.live_server_url
            + reverse(
                "study:comprehension_test_vocabulary",
                args=[test.slug],
            )
        )
        self.page.locator("[data-comprehension-vocabulary-deck]").wait_for()
        self.assert_no_horizontal_overflow()

    def test_every_deck_follows_the_notes_flashcard_standard(self):
        for index in range(3):
            Annotation.objects.create(
                user=self.user,
                task=self.task,
                kind=AnnotationKind.NOTE,
                quote="recto %d" % index,
                body="verso %d" % index,
                study_later=True,
            )
        written_test, _ = self._make_comprehension_vocabulary(
            ComprehensionMode.ECRITE,
            number=41,
        )
        oral_test, _ = self._make_comprehension_vocabulary(
            ComprehensionMode.ORALE,
            number=42,
        )
        comprehension_urls = {
            "comprehension-written": reverse(
                "study:comprehension_test_vocabulary",
                args=[written_test.slug],
            ),
            "comprehension-oral": reverse(
                "study:comprehension_oral_test_vocabulary",
                args=[oral_test.slug],
            ),
        }

        def choose_cards():
            self.page.get_by_role("button", name="Cartes").first.click()
            self.page.wait_for_timeout(300)

        for width, height in ((1110, 900), (390, 844)):
            with self.subTest(width=width):
                self.page.set_viewport_size(
                    {"width": width, "height": height}
                )
                notes = self._deck_metrics(reverse("study:annotation_study"))
                review = self._deck_metrics(
                    reverse("study:review") + "?kind=spine&reset=1"
                )
                decks = {
                    "notes": notes,
                    "review": review,
                }
                for name, url in comprehension_urls.items():
                    decks[name] = self._deck_metrics(
                        url, before=choose_cards
                    )

                for name, metrics in decks.items():
                    with self.subTest(deck=name):
                        # Same toolbar shell, card shell, and control grid.
                        self.assertEqual(metrics["columns"], 3, metrics)
                        self.assertEqual(metrics["buttonCount"], 3, metrics)
                        self.assertEqual(metrics["buttonRows"], 1, metrics)
                        self.assertTrue(metrics["faceLabel"], metrics)
                        self.assertTrue(metrics["flipHint"], metrics)
                        self.assertTrue(metrics["keyboardHint"], metrics)
                        self.assertEqual(metrics["faceSwitch"], 2, metrics)
                        self.assertEqual(
                            metrics["progressLive"], "polite", metrics
                        )
                        self.assertRegex(
                            metrics["progressText"], r"^\d+ / \d+$"
                        )
                        self.assertEqual(
                            metrics["buttonHeight"],
                            notes["buttonHeight"],
                            metrics,
                        )
                        self.assertEqual(
                            metrics["buttonRadius"],
                            notes["buttonRadius"],
                            metrics,
                        )
                        self.assertEqual(
                            metrics["cardMinHeight"],
                            notes["cardMinHeight"],
                            metrics,
                        )
                        for key in (
                            "toolbarWidth",
                            "controlsWidth",
                            "cardWidth",
                        ):
                            self.assertAlmostEqual(
                                metrics[key], notes[key], delta=1
                            )
                self.assert_no_horizontal_overflow()

        # The review deck swaps the same row for grading after the reveal.
        self.page.set_viewport_size({"width": 1110, "height": 900})
        self.page.goto(
            self.live_server_url
            + reverse("study:review")
            + "?kind=spine&reset=1"
        )
        self.page.locator("#card-front .prompt-text").wait_for()
        self.page.locator("#reveal").click()
        self.page.locator("#grades:not(.hidden)").wait_for()
        grading = self.page.evaluate(
            """
            () => {
              const row = document.querySelector('.review__controls');
              const visible = [...row.querySelectorAll('button')].filter(
                button => button.offsetParent !== null
              );
              return {
                labels: visible.map(button => button.textContent.trim()),
                rows: new Set(
                  visible.map(
                    button => Math.round(
                      button.getBoundingClientRect().top
                    )
                  )
                ).size,
                heights: new Set(
                  visible.map(
                    button => Math.round(
                      button.getBoundingClientRect().height
                    )
                  )
                ).size,
              };
            }
            """
        )
        self.assertEqual(grading["rows"], 1, grading)
        self.assertEqual(grading["heights"], 1, grading)
        self.assertEqual(len(grading["labels"]), 3, grading)
        self.assertTrue(self.page.locator("#previous-card").is_hidden())
        self.assertTrue(self.page.locator("#forward-locked").is_hidden())
        self.assert_no_horizontal_overflow()

    def test_study_deck_navigates_with_next_button_and_swipe(self):
        for index in range(3):
            Annotation.objects.create(
                user=self.user,
                task=self.task,
                kind=AnnotationKind.NOTE,
                quote="recto %d" % index,
                body="verso %d" % index,
                study_later=True,
            )
        self.page.goto(
            self.live_server_url + reverse("study:annotation_study")
        )
        progress = self.page.locator("[data-study-progress]")
        self.page.locator("[data-study-card]:not(.hidden)").wait_for()
        self.assertEqual(progress.inner_text(), "1 / 3")
        self.assertTrue(
            self.page.locator("[data-study-previous]").is_disabled()
        )

        # « Suivante » moves on without grading the card.
        self.page.locator("[data-study-next]").click()
        self.assertEqual(progress.inner_text(), "2 / 3")
        self.page.locator("[data-study-previous]").click()
        self.assertEqual(progress.inner_text(), "1 / 3")

        # « Retourner » flips both ways.
        reveal = self.page.locator("[data-study-reveal]")
        back = self.page.locator(
            "[data-study-card]:not(.hidden) [data-study-back]"
        )
        reveal.click()
        back.wait_for()
        reveal.click()
        back.wait_for(state="hidden")

        box = self.page.locator("[data-study-card]:not(.hidden)").bounding_box()
        middle_y = box["y"] + box["height"] / 2

        centre = box["x"] + box["width"] / 2
        self.touch_swipe(
            self.page.locator("[data-study-card]:not(.hidden)"),
            centre + 90,
            centre - 90,
            middle_y,
        )
        self.assertEqual(progress.inner_text(), "2 / 3")
        self.touch_swipe(
            self.page.locator("[data-study-card]:not(.hidden)"),
            centre - 90,
            centre + 90,
            middle_y,
        )
        self.assertEqual(progress.inner_text(), "1 / 3")

        # A swipe must not also flip the card.
        self.assertTrue(
            self.page.locator(
                "[data-study-card]:not(.hidden) [data-study-back]"
            ).is_hidden()
        )

    def test_study_deck_edits_a_note_without_losing_your_place(self):
        first = Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            quote="Premier passage.",
            title="Titre initial",
            body="Contenu initial.",
            study_later=True,
        )
        Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            quote="Second passage.",
            body="Contenu second.",
            study_later=True,
        )
        self.page.goto(
            self.live_server_url + reverse("study:annotation_study")
        )
        card = self.page.locator(
            '[data-study-card][data-study-id="%d"]' % first.pk
        )
        card.wait_for(state="attached")
        progress = self.page.locator("[data-study-progress]")
        if card.is_hidden():
            self.page.locator("[data-study-next]").click()
        card.wait_for()
        position = progress.inner_text()

        card.locator("[data-annotation-edit]").click()
        dialog = self.page.locator("#note-edit-dialog")
        dialog.wait_for()
        title_input = dialog.locator("[data-annotation-edit-title]")
        body_input = dialog.locator("[data-annotation-edit-body]")
        self.assertEqual(title_input.input_value(), "Titre initial")
        self.assertEqual(body_input.input_value(), "Contenu initial.")

        title_input.fill("Titre révisé")
        body_input.fill("Contenu **révisé**.")
        with self.page.expect_response(
            lambda response: "/modifier/" in response.url
        ):
            dialog.get_by_role("button", name="Enregistrer").click()

        dialog.wait_for(state="hidden")
        self.page.locator("[data-study-reveal]").click()
        card.locator(
            ".annotation-study__body strong", has_text="révisé"
        ).wait_for()
        card.get_by_text("Titre révisé", exact=True).wait_for()
        # The deck never reloads, so the queue position is preserved.
        self.assertEqual(progress.inner_text(), position)
        first.refresh_from_db()
        self.assertEqual(first.title, "Titre révisé")
        self.assertEqual(first.body, "Contenu **révisé**.")

    def test_study_deck_background_actions_keep_position_and_update_personal_title(self):
        notes = self._pagination_annotations(2, study_later=True)
        self.page.goto(self.live_server_url + reverse("study:annotation_study"))
        self.page.evaluate("window.__notesRetained = true")
        card = self.page.locator(f'[data-study-card][data-study-id="{notes[-1].pk}"]')
        endpoint = "**" + reverse("study:annotation_study_toggle", args=[notes[-1].pk])
        pending = []
        self.page.route(endpoint, lambda route: pending.append(route))
        card.locator('[data-study-flag="study_later"]').click()
        expect(card.locator('[data-study-flag="completed"]')).to_be_disabled()
        self.page.locator("[data-study-next]").click()
        second = self.page.locator(f'[data-study-card][data-study-id="{notes[0].pk}"]')
        second.locator('[data-study-flag="completed"]').click()
        expect(second.locator('[data-study-flag="completed"]')).to_have_attribute("aria-pressed", "true")
        pending[0].continue_()
        expect(card.locator('[data-study-flag="study_later"]')).to_have_attribute("aria-pressed", "false")
        expect(self.page.locator("[data-study-progress]")).to_have_text("2 / 2")
        second.locator("[data-annotation-edit]").click()
        dialog = self.page.locator("#note-edit-dialog")
        dialog.get_by_label("Titre (facultatif)").fill("Titre personnel révisé")
        dialog.get_by_label("Votre note").fill("Corps **révisé**.")
        dialog.get_by_role("button", name="Enregistrer", exact=True).click()
        expect(dialog).to_be_hidden()
        expect(second.locator("[data-study-front] h2")).to_have_text("Titre personnel révisé")
        self.page.locator("[data-study-reveal]").click()
        expect(second.locator("[data-study-back] h2")).to_have_text("Titre personnel révisé")
        expect(second.locator("[data-study-back] strong")).to_have_text("révisé")
        expect(self.page.locator("[data-study-progress]")).to_have_text("2 / 2")
        self.assertTrue(self.page.evaluate("window.__notesRetained"))
        notes[0].refresh_from_db()
        self.assertEqual(notes[0].title, "Titre personnel révisé")
        self.assertTrue(notes[0].completed)

    def test_study_deck_reads_the_selected_passage_of_a_note(self):
        self.context.add_init_script(
            """
            (() => {
              window.__annotationSpoken = "";
              const voices = [{
                name: "Audrey Premium",
                voiceURI: "fr-premium",
                lang: "fr-FR",
                localService: true,
                default: true,
              }];
              const synthesis = {
                getVoices: () => voices,
                addEventListener: () => {},
                cancel: () => {},
                resume: () => {},
                speak: utterance => {
                  window.__annotationSpoken = utterance.text;
                },
              };
              class FakeUtterance {
                constructor(text) {
                  this.text = text;
                  this.lang = "";
                  this.rate = 1;
                  this.pitch = 1;
                  this.voice = null;
                }
              }
              Object.defineProperty(window, "speechSynthesis", {
                configurable: true,
                value: synthesis,
              });
              Object.defineProperty(window, "SpeechSynthesisUtterance", {
                configurable: true,
                value: FakeUtterance,
              });
            })();
            """
        )
        note = Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            quote="Je tiens à souligner ce point.",
            title="À réutiliser",
            body="Handy opener for giving an opinion.",
            study_later=True,
        )
        self.page.goto(
            self.live_server_url + reverse("study:annotation_study")
        )
        card = self.page.locator(
            '[data-study-card][data-study-id="%d"]' % note.pk
        )
        card.wait_for()
        read = card.locator("[data-read-aloud]")
        self.assertEqual(read.count(), 1)
        self.assertEqual(read.get_attribute("aria-label"), "Lire cette face")

        read.click()
        self.page.wait_for_function(
            "() => window.__annotationSpoken"
            " && window.__annotationSpoken.length > 0"
        )

        spoken = self.page.evaluate("window.__annotationSpoken")
        # Only the French passage is spoken — never the English note.
        self.assertIn("Je tiens à souligner ce point", spoken)
        self.assertNotIn("Handy opener", spoken)
        self.assertNotIn("À réutiliser", spoken)

    def test_study_deck_cards_can_be_read_aloud_and_deleted(self):
        self.context.add_init_script(
            """
            (() => {
              window.__annotationSpoken = "";
              const voices = [{
                name: "Audrey Premium",
                voiceURI: "fr-premium",
                lang: "fr-FR",
                localService: true,
                default: true,
              }];
              const synthesis = {
                getVoices: () => voices,
                addEventListener: () => {},
                cancel: () => {},
                resume: () => {},
                speak: utterance => {
                  window.__annotationSpoken = utterance.text;
                },
              };
              class FakeUtterance {
                constructor(text) {
                  this.text = text;
                  this.lang = "";
                  this.rate = 1;
                  this.pitch = 1;
                  this.voice = null;
                }
              }
              Object.defineProperty(window, "speechSynthesis", {
                configurable: true,
                value: synthesis,
              });
              Object.defineProperty(window, "SpeechSynthesisUtterance", {
                configurable: true,
                value: FakeUtterance,
              });
            })();
            """
        )
        Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.NOTE,
            title="Première",
            body="Contenu un",
            study_later=True,
        )
        highlight = Annotation.objects.create(
            user=self.user,
            kind=AnnotationKind.HIGHLIGHT,
            quote="Contenu deux",
            study_later=True,
        )
        self.page.goto(
            self.live_server_url + reverse("study:annotation_study")
        )
        card = self.page.locator("[data-study-card]:not(.hidden)")
        card.wait_for()
        progress = self.page.locator("[data-study-progress]")
        self.assertEqual(progress.inner_text(), "1 / 2")

        # A note with no selected passage can still read its French title.
        note_card = self.page.locator(
            '[data-study-card]:not([data-study-id="%d"])' % highlight.pk
        )
        self.assertEqual(
            note_card.locator("[data-read-aloud]").count(), 1
        )

        highlight_card = self.page.locator(
            '[data-study-card][data-study-id="%d"]' % highlight.pk
        )
        if highlight_card.is_hidden():
            self.page.locator("[data-study-next]").click()
        card = highlight_card
        visible_id = str(highlight.pk)
        self.page.locator("[data-study-reveal]").click()
        read = card.locator("[data-read-aloud]")
        read.click()
        self.page.wait_for_function(
            "() => window.__annotationSpoken"
            " && window.__annotationSpoken.length > 0"
        )
        self.assertIn(
            self.page.evaluate("window.__annotationSpoken").strip(". "),
            card.locator("[data-read-aloud-text]").inner_text(),
        )
        self.assertEqual(read.get_attribute("aria-pressed"), "true")

        delete = card.locator("[data-study-delete]")
        delete.click()
        confirm = self.page.locator("[data-confirm-dialog]")
        confirm.get_by_role("button", name="Annuler", exact=True).click()
        expect(confirm).not_to_be_visible()
        expect(delete).to_be_focused()
        expect(delete).to_be_enabled()

        with self.page.expect_response(
            lambda response: "/supprimer/" in response.url
        ):
            card.locator("[data-study-delete]").click()
            self.page.locator("[data-confirm-accept]").click()

        self.page.wait_for_function(
            "() => document.querySelectorAll('[data-study-card]').length === 1"
        )
        self.assertEqual(progress.inner_text(), "1 / 1")
        self.assertFalse(
            Annotation.objects.filter(pk=int(visible_id)).exists()
        )

    def test_comprehension_lists_pair_tables_by_test_and_keep_errors_when_unmarked(self):
        Command()._import_comprehension_tests([
            replace(test, questions=test.questions[:1], expected_question_count=1)
            for test in content.load_comprehension_tests() if test.number in (1, 2)
        ])
        for test in ComprehensionTest.objects.all():
            question = test.questions.get()
            attempt = test.attempts.create(user=self.user, status=ComprehensionAttemptStatus.COMPLETED, total_questions=1)
            attempt.answers.create(
                question=question, selected_choice=question.choices.filter(is_correct=False).first(), is_correct=False,
            )
            ComprehensionQuestionStudy.objects.create(user=self.user, question=question)

        for route, label, theme in (
            ("comprehension", "Questions à étudier", "reader"),
            ("comprehension_oral", "Questions à refaire", "reader-dark"),
        ):
            with self.subTest(route=route):
                self.page.evaluate("theme => localStorage.setItem('theme', theme)", theme)
                self.page.goto(self.live_server_url + reverse(f"study:{route}_overview"))
                tables = self.page.locator(".co-index-grid table")
                for link in (label, "Mes erreurs"):
                    self.page.get_by_role("link", name=link).click()
                    back = self.page.get_by_role("link", name="Retour aux tests")
                    expect(back.locator('[data-icon="arrow-left"]')).to_be_visible()
                    expect(tables).to_have_count(2)
                    expect(tables.locator("caption h2")).to_have_text(["Test 1", "Test 2"])
                    expect(tables.locator("tbody th a[aria-describedby]")).to_have_count(2)
                    for width in (1280, 320):
                        self.page.set_viewport_size({"width": width, "height": 844})
                        self.assert_no_horizontal_overflow()
                        self.assertLess(tables.first.locator("caption").bounding_box()["height"], 56)
                        left, right = tables.first.bounding_box(), tables.last.bounding_box()
                        if width == 1280:
                            self.assertAlmostEqual(left["y"], right["y"], delta=1)
                            self.assertLess(left["x"] + left["width"], right["x"])
                        else:
                            self.assertGreater(right["y"], left["y"] + left["height"])
                marker = tables.first.get_by_role("button")
                self.click_subject_marker(marker)
                expect(marker).to_have_attribute("aria-pressed", "false")
                expect(tables).to_have_count(2)
                self.page.get_by_role("link", name=label).click()
                expect(tables).to_have_count(1)
                expect(tables.locator("caption h2")).to_have_text("Test 2")

    def test_written_question_study_marker_syncs_across_surfaces(self):
        self.disable_service_worker()
        test = factories.make_comprehension_test(number=1, question_count=3)
        first = test.questions.get(number=1)

        self.page.goto(
            self.live_server_url
            + reverse("study:comprehension_test", args=[test.slug])
        )
        row = self.page.locator(
            '[data-question-study-row="%d"]' % first.pk
        )
        marker = row.locator("[data-question-study-button]")
        marker.wait_for()
        self.assertEqual(marker.get_attribute("aria-pressed"), "false")
        box = marker.bounding_box()
        completion = row.get_by_role("checkbox").bounding_box()
        self.assertAlmostEqual(box["width"], completion["width"], delta=1)
        self.assertAlmostEqual(box["height"], completion["height"], delta=1)
        self.assert_no_horizontal_overflow()

        with self.page.expect_response(
            lambda response: "/a-etudier/" in response.url
        ):
            marker.click()
        self.page.wait_for_function(
            "() => document.querySelector("
            "'[data-question-study-row=\"%d\"] [data-question-study-button]')"
            ".getAttribute('aria-pressed') === 'true'" % first.pk
        )
        self.assertEqual(marker.get_attribute("aria-pressed"), "true")
        self.assertIn("is-to-study", row.get_attribute("class"))
        self.assertEqual(
            self.page.locator(
                '[data-question-study-test-count="%s"]' % test.slug
            ).inner_text(),
            "1",
        )
        self.assertTrue(
            ComprehensionQuestionStudy.objects.filter(
                user=self.user,
                question=first,
            ).exists()
        )
        self.assert_no_horizontal_overflow()

        row.get_by_role("link", name="Question 1").click()
        expect(self.page.locator(".ce-document")).to_contain_text("Question française 1 ?")
        self.assertEqual(
            self.page.url,
            self.live_server_url
            + reverse(
                "study:comprehension_question_study",
                args=[test.slug, 1],
            ),
        )
        side_marker = self.page.locator(".co-heading [data-question-study-button]")
        self.assertEqual(side_marker.get_attribute("aria-pressed"), "true")
        self.assert_no_horizontal_overflow()

        self.page.goto(
            self.live_server_url
            + reverse("study:comprehension_overview")
        )
        self.assertEqual(
            self.page.locator(
                '[data-question-study-mode-count="ecrite"]'
            ).first.inner_text(),
            "1",
        )
        self.page.get_by_role(
            "link",
            name="Questions à étudier",
        ).click()
        self.page.get_by_role(
            "heading",
            name="Questions à étudier",
            exact=True,
        ).wait_for()
        self.assertEqual(
            self.page.locator(".ce-study-library__row").count(),
            1,
        )
        expect(self.page.get_by_role("link", name="Étudier la question 1")).to_be_visible()
        self.assert_no_horizontal_overflow()

        list_marker = self.page.locator(
            '[data-question-study-row="%d"] [data-question-study-button]'
            % first.pk
        )
        with self.page.expect_navigation(wait_until="domcontentloaded"):
            list_marker.click()
        self.page.get_by_role(
            "heading",
            name="Aucune question à étudier",
        ).wait_for()
        self.assertFalse(
            ComprehensionQuestionStudy.objects.filter(
                user=self.user,
            ).exists()
        )
        self.assertEqual(
            self.page.locator(
                '[data-question-study-mode-count="ecrite"]'
            ).first.inner_text(),
            "0",
        )
        self.assertEqual(
            self.page.locator(".ce-study-library__row").count(),
            0,
        )
        self.assert_no_horizontal_overflow()

    def test_oral_attempt_marker_updates_map_and_results_without_reload(self):
        self.disable_service_worker()
        test = factories.make_comprehension_test(
            number=1,
            question_count=2,
            mode=ComprehensionMode.ORALE,
        )
        first = test.questions.get(number=1)

        self.page.goto(
            self.live_server_url
            + reverse("study:comprehension_oral_test", args=[test.slug])
        )
        self.page.get_by_role("button", name="Nouvelle pratique").click()
        self.page.get_by_role("heading", name="Question 1").wait_for()
        marker = self.page.locator(
            ".co-sheet [data-question-study-button]"
        )
        self.assertEqual(marker.get_attribute("aria-pressed"), "false")
        self.assert_no_horizontal_overflow()

        with self.page.expect_response(
            lambda response: "/a-etudier/" in response.url
        ):
            marker.click()
        self.page.wait_for_function(
            "() => document.querySelector("
            "'.co-sheet [data-question-study-button]')"
            ".getAttribute('aria-pressed') === 'true'"
        )
        map_item = self.page.locator(
            '[data-question-study-map="%d"]' % first.pk
        )
        self.assertIn("is-to-study", map_item.get_attribute("class"))
        self.assertIn("à refaire", map_item.get_attribute("aria-label"))
        self.assertIn("Retirer des questions à refaire", marker.get_attribute("aria-label"))
        self.assert_no_horizontal_overflow()

        # Answering keeps the marker: it is question state, not attempt state.
        self.page.locator(".co-choice", has_text="Choix A français 1").click()
        self.page.get_by_text("Bonne réponse").first.wait_for()
        self.assertEqual(
            self.page.locator(
                ".co-sheet [data-question-study-button]"
            ).get_attribute("aria-pressed"),
            "true",
        )

        self.page.get_by_role("link", name="Question suivante : Q2").click()
        self.page.get_by_role("heading", name="Question 2").wait_for()
        question_url = self.page.url
        with self.page.expect_response(
            lambda response: response.url == question_url and response.request.method == "POST"
        ) as answer:
            self.page.locator(".co-choice", has_text="Choix A français 2").click()
        self.assertEqual(answer.value.status, 200)
        expect(self.page).to_have_url(question_url + "?correction=1")
        expect(self.page.locator('[data-eo3-nav="prev"]')).to_have_attribute("href", re.compile(r"\?correction=1$"))
        self.page.reload()
        expect(self.page.locator(".co-verdict")).to_contain_text("Bonne réponse : A")
        self.page.get_by_role("link", name="Voir mes résultats").click()
        self.page.get_by_role("heading", name=test.title).wait_for()
        expect(self.page.locator(".ce-results-hero .home-destination").first).to_have_attribute(
            "href", reverse("study:comprehension_oral_overview"),
        )
        self.assertIn(
            "is-to-study",
            self.page.locator(
                '[data-question-study-map="%d"]' % first.pk
            ).get_attribute("class"),
        )
        results_study_count = self.page.locator(
            "[data-question-study-results-count]"
        )
        self.assertTrue(results_study_count.is_visible())
        self.assertEqual(
            results_study_count.locator(
                "[data-question-study-results-value]"
            ).inner_text(),
            "1",
        )
        review_item = self.page.locator(
            'details[data-question-study-row="%d"]' % first.pk
        )
        self.assertIn("is-to-study", review_item.get_attribute("class"))
        review_item.locator("summary").first.click()
        self.page.set_viewport_size({"width": 320, "height": 568})
        player = review_item.locator("[data-co-audio-reader]").bounding_box()
        self.assertLessEqual(player["height"], 75)
        review_marker = review_item.locator("[data-question-study-button]")
        expect(review_marker).to_have_text("")
        bookmark = review_marker.bounding_box()
        self.assertLessEqual(player["x"] + player["width"], bookmark["x"])
        self.assertAlmostEqual(
            player["y"] + player["height"] / 2, bookmark["y"] + bookmark["height"] / 2, delta=2,
        )
        self.assertEqual(review_marker.get_attribute("aria-pressed"), "true")
        self.assert_no_horizontal_overflow()

        with self.page.expect_response(
            lambda response: "/a-etudier/" in response.url
        ):
            review_marker.click()
        self.page.wait_for_function(
            "() => document.querySelector("
            "'details[data-question-study-row=\"%d\"]"
            " [data-question-study-button]')"
            ".getAttribute('aria-pressed') === 'false'" % first.pk
        )
        self.assertNotIn(
            "is-to-study",
            review_item.get_attribute("class"),
        )
        self.assertNotIn(
            "à refaire",
            self.page.locator(
                '[data-question-study-map="%d"]' % first.pk
            ).get_attribute("aria-label"),
        )
        self.assertFalse(results_study_count.is_visible())
        self.assertFalse(
            ComprehensionQuestionStudy.objects.filter(user=self.user).exists()
        )
        self.assert_no_horizontal_overflow()

        self.page.goto(
            self.live_server_url
            + reverse("study:comprehension_oral_study_list")
        )
        self.page.get_by_text("Aucune question à refaire").wait_for()
        self.assert_no_horizontal_overflow()

    def test_selection_note_pending_paste_blocks_save_and_restores_focus(self):
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: {
                readText: () => new Promise(resolve => {
                  window.__releaseNotePaste = resolve;
                }),
              },
            });
            """
        )
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-note-selection]").click()
        panel = self.page.locator("[data-note-panel]")
        body = panel.locator("[data-note-body]")
        body.fill("Avant ")
        panel.locator("[data-note-paste]").click()
        self.page.wait_for_function(
            "() => typeof window.__releaseNotePaste === 'function'"
        )

        expect(panel.locator("[data-note-save-close]")).to_be_disabled()
        expect(panel.locator("[data-note-save-only]")).to_be_disabled()
        expect(panel.locator("[data-note-paste-close]")).to_be_disabled()
        expect(body).to_have_js_property("readOnly", True)
        self.assertFalse(Annotation.objects.filter(user=self.user).exists())

        self.page.evaluate("window.__releaseNotePaste('texte collé')")
        expect(body).to_have_value("Avant texte collé")
        expect(body).to_have_js_property("readOnly", False)
        expect(panel.locator("[data-note-save-close]")).to_be_enabled()
        expect(panel.locator("[data-note-save-only]")).to_be_enabled()
        expect(panel.locator("[data-note-paste-close]")).to_be_enabled()
        panel.locator("[data-note-cancel]").click()
        expect(panel).to_be_hidden()
        expect(self.page.locator("[data-note-selection]")).to_be_focused()

    def test_translation_queued_positioning_does_not_reopen_closed_panel(self):
        self.context.add_init_script(
            """
            window.Translator = {
              create: () => Promise.resolve({
                translate: text => Promise.resolve("EN: " + text),
              }),
            };
            """
        )
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        self.page.evaluate(
            """
            () => {
              window.__translationFrames = [];
              window.__originalAnimationFrame = window.requestAnimationFrame;
              window.requestAnimationFrame = callback => {
                window.__translationFrames.push(callback);
                return window.__translationFrames.length;
              };
            }
            """
        )
        self.page.locator("[data-translate-selection]").click()
        panel = self.page.locator("[data-translation-panel]")
        expect(panel.locator("[data-translation-result]")).not_to_have_text("")
        self.page.wait_for_function("() => window.__translationFrames.length > 0")
        panel.locator("[data-translation-close]").first.click()
        self.page.evaluate(
            """
            () => {
              window.requestAnimationFrame = window.__originalAnimationFrame;
              window.__translationFrames.splice(0).forEach(callback => callback());
            }
            """
        )
        expect(panel).to_be_hidden()
        expect(self.page.locator("[data-translate-selection]")).to_be_focused()

    def test_stale_translation_note_save_preserves_new_translation_panel(self):
        self.assert_stale_translation_note_save(
            "[data-translation-note]", "Note enregistrée et passage surligné.",
        )

    def test_stale_translation_note_only_save_preserves_new_translation_panel(self):
        self.assert_stale_translation_note_save(
            "[data-translation-note-only]", "Note enregistrée.",
        )

    def assert_stale_translation_note_save(self, selector, saved_message):
        self.context.add_init_script(
            """
            window.Translator = {
              create: () => Promise.resolve({
                translate: text => Promise.resolve("EN: " + text),
              }),
            };
            (() => {
              const originalFetch = window.fetch.bind(window);
              let held = false;
              window.fetch = (url, options) => {
                if (!held && String(options && options.body).includes("kind=note")) {
                  held = true;
                  return new Promise((resolve, reject) => {
                    window.__releaseTranslationNote = () => {
                      originalFetch(url, options).then(resolve, reject);
                    };
                  });
                }
                return originalFetch(url, options);
              };
            })();
            """
        )
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-translate-selection]").click()
        panel = self.page.locator("[data-translation-panel]")
        panel.locator(selector).click()
        self.page.wait_for_function(
            "() => typeof window.__releaseTranslationNote === 'function'"
        )
        expect(panel.locator("[data-translation-note]")).to_be_disabled()
        expect(panel.locator("[data-translation-note-only]")).to_be_disabled()
        panel.locator("[data-translation-close]").first.click()
        self.select_prompt(start=1, end=10)
        self.page.locator("[data-translate-selection]").click()
        new_source = panel.locator("[data-translation-source]").text_content()
        expect(panel.locator("[data-translation-result]")).to_have_text(
            "EN: " + new_source
        )

        self.page.evaluate("window.__releaseTranslationNote()")
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            saved_message,
        )
        expect(panel).to_be_visible()
        expect(panel.locator("[data-translation-source]")).to_have_text(new_source)
        expect(panel.locator("[data-translation-result]")).to_have_text(
            "EN: " + new_source
        )
        expect(panel.locator("[data-translation-note]")).to_be_enabled()
        expect(panel.locator("[data-translation-note-only]")).to_be_enabled()
        self.assertEqual(
            Annotation.objects.filter(user=self.user, kind=AnnotationKind.NOTE).count(),
            1,
        )
        self.assertEqual(
            Annotation.objects.filter(
                user=self.user, kind=AnnotationKind.HIGHLIGHT,
            ).count(),
            int(selector == "[data-translation-note]"),
        )

    def test_stale_highlight_list_does_not_erase_a_new_highlight(self):
        self.context.add_init_script(
            """
            (() => {
              const originalFetch = window.fetch.bind(window);
              let held = false;
              window.fetch = (url, options = {}) => {
                const sourceUrl = document.body.dataset.annotationSourceUrl;
                if (!held && !options.method && sourceUrl && String(url).includes(sourceUrl)) {
                  held = true;
                  return originalFetch(url, options).then(async response => {
                    await response.clone().text();
                    return new Promise(resolve => {
                      window.__releaseHighlightList = () => resolve(response);
                    });
                  });
                }
                return originalFetch(url, options);
              };
            })();
            """
        )
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_function(
            "() => typeof window.__releaseHighlightList === 'function'"
        )
        self.select_prompt(start=0, end=12)
        self.page.locator("[data-highlight-selection]").click()
        mark = self.page.locator("#card-front .prompt-text mark.user-highlight")
        expect(mark).to_have_count(1)
        highlight_id = mark.get_attribute("data-highlight-id")
        source_url = self.page.evaluate("document.body.dataset.annotationSourceUrl")
        with self.page.expect_response(lambda response: source_url in response.url):
            self.page.evaluate("window.__releaseHighlightList()")
        expect(mark).to_have_count(1)
        expect(mark).to_have_attribute("data-highlight-id", highlight_id)
        self.assertTrue(
            Annotation.objects.filter(
                user=self.user, pk=highlight_id, kind=AnnotationKind.HIGHLIGHT
            ).exists()
        )

    def test_translation_recreates_translator_after_persisted_pagehide(self):
        self.context.add_init_script(
            """
            window.__translatorCreates = 0;
            window.__translatorDestroys = 0;
            window.Translator = {
              create: () => {
                window.__translatorCreates += 1;
                let destroyed = false;
                return Promise.resolve({
                  translate: text => destroyed
                    ? Promise.reject(new Error("Translator destroyed"))
                    : Promise.resolve("EN: " + text),
                  destroy: () => {
                    destroyed = true;
                    window.__translatorDestroys += 1;
                  },
                });
              },
            };
            """
        )
        part = factories.make_part("ee")
        task = factories.make_task(part, "tache-1")
        sujet = factories.make_writing_sujet(
            task, versions=("Bonjour tout le monde. Voici ma réponse.",)
        )
        self.page.goto(
            self.live_server_url
            + reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
        )
        self.page.wait_for_load_state("networkidle")
        self.select_prompt(
            start=0, end=12, target=self.page.locator(".t1-response__body").first
        )
        self.page.locator("[data-translate-selection]").click()
        panel = self.page.locator("[data-translation-panel]")
        expect(panel.locator("[data-translation-status-text]")).to_have_text(
            "Translated locally on this device."
        )
        self.page.evaluate(
            """
            () => {
              window.dispatchEvent(new PageTransitionEvent("pagehide", {persisted: true}));
              window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true}));
            }
            """
        )
        self.assertEqual(self.page.evaluate("window.__translatorDestroys"), 1)
        self.page.locator("[data-translate-selection]").evaluate(
            "button => button.click()"
        )
        self.page.wait_for_function("() => window.__translatorCreates === 2")
        expect(panel.locator("[data-translation-status-text]")).to_have_text(
            "Translated locally on this device."
        )

    def test_translation_note_keeps_original_source_when_identical_quote_is_selected(self):
        self.context.add_init_script(
            """
            window.Translator = {
              create: () => Promise.resolve({
                translate: text => Promise.resolve("EN: " + text),
              }),
            };
            """
        )
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")
        self.page.evaluate(
            """
            () => {
              ["canonical", "original"].forEach(version => {
                const root = document.createElement("p");
                root.id = "translation-source-" + version;
                root.dataset.annotationRoot = "";
                root.dataset.annotationSourceKey = "regression:" + version;
                root.textContent = "Bonjour tout le monde.";
                document.getElementById("main").appendChild(root);
              });
            }
            """
        )
        self.select_prompt(
            start=0, end=12, target=self.page.locator("#translation-source-canonical")
        )
        self.page.locator("[data-translate-selection]").click()
        panel = self.page.locator("[data-translation-panel]")
        expect(panel.locator("[data-translation-result]")).to_have_text(
            "EN: Bonjour tout"
        )
        self.select_prompt(
            start=0, end=12, target=self.page.locator("#translation-source-original")
        )
        panel.locator("[data-translation-note]").click()
        expect(self.page.locator("[data-annotation-toast]")).to_have_text(
            "Note enregistrée et passage surligné."
        )
        note = Annotation.objects.get(user=self.user, kind=AnnotationKind.NOTE)
        self.assertEqual(note.quote, "Bonjour tout")
        self.assertEqual(note.source_key, "regression:canonical")
        highlight = Annotation.objects.get(
            user=self.user, kind=AnnotationKind.HIGHLIGHT
        )
        self.assertEqual(highlight.source_key, note.source_key)
        expect(
            self.page.locator("#translation-source-canonical mark.user-highlight")
        ).to_have_count(1)
        expect(
            self.page.locator("#translation-source-original mark.user-highlight")
        ).to_have_count(0)

    def test_prompt_legacy_copy_preserves_keyboard_focus_and_text_selection(self):
        self.context.add_init_script(
            """
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: undefined,
            });
            document.execCommand = command => {
              if (command !== "copy") return false;
              window.__legacyCopiedText = document.activeElement.value;
              return true;
            };
            """
        )
        part = factories.make_part("ee")
        task = factories.make_task(part, "tache-1")
        text = "Bonjour tout le monde. Voici ma réponse."
        sujet = factories.make_writing_sujet(task, versions=(text,))
        self.page.goto(
            self.live_server_url
            + reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
        )
        self.page.wait_for_load_state("networkidle")
        button = self.page.locator(
            '[data-prompt-copy-source="ee-writing-response-content"]'
            '[data-prompt-copy-key="model-1"]'
        )
        button.focus()
        self.select_prompt(
            start=0, end=12, target=self.page.locator(".t1-response__body").first
        )
        button.press("Enter")
        expect(button.locator("[data-prompt-copy-label]")).to_have_text("Copié !")
        expect(button).to_be_focused()
        self.assertEqual(self.page.evaluate("window.__legacyCopiedText"), text)
        self.assertEqual(
            self.page.evaluate("window.getSelection().toString()"), "Bonjour tout"
        )
        expect(button).to_be_enabled()
        self.assertIsNone(button.get_attribute("aria-busy"))

    def test_read_aloud_synchronous_failure_reports_error_and_allows_retry(self):
        self.context.add_init_script(
            """
            window.__failSpeech = true;
            window.__spokenText = "";
            Object.defineProperty(window, "speechSynthesis", {
              configurable: true,
              value: {
                getVoices: () => [],
                addEventListener: () => {},
                cancel: () => {},
                resume: () => {},
                speak: utterance => {
                  if (window.__failSpeech) throw new Error("Speech unavailable");
                  window.__spokenText = utterance.text;
                },
              },
            });
            Object.defineProperty(window, "SpeechSynthesisUtterance", {
              configurable: true,
              value: class {
                constructor(text) { this.text = text; }
              },
            });
            """
        )
        self.page.goto(
            self.live_server_url + reverse("study:review") + "?kind=spine&reset=1"
        )
        self.page.wait_for_load_state("networkidle")
        button = self.page.locator("[data-read-aloud]:visible").first
        button.click()
        expect(button).to_have_attribute("aria-pressed", "false")
        expect(button).to_have_attribute(
            "aria-label", "Lecture indisponible. Réessayez."
        )
        expect(self.page.locator("[data-speech-status]")).to_have_text(
            "Lecture indisponible. Réessayez."
        )
        self.page.evaluate("window.__failSpeech = false")
        button.click()
        self.page.wait_for_function("() => window.__spokenText.length > 0")
        expect(button).to_have_attribute("aria-pressed", "true")
        button.click()
        expect(button).to_have_attribute("aria-pressed", "false")
