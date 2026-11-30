"""Opt-in browser coverage using the project's existing Playwright setup."""

import os

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from study.models import Annotation, MemoryQuestionProgress, SubjectRetry
from . import factories
from .formulation_fixtures import formulation_catalog, mock_catalog


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class FormulationBrowserTests(StaticLiveServerTestCase):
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
        self.user = factories.make_user()
        self.task = factories.make_task(factories.make_part("ee"))
        theme = factories.make_theme("ee-tache-3-education", task=self.task)
        response = factories.make_response(theme=theme)
        self.catalog = formulation_catalog(response.content_key)
        self.mocks = mock_catalog(self.catalog)
        self.addCleanup(self.mocks.close)
        self.client.force_login(self.user)
        self.url = self.live_server_url + reverse("study:ee_formulations")

    def context(self, javascript=True):
        context = self.browser.new_context(
            viewport={"width": 390, "height": 844}, java_script_enabled=javascript,
            service_workers="block",
        )
        context.add_cookies([{
            "name": "sessionid", "value": self.client.cookies["sessionid"].value,
            "url": self.live_server_url,
        }])
        self.addCleanup(context.close)
        return context

    def test_list_copy_keyboard_recall_and_mobile_layout(self):
        context = self.context()
        context.add_init_script("""
            Object.defineProperty(navigator, "clipboard", {
              value: { writeText: async text => { window.copiedFormulation = text; } }
            });
        """)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(self.url)
        expect(page.locator(".formulation-directory-table")).to_have_count(2)
        expect(page.locator(".formulation-list")).to_have_count(0)
        subdivision = page.locator(
            '[data-formulation-subdivision]',
            has_text="Affirmation",
        )
        subdivision.locator("summary").click()
        expect(
            subdivision.locator("[data-formulation-topic-row] a"),
        ).to_have_count(2)
        with context.expect_page() as popup:
            subdivision.locator("[data-formulation-topic-row] a").first.click()
        page = popup.value
        page.wait_for_load_state()
        expect(page.locator(".formulation-entry-lesson")).to_be_visible()
        expect(page.locator(".formulation-list")).to_have_count(0)
        expect(page.locator(".formulation-topic-sidebar")).to_have_count(0)
        expect(page.locator("[data-formulation-practice]")).to_have_count(0)
        page.locator("[data-prompt-copy]").first.click()
        self.assertEqual(page.evaluate("window.copiedFormulation"), self.catalog.entries[0].french)
        original_url = page.url
        page.get_by_role(
            "checkbox", name="Marquer comme apprise", exact=False,
        ).click()
        expect(page.get_by_role(
            "checkbox", name="Remettre à apprendre", exact=False,
        )).to_be_visible()
        self.assertEqual(page.url, original_url)
        for width in (320, 390, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            self.assertTrue(page.evaluate(
                "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"
            ))
        layout = page.locator(".formulation-entry-page").evaluate("""
            element => {
              const parent = element.parentElement;
              const parentStyle = getComputedStyle(parent);
              const expectedWidth = parent.clientWidth
                - parseFloat(parentStyle.paddingLeft)
                - parseFloat(parentStyle.paddingRight);
              return {
                width: element.getBoundingClientRect().width,
                expectedWidth,
                transform: getComputedStyle(element).transform,
              };
            }
        """)
        self.assertAlmostEqual(layout["width"], layout["expectedWidth"], delta=1)
        self.assertEqual(layout["transform"], "none")
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(self.live_server_url + reverse(
            "study:ee_formulation_function", args=["affirmation"],
        ))
        expect(page.get_by_role("link", name="Pratiquer cette subdivision")).to_have_count(0)
        lessons = page.locator(".formulation-list > li")
        expect(lessons).to_have_count(2)
        lesson = lessons.nth(1)
        example = lesson.locator("blockquote")
        expect(example).to_be_hidden()
        lesson.locator("summary").press("Enter")
        expect(example).to_have_text(self.catalog.entries[1].example)
        french = lesson.locator('button[data-recall-column="french"]')
        french.press("Space")
        expect(french).to_have_attribute("aria-pressed", "true")
        self.assertTrue(page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"
        ))
        lesson.get_by_role("checkbox", name="Marquer comme apprise", exact=False).click()
        expect(lesson.get_by_role("checkbox", name="Remettre à apprendre", exact=False)).to_be_visible()
        self.assertTrue(MemoryQuestionProgress.objects.filter(
            user=self.user, question_key=self.catalog.entries[1].content_key,
        ).exists())
        self.assertEqual(errors, [])

    def test_no_javascript_filters_disclosure_and_progress(self):
        page = self.context(javascript=False).new_page()
        page.goto(
            self.live_server_url
            + reverse("study:ee_formulation_function", args=["affirmation"])
        )
        page.get_by_role("searchbox", name="Rechercher").fill("PREVENTION")
        page.get_by_role("button", name="Rechercher", exact=True).click()
        expect(page.locator("#formulation-results-title")).to_have_text("2 formulations")
        lessons = page.locator(".formulation-list > li")
        first = lessons.first
        expect(first.locator("blockquote")).to_be_hidden()
        first.locator("summary").click()
        expect(first.locator("blockquote")).to_be_visible()
        first.get_by_role("checkbox", name="Marquer comme apprise", exact=False).click()
        self.assertIn("q=PREVENTION", page.url)
        expect(first.get_by_role("checkbox", name="Remettre à apprendre", exact=False)).to_be_visible()
        expect(lessons.nth(1).get_by_role("checkbox", name="Marquer comme apprise", exact=False)).to_be_visible()
        bookmark = first.get_by_role("button", name="À refaire", exact=False)
        bookmark.click()
        self.assertIn("q=PREVENTION", page.url)
        expect(bookmark).to_have_attribute("aria-pressed", "true")
        expect(first.get_by_role("checkbox")).to_have_attribute("aria-checked", "true")

    def test_lesson_actions_are_compact_persistent_and_bookmarks_do_not_mark_learned(self):
        page = self.context().new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        entry = self.catalog.entries[0]
        page.goto(self.live_server_url + reverse("study:ee_formulation_entry", args=[entry.slug]))
        original_url = page.url
        control = page.locator(".formulation-entry-progress .subject-progress-control")
        bookmark = control.get_by_role("button", name="À refaire", exact=False)
        completed = control.get_by_role("checkbox")
        expect(bookmark).to_have_attribute("aria-pressed", "false")
        expect(completed).to_have_attribute("aria-checked", "false")
        expect(page.get_by_text("Je sais reproduire et adapter", exact=False)).to_have_count(0)
        for width in (320, 390, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            button_limit = page.evaluate("2.4 * parseFloat(getComputedStyle(document.documentElement).fontSize)")
            for button in (bookmark, completed):
                bounds = button.bounding_box()
                self.assertAlmostEqual(bounds["width"], bounds["height"], delta=1)
                self.assertLessEqual(bounds["width"], button_limit + 1)
                self.assertEqual(button.inner_text().strip(), "")
                expect(button.locator(".ui-icon")).to_be_visible()
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
        bookmark.focus()
        bookmark.press("Enter")
        expect(bookmark).to_have_attribute("aria-pressed", "true")
        expect(bookmark).not_to_have_attribute("aria-busy", "true")
        expect(bookmark).to_have_attribute("title", "Retirer des formulations à refaire")
        self.assertTrue(SubjectRetry.objects.filter(
            user=self.user, formulation_key=entry.content_key,
        ).exists())
        self.assertFalse(MemoryQuestionProgress.objects.filter(
            user=self.user, question_key=entry.content_key,
        ).exists())
        expect(completed).to_have_attribute("aria-checked", "false")
        expect(page.locator("[data-formulation-status]")).to_have_text("À apprendre")
        completed.press("Space")
        expect(completed).to_have_attribute("aria-checked", "true")
        expect(page.locator("[data-formulation-status]")).to_have_text("Apprise")
        expect(completed.locator(".ui-icon")).to_be_visible()
        self.assertEqual(page.url, original_url)
        page.reload()
        expect(bookmark).to_have_attribute("aria-pressed", "true")
        expect(completed).to_have_attribute("aria-checked", "true")
        bookmark.click()
        expect(bookmark).to_have_attribute("aria-pressed", "false")
        expect(bookmark).not_to_have_attribute("aria-busy", "true")
        expect(completed).to_have_attribute("aria-checked", "true")
        self.assertEqual(errors, [])

    def test_failed_lesson_actions_show_errors_without_losing_saved_state(self):
        page = self.context().new_page()
        page.goto(self.live_server_url + reverse(
            "study:ee_formulation_entry", args=[self.catalog.entries[0].slug],
        ))
        bookmark = page.locator(".formulation-entry-progress .subject-retry button")
        completed = page.locator("[data-formulation-progress-button]")
        toast = page.locator("[data-formulation-progress-toast]")
        page.route("**/a-refaire/", lambda route: route.fulfill(
            status=503, content_type="application/json", body='{"error":"Réessayez plus tard."}',
        ))
        bookmark.click()
        expect(toast).to_have_text("Réessayez plus tard.")
        expect(bookmark).to_have_attribute("aria-pressed", "false")
        expect(bookmark).to_be_enabled()
        expect(bookmark.locator(".ui-icon")).to_be_visible()
        page.route("**/progression/**", lambda route: route.fulfill(
            status=503, content_type="application/json", body='{"error":"Progression indisponible."}',
        ))
        completed.click()
        expect(toast).to_have_text("Progression indisponible.")
        expect(completed).to_have_attribute("aria-checked", "false")
        expect(completed).to_be_enabled()
        expect(completed.locator(".ui-icon")).to_be_visible()

    def test_language_checkmark_updates_without_navigation_and_persists(self):
        page = self.context().new_page()
        page.goto(self.live_server_url + reverse(
            "study:ee_formulation_language", args=["education"],
        ))
        original_url = page.url
        checkmark = page.get_by_role(
            "checkbox", name="Marquer comme apprise", exact=False,
        ).first
        expect(checkmark).to_have_attribute("aria-checked", "false")
        checkmark.click()
        checkmark = page.get_by_role(
            "checkbox", name="Remettre à apprendre", exact=False,
        ).first
        expect(checkmark).to_have_attribute("aria-checked", "true")
        expect(page.locator(".tache-two-subject-detail__meta")).to_contain_text(
            "1/",
        )
        self.assertEqual(page.url, original_url)
        page.reload()
        expect(page.get_by_role(
            "checkbox", name="Remettre à apprendre", exact=False,
        ).first).to_have_attribute("aria-checked", "true")

    def test_language_vocabulary_blurs_french_and_english_independently(self):
        page = self.context().new_page()
        page.goto(self.live_server_url + reverse(
            "study:ee_formulation_language", args=["education"],
        ))
        controls = page.locator("[data-formulation-language-recall]")
        french_button = controls.locator('[data-recall-column="french"]')
        english_button = controls.locator('[data-recall-column="english"]')
        first_row = page.locator("[data-formulation-language-row]").first
        french_cells = first_row.locator('[data-recall-cell="french"]')
        english_cell = first_row.locator('[data-recall-cell="english"]')

        expect(controls).to_be_visible()
        expect(french_cells).not_to_have_count(0)
        expect(english_cell).to_have_count(1)

        french_button.click()
        expect(french_button).to_have_attribute("aria-pressed", "true")
        expect(english_button).to_have_attribute("aria-pressed", "false")
        self.assertTrue(all(
            value != "none"
            for value in french_cells.locator(
                "[data-recall-content]",
            ).evaluate_all(
                "elements => elements.map("
                "element => getComputedStyle(element).filter"
                ")"
            )
        ))
        self.assertEqual(
            english_cell.locator("[data-recall-content]").evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )

        french_cells.first.click()
        self.assertTrue(all(
            value == "none"
            for value in french_cells.locator(
                "[data-recall-content]",
            ).evaluate_all(
                "elements => elements.map("
                "element => getComputedStyle(element).filter"
                ")"
            )
        ))

        english_button.click()
        expect(french_button).to_have_attribute("aria-pressed", "false")
        expect(english_button).to_have_attribute("aria-pressed", "true")
        self.assertNotEqual(
            english_cell.locator("[data-recall-content]").evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )
        english_cell.press("Enter")
        self.assertEqual(
            english_cell.locator("[data-recall-content]").evaluate(
                "element => getComputedStyle(element).filter"
            ),
            "none",
        )

    def test_highlight_updates_lesson_status_without_navigation(self):
        page = self.context().new_page()
        page.goto(self.live_server_url + reverse(
            "study:ee_formulation_entry",
            args=[self.catalog.entries[0].slug],
        ))
        status = page.locator("[data-formulation-status]")
        expect(status).to_have_text("À apprendre")
        original_url = page.url
        page.locator(".formulation-entry-focus__text").evaluate("""
            element => {
              const selection = window.getSelection();
              const range = document.createRange();
              range.selectNodeContents(element);
              selection.removeAllRanges();
              selection.addRange(range);
              element.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
            }
        """)
        page.locator("[data-highlight-selection]").click()
        expect(status).to_have_text("En cours")
        expect(status).to_have_class(
            "progress-status progress-status--active",
        )
        self.assertEqual(page.url, original_url)
        self.assertTrue(Annotation.objects.filter(
            user=self.user,
            source_key=self.catalog.entries[0].content_key,
        ).exists())
        page.reload()
        expect(page.locator("[data-formulation-status]")).to_have_text(
            "En cours",
        )
