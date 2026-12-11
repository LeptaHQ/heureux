"""Opt-in browser coverage for metadata-only Expression navigation."""

import os
from io import StringIO

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.management import call_command
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from . import factories
from .browser_server import BrowserLiveServerThread


class ExpressionNavigationBrowserTests(StaticLiveServerTestCase):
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
        self.user = factories.make_user("expression-browser")
        for part in ("eo", "ee"):
            for number in (1, 2, 3):
                task = factories.make_task(factories.make_part(part), f"tache-{number}")
                task.subtitle = (
                    "Comparer des points de vue puis présenter et défendre sa propre opinion"
                    if number == 3 else f"Practice task {number}"
                )
                task.save(update_fields=["subtitle"])
            factories.make_spine_card(user=self.user, theme=factories.make_theme(f"{part}-landing", task=task))
        self.client.force_login(self.user)

    def context(self, javascript=True):
        context = self.browser.new_context(
            viewport={"width": 390, "height": 844},
            java_script_enabled=javascript, service_workers="block",
        )
        context.add_cookies([{
            "name": "sessionid", "value": self.client.cookies["sessionid"].value,
            "url": self.live_server_url,
        }])
        self.addCleanup(context.close)
        return context

    def test_navigation_has_no_statistics_or_background_request_with_or_without_javascript(self):
        for javascript in (False, True):
            context = self.context(javascript=javascript)
            for path in (reverse("study:expression"), "/expression/orale/", "/expression/ecrite/"):
                with self.subTest(javascript=javascript, path=path):
                    page = context.new_page()
                    batches = []
                    page.on("request", lambda request: batches.append(request.url) if "?stats=1" in request.url else None)
                    page.goto(self.live_server_url + path)
                    links = page.locator("a.home-destination")
                    expect(links.first).to_be_visible()
                    links.first.focus()
                    self.assertEqual(page.locator(":focus").get_attribute("href"), links.first.get_attribute("href"))
                    expect(page.locator(".area-hero__metrics, .progress, [data-expression-stats]")).to_have_count(0)
                    self.assertNotIn("en chargement", page.locator("main").inner_text())
                    self.assertEqual(batches, [])
                    page.close()

    def test_green_theme_arrows_connect_boundary_subjects_at_mobile_and_desktop_widths(self):
        call_command("import_content", stdout=StringIO())
        directory = self.client.get(reverse("study:task_browse", args=["ee", "tache-2"]))
        current, following = directory.context["categories"][:2]
        last, first = current["sujets"][-1]["sujet"], following["sujets"][0]["sujet"]
        end_url = reverse("study:writing_sujet_detail", args=["ee", "tache-2", last.pk])
        previous_start_url = reverse(
            "study:writing_sujet_detail", args=["ee", "tache-2", current["sujets"][0]["sujet"].pk],
        )
        start_url = reverse("study:writing_sujet_detail", args=["ee", "tache-2", first.pk])
        for javascript in (False, True):
            page = self.context(javascript=javascript).new_page()
            page.emulate_media(color_scheme="light")
            for width in (320, 1280):
                with self.subTest(javascript=javascript, width=width):
                    page.set_viewport_size({"width": width, "height": 900})
                    page.goto(self.live_server_url + end_url)
                    nav = page.locator(".prompt-nav").first
                    forward = nav.locator(".prompt-nav__link--next")
                    expect(forward).to_have_attribute("href", start_url)
                    expect(forward).to_have_class("prompt-nav__link prompt-nav__link--next prompt-nav__link--theme")
                    expect(forward.locator(".prompt-nav__icon")).to_have_css("color", "rgb(35, 122, 75)")
                    expect(forward).to_have_accessible_name(f"Thème suivant : {following['label']} · premier sujet")
                    expect(nav.locator(".prompt-nav__link--previous")).not_to_have_class(
                        "prompt-nav__link prompt-nav__link--previous prompt-nav__link--theme",
                    )
                    forward.click()
                    expect(page).to_have_url(self.live_server_url + start_url)
                    backward = nav.locator(".prompt-nav__link--previous")
                    expect(backward).to_have_attribute("href", previous_start_url)
                    expect(backward.locator(".prompt-nav__icon")).to_have_css("color", "rgb(35, 122, 75)")
                    expect(backward).to_have_accessible_name(f"Thème précédent : {current['label']} · premier sujet")
                    backward.click()
                    expect(page).to_have_url(self.live_server_url + previous_start_url)
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
            page.close()

    def test_task_cards_match_the_hub_layout_with_a_saved_table_preference(self):
        context = self.context()
        context.add_init_script("localStorage.setItem('collectionViewMode', 'table')")
        page = context.new_page()
        for width in (320, 390, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            page.goto(self.live_server_url + reverse("study:expression"))
            hub_spacing = page.locator("a.home-destination").first.evaluate(
                "el => [getComputedStyle(el).padding, getComputedStyle(el).minHeight]"
            )
            for part in ("orale", "ecrite"):
                with self.subTest(width=width, part=part):
                    page.goto(f"{self.live_server_url}/expression/{part}/")
                    cards = page.locator("a[data-expression-task]")
                    expect(cards).to_have_count(3)
                    icon_colors = cards.locator(".home-destination__icon .ui-icon").evaluate_all(
                        "icons => icons.map(icon => getComputedStyle(icon).color)"
                    )
                    self.assertEqual(len(set(icon_colors)), 3)
                    bounds = []
                    for card in cards.all():
                        self.assertEqual(card.evaluate(
                            "el => [getComputedStyle(el).padding, getComputedStyle(el).minHeight]"
                        ), hub_spacing)
                        expect(card.locator(".home-destination__copy > span")).to_be_visible()
                        expect(card.locator(".home-destination__arrow")).to_be_visible()
                        bounds.append(card.bounding_box())
                    if width == 1280:
                        self.assertAlmostEqual(bounds[0]["y"], bounds[1]["y"], delta=1)
                        self.assertGreater(bounds[2]["y"], bounds[1]["y"])
                        cards.first.hover()
                        expect(cards.first.locator(".home-destination__icon")).not_to_have_css(
                            "background-color", "rgba(0, 0, 0, 0)",
                        )
                    else:
                        self.assertGreater(bounds[1]["y"], bounds[0]["y"])
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width,
                    )
                    self.assertEqual(page.evaluate("localStorage.getItem('collectionViewMode')"), "table")
                    expect(page.locator(".progress, .deck__meta")).to_have_count(0)

    def test_simulation_uses_the_shared_task_links_with_its_own_formats_and_destinations(self):
        page = self.context().new_page()
        tracks = (
            ("ee", ("60–120 mots", "120–180 mots", "120–180 mots"), "ee1_subject_picker"),
            ("eo", ("2 min + 3 min 30", "4 min 30 · sans préparation"), "eo2_topic_picker"),
        )
        for width in (320, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            for part, formats, picker in tracks:
                with self.subTest(width=width, part=part):
                    page.goto(self.live_server_url + reverse("study:simulation_track", args=[part]))
                    links = page.locator(".home-destinations").get_by_role("link")
                    expect(links).to_have_count(len(formats))
                    for link, format_label in zip(links.all(), formats):
                        expect(link).to_contain_text(format_label)
                    first, second = links.first.bounding_box(), links.nth(1).bounding_box()
                    if width == 1280:
                        self.assertAlmostEqual(first["y"], second["y"], delta=1)
                        if len(formats) == 3:
                            self.assertGreater(links.last.bounding_box()["y"], second["y"])
                    else:
                        self.assertGreater(second["y"], first["y"])
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                    links.first.focus()
                    expect(links.first.locator(".home-destination__arrow")).to_be_visible()
                    page.keyboard.press("Enter")
                    expect(page).to_have_url(self.live_server_url + reverse(f"study:{picker}"))

    def test_task_overview_shortcuts_reuse_hub_links_with_or_without_javascript(self):
        call_command("import_content", stdout=StringIO())
        destinations = (
            ("eo", "tache-2", (
                ("Vocabulaire par thème", reverse("study:tache_two_theme_vocabulary")),
                ("Sujets", reverse("study:task_browse", args=["eo", "tache-2"])),
            )),
            ("eo", "tache-3", (
                ("Sujets", reverse("study:task_browse", args=["eo", "tache-3"])),
            )),
            *(
                ("ee", f"tache-{number}", (
                    ("Sujets", reverse("study:task_browse", args=["ee", f"tache-{number}"])),
                    ("Formulations", reverse(f"study:{prefix}_formulations")),
                ))
                for number, prefix in ((1, "ee_tache_one"), (2, "ee_tache_two"), (3, "ee"))
            ),
        )
        for javascript in (False, True):
            context = self.context(javascript=javascript)
            context.add_init_script("localStorage.setItem('collectionViewMode', 'table')")
            page = context.new_page()
            for width in (320, 390, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                page.goto(self.live_server_url + reverse("study:expression"))
                hub_spacing = page.locator("a.home-destination").first.evaluate(
                    "el => [getComputedStyle(el).padding, getComputedStyle(el).minHeight]"
                )
                for part, task, choices in destinations:
                    with self.subTest(javascript=javascript, width=width, part=part, task=task):
                        page.goto(self.live_server_url + reverse("study:task_detail", args=[part, task]))
                        links = page.locator(".home-destinations > a[data-task-choice]")
                        expect(links).to_have_count(len(choices))
                        for link, (title, url) in zip(links.all(), choices):
                            expect(link).to_have_accessible_name(title)
                            expect(link).to_have_attribute("href", url)
                            expect(link.locator(".home-destination__icon")).to_be_visible()
                            expect(link.locator(".home-destination__copy > span")).to_be_visible()
                            expect(link.locator(".home-destination__arrow")).to_be_visible()
                            self.assertEqual(link.evaluate(
                                "el => [getComputedStyle(el).padding, getComputedStyle(el).minHeight]"
                            ), hub_spacing)
                        if len(choices) > 1:
                            first, second = links.first.bounding_box(), links.last.bounding_box()
                            if width == 1280:
                                self.assertAlmostEqual(first["y"], second["y"], delta=1)
                            else:
                                self.assertGreater(second["y"], first["y"])
                        expect(page.locator(
                            ".task-choice-card, .tache-two-overview-panel, .progress-summary"
                        )).to_have_count(0)
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                        links.first.focus()
                        expect(links.first).to_be_focused()
                        page.keyboard.press("Enter")
                        expect(page).to_have_url(self.live_server_url + choices[0][1])
