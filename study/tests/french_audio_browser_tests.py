from io import BytesIO, StringIO
from dataclasses import asdict, replace
import json
import os
import re
from urllib.parse import parse_qs, urlsplit
import wave
from unittest.mock import patch

import httpx

from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from study.expression.eo.tache_3.audio import NarrationError, narration_spec, word_timings
from study.audio.french import resolve_sources, speech_spec
from study.models import (
    Card, CardType, ComprehensionQuestion, EO3Narration, FrenchNarration, FrenchNarrationBudget,
    PersonalResponse, PersonalTaskResponse, PersonalWritingResponse, Prompt,
)
from study.navigation.routing import prompt_detail_url, review_url
from study.expression.eo.tache_3.responses import reviewed_model

from . import factories
from .browser_server import BrowserLiveServerThread
from .test_french_audio import SETTINGS, listening_mp3, working_listening_recording
from .test_eo3_audio import AUDIO, AUDIO_PIN, TIMING, timed_upstream, upstream
from .test_saved_audio import ee3_audio_prompt, saved_writing_take
from .test_voice_previews import PUBLIC_CLIPS


LOCAL_SPEECH = """
window.__spoken = [];
window.__utterances = [];
window.__voiceHandlers = [];
window.__speechCancels = 0;
const synthesis = {
  getVoices: () => [
    {name: "Audrey Premium", voiceURI: "local-fr", lang: "fr-FR", localService: true},
    {name: "Google French", voiceURI: "remote-fr", lang: "fr-FR", localService: false}
  ],
  addEventListener(name, handler) { if (name === "voiceschanged") window.__voiceHandlers.push(handler); },
  cancel() { window.__speechCancels += 1; }, resume() {},
  speak(utterance) {
    window.__utterances.push(utterance);
    window.__spoken.push({text: utterance.text, rate: utterance.rate, voice: utterance.voice && utterance.voice.name});
  }
};
Object.defineProperty(window, "speechSynthesis", {value: synthesis, configurable: true});
Object.defineProperty(window, "SpeechSynthesisUtterance", {
  value: class { constructor(text) { this.text = text; } }, configurable: true
});
"""


@override_settings(
    **SETTINGS, PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class FrenchAudioBrowserTests(StaticLiveServerTestCase):
    server_thread_class = BrowserLiveServerThread

    @classmethod
    def setUpClass(cls):
        cls.previous_async_unsafe = os.environ.get("DJANGO_ALLOW_ASYNC_UNSAFE")
        os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
        super().setUpClass()
        cls.playwright = sync_playwright().start()
        cls.browser = getattr(cls.playwright, os.environ.get("PLAYWRIGHT_BROWSER", "chromium")).launch()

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
        self.user = factories.make_user("reader-browser")
        self.client.force_login(self.user)
        self.context = self.browser.new_context(
            viewport={"width": 390, "height": 844}, is_mobile=True,
            has_touch=True, service_workers="block",
        )
        self.context.add_cookies([{
            "name": settings.SESSION_COOKIE_NAME,
            "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
            "url": self.live_server_url,
        }])
        self.context.add_init_script(LOCAL_SPEECH)
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.requests = []
        self.page.on("request", lambda request: self.requests.append(request.url))
        self.resolve_path = reverse("study:french_audio_resolve")
        self.voices_path = reverse("study:french_audio_voices")
        self.voice_catalogue = {"default": None, "voices": []}
        self.voice_lookups = {}

        def serve_voices(route):
            ids = parse_qs(urlsplit(route.request.url).query).get("voice_id")
            route.fulfill(json={"voice": self.voice_lookups.get(ids[0])} if ids else self.voice_catalogue)

        self.page.route(self.live_server_url + self.voices_path + "**", serve_voices)
        buffer = BytesIO()
        with wave.open(buffer, "wb") as recording:
            recording.setnchannels(1)
            recording.setsampwidth(2)
            recording.setframerate(8000)
            recording.writeframes(b"\x00\x00" * 8000 * 20)
        self.page.route(
            re.compile(r".*/audio/francais/[0-9a-f]{64}/$"),
            lambda route: route.fulfill(body=buffer.getvalue(), content_type="audio/wav"),
        )
        self.page.route(
            re.compile(r".*/expression/orale/tache-3/audio/[^/]+/[0-9a-f]{64}/$"),
            lambda route: route.fulfill(body=buffer.getvalue(), content_type="audio/wav"),
        )
        self.silent_audio = audio = buffer.getvalue()

        def serve_preview(route):
            wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", route.request.headers.get("range", ""))
            headers = {"Accept-Ranges": "bytes"}
            if wanted:
                start = int(wanted[1])
                stop = min(int(wanted[2]) + 1, len(audio)) if wanted[2] else len(audio)
                headers["Content-Range"] = f"bytes {start}-{stop - 1}/{len(audio)}"
                route.fulfill(status=206, headers=headers, body=audio[start:stop], content_type="audio/wav")
            else:
                route.fulfill(headers=headers, body=audio, content_type="audio/wav")

        self.page.route(PUBLIC_CLIPS + "**", serve_preview)

    def tearDown(self):
        self.assertFalse(self.errors, self.errors)
        self.context.close()

    def enter_audio_pin(self, value=AUDIO_PIN):
        dialog = self.page.locator("[data-audio-pin-dialog]")
        expect(dialog).to_be_visible()
        expect(dialog.locator("[data-audio-pin-input]")).to_have_attribute("type", "password")
        dialog.locator("[data-audio-pin-input]").fill(value)
        dialog.get_by_role("button", name="Autoriser et générer l'audio", exact=True).click()

    def play_voice_preview(self, dialog, button, url):
        preview = dialog.locator("[data-audio-voice-preview]")
        button.click()
        expect(button).to_have_attribute("aria-pressed", "true")
        expect(preview).to_have_attribute("src", url)
        self.page.wait_for_function("() => document.querySelector('[data-audio-voice-preview]').currentTime > 0")
        return preview

    def cached_theme(self, ready=(), journal=False):
        call_command("import_content", stdout=StringIO())
        representatives = {}
        for prompt in Prompt.objects.filter(
            theme__slug="culture", is_active=True, response__is_active=True,
        ).select_related("response", "theme__task__part").order_by(
            "family__order", "family__name", "number", "pk",
        ):
            representatives.setdefault(prompt.response_id, prompt)
        prompts = list(representatives.values())
        specs = {}
        for index in ready:
            spec = narration_spec(reviewed_model(prompts[index].response, prompts[index]))
            specs[index] = spec
            EO3Narration.objects.create(
                fingerprint=spec.fingerprint, group=spec.group, voice_id=spec.voice_id,
                model_id=spec.model_id, audio=AUDIO,
            )
            if journal:
                FrenchNarration.objects.create(
                    pk=spec.fingerprint, target_group=spec.group, text=spec.text,
                    voice_id=spec.voice_id, model_id=spec.model_id, status="ready",
                )
        return prompts, specs

    def edit_cached_prompt(self, prompt):
        content = reviewed_model(prompt.response, prompt).response
        PersonalResponse.objects.create(
            user=self.user, response=prompt.response, source_prompt=prompt,
            position_claire="Une introduction personnelle modifiée.",
            arguments=[asdict(argument) for argument in content.arguments],
            nuance=content.nuance, conclusion=content.conclusion,
        )

    def cached_audio(self, spec, seconds):
        buffer = BytesIO()
        with wave.open(buffer, "wb") as recording:
            recording.setnchannels(1)
            recording.setsampwidth(2)
            recording.setframerate(8000)
            recording.writeframes(b"\x00\x00" * 8000 * seconds)
        audio = buffer.getvalue()

        def serve_audio(route):
            requested = re.fullmatch(r"bytes=(\d+)-(\d*)", route.request.headers.get("range", ""))
            headers = {"Accept-Ranges": "bytes"}
            body, status = audio, 200
            if requested:
                start = int(requested[1])
                end = min(int(requested[2]) if requested[2] else len(audio) - 1, len(audio) - 1)
                headers["Content-Range"] = f"bytes {start}-{end}/{len(audio)}"
                body, status = audio[start:end + 1], 206
            route.fulfill(status=status, headers=headers, body=body, content_type="audio/wav")

        self.page.route(re.compile(r".*/" + spec.fingerprint + r"/$"), serve_audio)

    def writing(self, task="tache-1"):
        task = factories.make_task(factories.make_part("ee"), task)
        sujet = factories.make_writing_sujet(task, versions=("Bonjour, je vous invite à découvrir ma ville.",))
        self.page.goto(self.live_server_url + reverse(
            "study:writing_sujet_detail", args=["ee", task.slug, sujet.pk],
        ))
        return sujet

    def private_presentation(self):
        task = factories.make_task(factories.make_part("eo"), "tache-1")
        PersonalTaskResponse.objects.create(
            user=self.user, task=task, body="Bonjour, voici ma présentation privée.",
        )
        self.page.goto(self.live_server_url + reverse("study:eo_tache_one_response"))

    def cache(self, selector="[data-read-aloud-text]", selected=None):
        sources = self.page.locator(selector).evaluate_all("""nodes => nodes.map(node => ({
            grant: node.dataset.speechGrant
        }))""")
        if selected:
            for source in sources:
                source["text"] = selected
        text, owner = resolve_sources(sources, self.user.pk, consent=True)
        spec = speech_spec(text, owner)
        FrenchNarration.objects.get_or_create(
            fingerprint=spec.fingerprint, defaults={
                "owner_id": owner, "requested_by": self.user, "text": text,
                "voice_id": spec.voice_id, "model_id": spec.model_id,
                "status": "ready", "audio": b"ID3-test",
            },
        )
        return spec

    def finish_native_reading(self):
        self.page.evaluate("""() => {
          for (let count = 0; count < 200; count += 1) {
            const utterance = window.__utterances.at(-1);
            const before = window.__utterances.length;
            if (!utterance || !utterance.onend) break;
            utterance.onend();
            if (window.__utterances.length === before) break;
          }
        }""")

    def assert_no_general_audio_requests(self):
        self.assertFalse(any(self.resolve_path in url for url in self.requests))
        self.assertEqual(self.page.locator(
            "[data-narrator-natural], [data-narrator-request], [data-narrator-consent]",
        ).count(), 0)

    def set_narrator_speed(self, value):
        narrator = self.page.locator("[data-narrator]")
        narrator.locator("[data-eo3-speed-toggle]").click()
        narrator.locator(f'[data-eo3-speed="{value}"]').click()

    def select(self, selector, text):
        self.page.locator(selector).evaluate("""(node, text) => {
          const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
          let child;
          while ((child = walker.nextNode())) {
            const start = child.textContent.indexOf(text);
            if (start < 0) continue;
            const range = document.createRange();
            range.setStart(child, start); range.setEnd(child, start + text.length);
            const selection = window.getSelection();
            selection.removeAllRanges(); selection.addRange(range);
            return;
          }
          throw new Error("Missing selection fixture");
        }""", text)
        expect(self.page.locator("[data-read-selection]")).to_be_visible()

    def test_ee_one_and_two_use_browser_voice_even_with_cached_audio_and_support_transport_controls(self):
        for task in ("tache-1", "tache-2"):
            self.writing(task)
            self.cache()
            self.page.locator(".writing-response-controls [data-read-aloud]").first.click()
            self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 0.85)
            before = self.page.evaluate("__spoken.length")
            self.page.locator("[data-narrator-toggle]").click()
            expect(self.page.locator("[data-narrator-status]")).to_have_text("Lecture en pause.")
            self.set_narrator_speed("2")
            self.page.locator("[data-narrator-toggle]").click()
            self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 2)
            self.assertEqual(self.page.evaluate("__spoken.length"), before + 1)
            self.page.locator("[data-narrator-restart]").click()
            self.assertEqual(self.page.evaluate("__spoken.length"), before + 2)
            self.assert_no_general_audio_requests()
            self.page.locator("[data-narrator-close]").click()
            self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            # A new page starts at the requested slow default, not synthesis slowdown.

    def test_narrator_uses_compact_icon_controls_and_the_shared_speed_grid(self):
        self.private_presentation()
        self.page.get_by_role("button", name="Lire ma présentation en français").click()
        narrator = self.page.locator("[data-narrator]")
        toggle = narrator.locator("[data-narrator-toggle]")
        speed = narrator.locator("[data-eo3-speed-toggle]")
        menu = narrator.get_by_role("menu")
        expect(narrator.locator("select")).to_have_count(0)
        expect(toggle).to_have_accessible_name("Pause")
        expect(toggle).to_have_attribute("aria-pressed", "true")
        expect(narrator.locator("[data-narrator-pause-icon]")).to_be_visible()
        toggle.click()
        expect(toggle).to_have_accessible_name("Lecture")
        expect(narrator.locator("[data-narrator-play-icon]")).to_be_visible()
        for value in ("0.5", "0.6", "0.75", "0.85", "1", "1.25", "1.5", "1.75", "2"):
            self.set_narrator_speed(value)
            expect(narrator.locator(f'[data-eo3-speed="{value}"]')).to_have_attribute("aria-checked", "true")
            expect(speed).to_be_focused()
            expect(menu).to_be_hidden()
        toggle.click()
        self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 2)

        for theme in ("light", "dark"):
            self.page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
            for width in (320, 390, 1280):
                with self.subTest(theme=theme, width=width):
                    self.page.set_viewport_size({"width": width, "height": 844})
                    speed.focus()
                    speed.press("Enter")
                    expect(menu).to_be_visible()
                    expect(menu.get_by_role("menuitemradio")).to_have_count(9)
                    expect(narrator.locator('[data-eo3-speed="2"]')).to_be_focused()
                    self.assertTrue(narrator.evaluate("""panel => {
                      const box = panel.getBoundingClientRect();
                      const menu = panel.querySelector('[role=menu]');
                      const list = menu.getBoundingClientRect();
                      const buttons = [...panel.querySelectorAll('button')];
                      return box.width <= 384 && box.height < 440 &&
                        box.left >= 0 && box.right <= innerWidth &&
                        panel.scrollWidth <= panel.clientWidth &&
                        list.left >= box.left && list.right <= box.right &&
                        getComputedStyle(menu).gridTemplateColumns.split(' ').length === 3 &&
                        buttons.every(button => {
                          const bounds = button.getBoundingClientRect();
                          return bounds.width >= 44 && bounds.height >= 44;
                        });
                    }"""))
                    self.page.keyboard.press("Escape")
                    expect(menu).to_be_hidden()
                    expect(speed).to_be_focused()
                    speed.click()
                    self.page.locator("h1").first.click()
                    expect(menu).to_be_hidden()
        self.assert_no_general_audio_requests()
        narrator.locator("[data-narrator-close]").click()
        expect(narrator).to_be_hidden()
        self.assertGreater(self.page.evaluate("__speechCancels"), 0)

    def test_narrator_stays_in_view_during_reflow_and_pinch_zoom(self):
        self.page.set_viewport_size({"width": 1180, "height": 720})
        self.writing("tache-2")
        read_aloud = self.page.locator(".writing-response-controls [data-read-aloud]").first
        read_aloud.click()
        self.finish_native_reading()
        narrator = self.page.locator("[data-narrator]")
        close = narrator.get_by_role("button", name="Fermer et arrêter la lecture")
        speed = narrator.locator("[data-eo3-speed-toggle]")
        menu = narrator.get_by_role("menu")
        expect(narrator.get_by_role("status")).to_have_text("Lecture terminée.")

        def assert_fits_viewport():
            geometry = narrator.evaluate("""async panel => {
              await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
              const {offsetLeft, offsetTop, width, height} = visualViewport;
              const box = panel.getBoundingClientRect();
              return {
                margins: [box.left - offsetLeft, box.top - offsetTop,
                          offsetLeft + width - box.right, offsetTop + height - box.bottom],
                horizontalOverflow: panel.scrollWidth - panel.clientWidth
              };
            }""")
            self.assertGreaterEqual(min(geometry["margins"]), -1, geometry)
            self.assertLessEqual(geometry["horizontalOverflow"], 1, geometry)
            return geometry["margins"]

        def assert_speed_grid_fits():
            speed.focus()
            speed.press("Enter")
            expect(menu).to_be_visible()
            assert_fits_viewport()
            self.assertTrue(menu.evaluate("""menu => {
              const panel = menu.closest('[data-narrator]').getBoundingClientRect();
              return [...menu.querySelectorAll('button')].every(button => {
                const box = button.getBoundingClientRect();
                return box.left >= panel.left && box.right <= panel.right;
              });
            }"""))
            self.page.keyboard.press("Escape")
            expect(speed).to_be_focused()

        for width, height in ((1180, 720), (320, 280), (390, 844)):
            with self.subTest(width=width, height=height):
                self.page.set_viewport_size({"width": width, "height": height})
                self.page.evaluate("scrollTo(0, document.documentElement.scrollHeight)")
                assert_fits_viewport()
                assert_speed_grid_fits()

        if self.browser.browser_type.name == "chromium":
            unzoomed_margins = assert_fits_viewport()
            client = self.context.new_cdp_session(self.page)
            client.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 2})
            self.page.wait_for_function("visualViewport.scale === 2")
            assert_fits_viewport()
            assert_speed_grid_fits()
            client.send("Input.synthesizeScrollGesture", {
                "x": 150, "y": 120, "xDistance": -120, "yDistance": -80,
                "preventFling": True, "gestureSourceType": "touch",
            })
            self.page.wait_for_function("visualViewport.offsetLeft > 20")
            assert_fits_viewport()
            client.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 4})
            self.page.wait_for_function("visualViewport.scale === 4")
            assert_fits_viewport()
            assert_speed_grid_fits()
            narrator.evaluate("panel => { panel.scrollTop = 0; }")
            close.click()
            expect(narrator).to_be_hidden()
            client.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 1})
            self.page.wait_for_function("visualViewport.scale === 1")
            read_aloud.click()
            self.finish_native_reading()
            self.assertEqual(assert_fits_viewport(), unzoomed_margins)

        close.click()
        expect(narrator).to_be_hidden()

    def test_public_eo_two_reads_only_visible_questions_not_aides_or_answers(self):
        call_command("import_content", stdout=StringIO())
        prompt = Prompt.objects.select_related("theme__task__part").filter(
            theme__task__part__slug="eo", theme__task__slug="tache-2",
        ).first()
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        spec = self.cache()
        self.assertNotIn("Pour commencer", spec.text)
        self.assertNotIn("Questions et relances", spec.text)
        self.assertEqual(len(self.page.locator("[data-read-aloud-text]").all()), 10)
        self.page.get_by_role("button", name="Lire les questions en français").click()
        expected = self.page.evaluate("""() => HeureuxFrenchSpeech.chunks(
          HeureuxReadAloud.textFor(document.querySelector('[data-read-aloud]'))
        )""")
        self.finish_native_reading()
        self.assertEqual(self.page.evaluate("__spoken.map(item => item.text)"), expected)
        self.assert_no_general_audio_requests()
        self.page.evaluate("""() => document.dispatchEvent(new CustomEvent(
            "heureux:speech-start", {detail: {source: "eo3-narration"}}
        ))""")
        expect(self.page.locator("[data-narrator]")).to_be_hidden()

    def test_eo_one_stays_local_without_any_paid_opt_in_even_if_recorded_audio_exists(self):
        self.private_presentation()
        self.cache()
        self.page.get_by_role("button", name="Lire ma présentation en français").click()
        self.assertFalse(any(self.resolve_path in url for url in self.requests))
        spoken = self.page.evaluate("__spoken")
        self.assertEqual(spoken[0]["voice"], "Audrey Premium")
        self.assertEqual(spoken[0]["rate"], 0.85)
        expect(self.page.locator("[data-narrator-privacy]")).to_be_visible()
        self.assert_no_general_audio_requests()
        self.page.locator("[data-narrator-close]").click()
        self.page.get_by_role("button", name="Lire ma présentation en français").click()
        self.assertEqual(self.page.evaluate("__spoken.length"), 2)
        self.assert_no_general_audio_requests()

    def test_private_read_does_not_use_a_remote_device_voice_without_consent(self):
        self.private_presentation()
        self.page.evaluate("""() => {
          speechSynthesis.getVoices = () => [{
            name: "Google French", lang: "fr-FR", localService: false
          }];
        }""")
        self.page.get_by_role("button", name="Lire ma présentation en français").click()
        expect(self.page.locator("[data-narrator-status]")).to_contain_text("Aucune voix française locale")
        self.assertEqual(self.page.evaluate("__spoken.length"), 0)
        self.assertFalse(any(self.resolve_path in url for url in self.requests))

    def test_public_selection_uses_browser_voice_even_when_cached_audio_exists(self):
        self.writing()
        self.cache(selected="je vous invite")
        self.select(".t1-response__body", "je vous invite")
        self.page.locator("[data-read-selection]").click()
        self.assertEqual(self.page.evaluate("__spoken.at(-1).text"), "je vous invite")
        self.page.locator("[data-narrator-toggle]").click()
        self.assert_no_general_audio_requests()
        self.assertEqual(self.page.evaluate("getSelection().toString()"), "je vous invite")

    def test_private_selection_and_native_transport_controls_keep_the_selection(self):
        self.private_presentation()
        self.cache(selected="présentation privée")
        self.select(".eo1-response__body", "présentation privée")
        self.page.locator("[data-read-selection]").click()
        self.assertEqual(self.page.evaluate("__spoken[0].text"), "présentation privée")
        self.assertFalse(any(self.resolve_path in url for url in self.requests))
        self.page.locator("[data-narrator-toggle]").click()
        self.set_narrator_speed("2")
        self.page.locator("[data-narrator-toggle]").click()
        self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 2)
        self.assertEqual(self.page.evaluate("getSelection().toString()"), "présentation privée")
        self.assert_no_general_audio_requests()

    def test_comprehension_plays_the_dialogue_then_the_question_once(self):
        from study.models import ComprehensionMode

        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, question_count=1)
        test.questions.update(passage_fr="Bonjour. Venez demain")
        self.page.goto(self.live_server_url + reverse(
            "study:comprehension_oral_question_study", args=[test.slug, 1],
        ))
        player = self.page.locator("[data-co-audio-reader]")
        expect(player.locator("[data-eo3-speed-toggle]")).to_have_text("1,25×")
        expect(player.locator('[data-eo3-speed][aria-checked="true"]')).to_have_attribute("data-eo3-speed", "1.25")
        play = player.locator('[data-co-audio-target="dialogue"]')
        play.click()
        for text in ("Bonjour.", "Venez demain", "Question française 1 ?"):
            self.assertEqual(self.page.evaluate("__spoken.at(-1).text"), text)
            self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 1.25)
            expect(play).to_have_attribute("aria-pressed", "true")
            self.page.evaluate("__utterances.at(-1).onend()")
        self.assertEqual(self.page.evaluate("__spoken.length"), 3)
        expect(play).to_have_attribute("aria-pressed", "false")
        expect(player.get_by_role("status")).to_have_text("Lecture terminée.")
        self.page.evaluate("HeureuxNarrator.start({source: 'selection', text: 'Bonjour'})")
        self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 0.85)
        self.assert_no_general_audio_requests()

    def test_listening_plays_spoken_replies_only_with_the_full_recording(self):
        from study.catalogue import loader as content
        from study.management.commands.import_content import Command

        tests = [t for t in content.load_comprehension_tests() if t.mode == "orale"]
        Command()._import_comprehension_tests(tests)
        for test in tests:
            for question in test.questions[:9]:
                with self.subTest(test=test.slug, number=question.number):
                    self.page.goto(self.live_server_url + reverse(
                        "study:comprehension_oral_question_study", args=[test.slug, question.number],
                    ))
                    if question.listening.get("image"):
                        self.assertTrue(self.page.locator(".co-picture").evaluate(
                            "img => img.decode().then(() => img.naturalWidth > 0)"
                        ))
                    self.page.locator('[data-co-audio-target="dialogue"]').click()
                    self.assert_spoken_question(question)
                    expect(self.page.locator("[data-co-audio-target]")).to_have_count(1)
        self.assert_no_general_audio_requests()

    def assert_spoken_question(self, question):
        expected = [question.passage_fr, question.prompt_fr]
        if question.listening.get("spoken_choices"):
            expected.extend(f"{choice.letter}. {choice.text_fr}" for choice in question.choices)
        self.assertEqual(self.finish_listening(), " ".join(" ".join(expected).split()))

    def finish_listening(self):
        return self.page.evaluate("""() => {
            const active = document.querySelector('[data-co-audio-target][aria-pressed=true]');
            for (let i = 0; i < 40 && active.getAttribute("aria-pressed") === "true"; i++) {
                __utterances.at(-1).onend();
            }
            return __spoken.splice(0).map(item => item.text).join(" ");
        }""")

    def test_listening_practice_autoplays_unanswered_questions_as_soon_as_visible(self):
        from study.models import ComprehensionMode

        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        first = self.client.post(reverse("study:comprehension_oral_start", args=[test.slug]))
        self.page.clock.install()
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 10000"))
        self.page.goto(self.live_server_url + first.url)
        play = self.page.locator("[data-co-audio-target]")
        expect(self.page.get_by_role("timer")).to_have_count(0)
        expect(play).to_have_attribute("aria-pressed", "true")
        expect(self.page.locator("[data-co-transcript]")).to_have_js_property("open", False)
        self.assertEqual(self.page.evaluate("__spoken[0].rate"), 1.25)
        self.page.evaluate("__utterances.at(-1).onstart()")
        self.page.get_by_role("button", name="Voir la transcription").click()
        expect(self.page.locator("[data-co-spoken]").first).to_be_in_viewport()
        self.assertEqual(self.page.evaluate("[...CSS.highlights.get('eo3-reading')][0].toString()"), "Passage français 1.")
        expect(play).to_have_attribute("aria-pressed", "true")
        self.finish_listening()
        self.page.locator("button.co-choice").first.click()
        self.page.add_init_script("Object.defineProperty(document, 'hidden', {configurable: true, value: true})")
        show = "delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))"
        self.page.get_by_role("link", name="Question suivante : Q2").click()
        self.assertTrue(test.attempts.get().answers.get().is_correct)
        self.assertEqual(self.page.evaluate("__spoken.length"), 0)
        self.page.evaluate(show)
        expect(play).to_have_attribute("aria-pressed", "true")
        self.page.clock.run_for(2500)
        self.assertEqual(self.page.evaluate("__spoken.length"), 1)
        self.page.get_by_role("link", name="Passer").click()
        self.page.get_by_role("button", name="Voir la réponse").click()
        expect(self.page.locator(".co-feedback")).to_be_visible()
        self.page.evaluate(show)
        self.page.clock.run_for(2500)
        self.assertEqual(self.page.evaluate("__spoken.length"), 0)

    def test_listening_player_follows_the_next_unanswered_question_at_the_selected_speed(self):
        from study.models import ComprehensionMode

        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        first = self.client.post(reverse("study:comprehension_oral_start", args=[test.slug]))
        self.page.clock.install()
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 10000"))
        self.page.goto(self.live_server_url + first.url)
        player = self.page.locator("[data-co-audio-reader]")
        following = player.get_by_role("link", name="Question suivante et lecture")
        previous = player.get_by_role("link", name="Question précédente et lecture")
        expect(previous).to_have_count(0)
        player.locator("[data-eo3-speed-toggle]").click()
        player.locator('[data-eo3-speed="1.5"]').click()
        following.tap()
        expect(self.page.locator("h1")).to_have_text("Question 2")
        expect(player.locator("[data-eo3-toggle]")).to_have_attribute("aria-pressed", "true")
        self.page.clock.run_for(2500)
        self.assertEqual(self.page.evaluate("__spoken.map(u => [u.text, u.rate])"), [["Passage français 2.", 1.5]])
        self.page.get_by_role("button", name="Voir la réponse").click()
        expect(self.page.locator(".co-feedback")).to_be_visible()
        previous.click()
        expect(self.page.locator("h1")).to_have_text("Question 1")
        self.page.locator("button.co-choice").first.click()
        expect(self.page.get_by_role("link", name="Question suivante : Q3")).to_be_visible()
        following.click()
        expect(self.page.locator("h1")).to_have_text("Question 3")
        expect(following).to_have_count(0)
        expect(player.locator("[data-eo3-toggle]")).to_have_attribute("aria-pressed", "true")
        self.assertEqual(self.page.evaluate("__spoken[0].rate"), 1.5)
        self.assertEqual(test.attempts.get().answers.count(), 2)

    def test_listening_simulation_counts_from_the_last_utterance_and_submits_at_zero(self):
        from study.models import ComprehensionMode

        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, question_count=2)
        start = reverse("study:comprehension_oral_start", args=[test.slug])
        first = self.client.post(start, {"action": "simulation"})
        self.page.clock.install()
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 10000"))
        self.page.goto(self.live_server_url + first.url)
        exam = self.page.get_by_role("timer", name="Temps restant")
        answer = self.page.get_by_role("timer", name="Temps de réponse")
        play = self.page.locator("[data-co-audio-target]")
        expect(answer).to_have_text("10 s")
        initial = int(exam.get_attribute("data-remaining"))
        clock = exam.bounding_box()
        self.assertGreaterEqual(answer.bounding_box()["y"], clock["y"] + clock["height"])
        expect(play).to_have_attribute("aria-pressed", "true")
        self.page.evaluate("__utterances.at(-1).onend()")
        self.page.clock.run_for(16000)
        expect(answer).to_have_text("10 s")
        self.finish_listening()
        self.page.clock.run_for(6000)
        expect(answer).to_have_text("4 s")
        minutes, seconds = divmod(initial - 22, 60)
        expect(exam).to_have_text(f"{minutes:02d}:{seconds:02d}")
        self.page.reload()
        expect(play).to_be_disabled()
        self.page.clock.run_for(3000)
        expect(answer).to_have_text("1 s")
        self.page.clock.run_for(1000)
        expect(self.page.locator("h1")).to_have_text("Question 2")
        expect(answer).to_have_text("10 s")
        expect(play).to_have_attribute("aria-pressed", "true")
        self.finish_listening()
        self.page.get_by_role("radio").first.check()
        self.page.clock.run_for(10000)
        expect(self.page.locator(".ce-results-hero")).to_contain_text("1 sans réponse")
        expect(self.page.locator("#question-2 > summary")).to_contain_text("Correcte")

    def test_listening_simulation_blocked_voice_can_start_on_tap_without_a_second_claim(self):
        from study.models import ComprehensionMode

        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        start = reverse("study:comprehension_oral_start", args=[test.slug])
        first = self.client.post(start, {"action": "simulation"})
        self.page.clock.install()
        self.page.goto(self.live_server_url + first.url)
        play = self.page.locator("[data-co-audio-target]")
        expect(play).to_have_attribute("aria-pressed", "true")
        self.page.evaluate("__utterances.at(-1).onerror({error: 'not-allowed'})")
        self.page.clock.fast_forward(16000)
        expect(self.page.get_by_role("timer", name="Temps de réponse")).to_have_text("10 s")
        play.click()
        expect(play).to_be_disabled()
        expect(play).to_have_attribute("aria-pressed", "true")
        self.assertEqual(self.requests.count(self.page.url), 2)  # Page load and one playback claim.
        self.finish_listening()
        expect(play).to_be_disabled()

    def test_listening_reader_keeps_the_spoken_text_below_the_free_listening_controls(self):
        from study.catalogue import loader as content
        from study.management.commands.import_content import Command

        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-5")
        Command()._import_comprehension_tests([test])
        self.page.set_viewport_size({"width": 320, "height": 568})
        self.page.add_init_script("""
            localStorage.setItem("theme", "reader");
            localStorage.setItem("readerSize", "xl");
            localStorage.setItem("readerSpacing", "wide");
        """)
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_question_study", args=[test.slug, 13]))
        self.page.get_by_role("button", name="Voir la transcription").tap()
        player = self.page.locator("[data-co-audio-reader]")
        turn = self.page.locator("[data-co-spoken]").first
        expect(turn).to_be_in_viewport()
        expect(player).to_be_in_viewport(ratio=0.99)
        player.locator("[data-eo3-toggle]").tap()
        self.page.evaluate("__utterances.at(-1).onstart()")
        nav = self.page.locator("header.nav").bounding_box()
        turn.evaluate("(el, y) => scrollBy(0, el.getBoundingClientRect().top - y)", nav["height"] + 40)
        bar = player.bounding_box()
        self.assertLess(turn.bounding_box()["y"], bar["y"] + bar["height"])
        self.page.evaluate("__utterances.at(-1).onboundary({name: 'word', charIndex: 19})")
        spoken = self.page.evaluate("[...CSS.highlights.get('eo3-reading')][0].getBoundingClientRect()")
        self.assertGreaterEqual(spoken["top"], bar["y"] + bar["height"])
        self.assertLessEqual(spoken["bottom"], self.page.viewport_size["height"])

    def test_listening_device_follows_the_revealed_turn_without_reading_speaker_labels(self):
        from study.catalogue import loader as content
        from study.management.commands.import_content import Command

        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([test])
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_question_study", args=[test.slug, 10]))
        play = self.page.locator("[data-co-audio-reader] [data-eo3-toggle]")
        transcript = self.page.locator("[data-co-transcript]")
        paint = "[...CSS.highlights.get('eo3-reading')][0]?.toString()"
        self.page.get_by_role("button", name="Voir la transcription").click()
        play.click()
        self.page.evaluate("__utterances.at(-1).onstart()")
        self.assertEqual(self.page.evaluate(paint), "Allô ?")
        self.assertEqual(self.requests.count(self.page.url), 1)
        self.finish_listening()
        self.assertIsNone(self.page.evaluate(paint))
        self.page.get_by_role("button", name="Voir la réponse").click()
        expect(transcript).to_have_js_property("open", False)
        self.page.evaluate("window.dispatchEvent(new WheelEvent('wheel'))")
        play.click()
        expect(transcript).to_have_js_property("open", True)
        self.page.evaluate("__utterances.at(-1).onboundary({name: 'word', charIndex: 0})")
        self.assertEqual(self.page.evaluate(paint), "Allô ?")
        expect(transcript.locator("[data-co-spoken]").first).to_be_in_viewport()
        self.page.evaluate("__utterances.at(-1).onend()")
        self.page.evaluate("__utterances.at(-1).onstart()")
        self.assertEqual(self.page.evaluate(paint), "Oui, bonjour.")
        self.page.evaluate("__utterances.at(-1).onboundary({name: 'word', charIndex: 5})")
        self.assertEqual(self.page.evaluate(paint), "Oui, bonjour.")
        self.page.locator("[data-co-audio-stop]").click()
        self.page.evaluate("__utterances.at(-1).onboundary({name: 'word', charIndex: 0})")
        self.assertIsNone(self.page.evaluate(paint))

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_listening_replay_follows_timed_choices_and_reuses_older_untimed_recordings(self, provider):
        from study.catalogue import loader as content
        from study.management.commands.import_content import Command

        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([test])
        question = test.questions[0]
        text = "\n\n".join([question.prompt_fr, *(f"{c.letter}. {c.text_fr}" for c in question.choices)])
        starts = [index * 0.05 for index in range(len(text))]
        recording = listening_mp3("anullsrc=r=44100:cl=mono:d=10")
        provider.return_value = recording, word_timings(text, list(text), starts, [t + 0.05 for t in starts])
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_question_study", args=[test.slug, 1]))
        player = self.page.locator("[data-co-audio-reader]")
        play = player.locator("[data-eo3-toggle]")
        audio = player.locator("audio")
        transcript = self.page.locator("[data-co-transcript]")
        paint = "[...CSS.highlights.get('eo3-reading')][0]?.toString()"
        play.click()
        self.enter_audio_pin()
        expect(play).to_have_attribute("aria-pressed", "true")
        expect(transcript).to_have_js_property("open", False)
        self.page.get_by_role("button", name="Voir la transcription").click()
        expect(transcript).to_be_visible()
        self.page.wait_for_function(f"prompt => {paint} === prompt", arg=question.prompt_fr)
        self.page.locator("button.co-choice").first.click()
        expect(transcript).to_have_js_property("open", False)
        self.assertIsNone(self.page.evaluate(paint))
        play.click()
        expect(transcript).to_have_js_property("open", True)
        self.page.wait_for_function(f"prompt => {paint} === prompt", arg=question.prompt_fr)
        audio.evaluate("(a, t) => { a.pause(); a.currentTime = t; }", starts[text.index("anniversaire")] + 0.1)
        self.page.wait_for_function(f"() => {paint} === 'Bon anniversaire, maman.'")
        self.assertTrue(transcript.evaluate(
            "el => el.contains([...CSS.highlights.get('eo3-reading')][0].startContainer)"
        ))
        self.page.locator("[data-nav-toggle]").click()
        self.page.locator("[data-nav-more] summary").click()
        self.page.get_by_role("button", name="Liseuse", exact=True).click()
        self.page.get_by_role("button", name="Réglages de lecture", exact=True).click()
        expect(self.page.get_by_role("button", name="Par phrase")).to_have_attribute("aria-pressed", "true")
        self.page.get_by_role("button", name="Mot par mot").click()
        self.page.keyboard.press("Escape")
        self.page.wait_for_function(f"() => {paint} === 'anniversaire'")
        self.assertGreaterEqual(player.locator("[data-eo3-seek]").bounding_box()["height"], 44)
        player.locator("[data-co-audio-stop]").click()
        self.page.wait_for_function("() => !document.querySelector('[data-eo3-audio]').seeking")
        self.assertIsNone(self.page.evaluate(paint))

        EO3Narration.objects.update(timing=[])
        self.page.reload()
        self.page.get_by_role("button", name="Voir la réponse").click()
        expect(self.page.locator(".co-feedback [data-co-transcript]")).to_have_count(1)
        play.click()
        self.page.wait_for_function(f"() => {paint} === 'Regardez'")
        audio.evaluate("a => { a.pause(); a.currentTime = a.duration - 1.7; }")
        self.page.wait_for_function(f"() => {paint} === 'pas'")
        audio.evaluate("a => { a.currentTime = a.duration - 1.05; }")
        self.page.wait_for_function(f"() => {paint} === 'envie'")
        provider.assert_called_once()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_listening_only_prepares_on_confirmation_then_reuses_the_recording_in_simulation(self, provider):
        from study.catalogue import loader as content
        from study.management.commands.import_content import Command

        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([test])
        provider.return_value = listening_mp3("anullsrc=r=44100:cl=stereo:d=20", seek_table=True), []
        self.page.set_viewport_size({"width": 320, "height": 640})
        first = self.client.post(reverse("study:comprehension_oral_start", args=[test.slug]))
        self.page.clock.install()
        self.page.goto(self.live_server_url + first.url)
        player = self.page.locator("[data-co-audio-reader]")
        play = player.locator("[data-eo3-toggle]")
        expect(play).to_have_count(1)
        expect(player.locator("[data-eo3-prepare], [data-timed-download]")).to_have_count(0)
        dialog = self.page.locator("[data-audio-pin-dialog]")
        self.page.clock.fast_forward(2000)
        expect(dialog).to_be_hidden()
        provider.assert_not_called()
        play.click()
        expect(dialog).to_contain_text("crédits ElevenLabs")
        expect(dialog.locator("[data-audio-voice-field]")).to_be_hidden()
        dialog.get_by_role("button", name="Annuler").click()
        expect(play).to_be_enabled()
        self.assertEqual(self.page.evaluate("__spoken.length"), 0)
        play.click()
        dialog.get_by_role("button", name="Voix de l’appareil").click()
        expect(play).to_have_attribute("aria-pressed", "true")
        self.assertIn(test.questions[0].choices[3].text_fr, self.finish_listening())
        provider.assert_not_called()
        play.click()
        self.enter_audio_pin()
        audio = player.locator("[data-eo3-audio]")
        expect(audio).to_have_count(1)
        expect(play).to_have_count(1)
        expect(play).to_have_attribute("aria-pressed", "true")
        expect(player.locator("[data-eo3-speed-toggle]")).to_have_accessible_name("Vitesse de lecture : 1,25×")
        expect(player.locator("[data-eo3-audio-status]")).to_contain_text("ElevenLabs")
        self.assertEqual(audio.evaluate("a => a.defaultPlaybackRate"), 1.25)
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.page.wait_for_function("() => document.querySelector('[data-eo3-audio]').currentTime > 0")
        self.assertAlmostEqual(audio.evaluate("a => a.duration"), 21, delta=.08)
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 1.25)
        player.locator("[data-eo3-speed-toggle]").click()
        player.locator('[data-eo3-speed="0.85"]').click()
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 0.85)
        player.locator("[data-co-audio-stop]").click()
        self.assertTrue(audio.evaluate("a => a.paused && a.currentTime === 0"))
        self.page.clock.pause_at(self.page.evaluate("Date.now() + 10000"))
        player.get_by_role("link", name="Question suivante et lecture").click()
        expect(self.page.locator("h1")).to_have_text("Question 2")
        expect(player.locator("[data-eo3-speed-toggle]")).to_have_text("0,85×")
        self.page.clock.run_for(2500)
        expect(dialog).to_be_hidden()
        expect(play).to_have_attribute("aria-pressed", "false")
        player.get_by_role("link", name="Question précédente et lecture").click()
        expect(play).to_have_attribute("aria-pressed", "true")
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 0.85)
        self.page.reload()
        expect(audio).to_have_count(1)
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 1.25)
        if audio.evaluate("a => a.paused"):
            expect(player.get_by_role("status")).to_have_text("Touchez lecture pour écouter.")
            play.click()
        expect(play).to_have_attribute("aria-pressed", "true")
        expect(dialog).to_be_hidden()
        expect(self.page.locator("h1")).to_have_text("Question 1")
        self.page.add_init_script("""window.AudioContext = class extends window.AudioContext {
            createBufferSource() {
                window.__recording = super.createBufferSource();
                return window.__recording;
            }
        };""")
        self.page.goto(self.live_server_url + reverse("study:listening_simulation"))
        self.page.get_by_role("button", name="Démarrer la simulation").click()
        self.page.wait_for_load_state()
        expect(player.locator("button")).to_have_count(1)
        expect(player).not_to_have_attribute("data-co-prepare", re.compile(".+"))
        expect(player.locator("audio, [data-co-audio-text], [data-eo3-prepare]")).to_have_count(0)
        expect(play).to_have_attribute("aria-pressed", "true")
        expect(play).to_be_disabled()
        self.assertEqual(self.page.evaluate("__spoken.length"), 0)
        self.assertAlmostEqual(self.page.evaluate("__recording.buffer.duration"), 21, delta=.08)
        self.page.evaluate("__recording.stop()")
        expect(player).to_contain_text("Écoute utilisée")
        self.page.clock.run_for(1000)
        expect(self.page.get_by_role("timer", name="Temps de réponse")).to_have_text("9 s")
        self.page.reload()
        expect(play).to_be_disabled()
        expect(player).to_contain_text("Écoute utilisée")
        provider.assert_called_once()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_listening_busy_question_can_be_confirmed_again_without_reloading(self, provider):
        from study.catalogue import loader as content
        from study.management.commands.import_content import Command

        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([test])
        provider.return_value = self.silent_audio, []
        busy = working_listening_recording(test.slug, 38)
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_question_study", args=[test.slug, 38]))
        player = self.page.locator("[data-co-audio-reader]")
        play = player.locator("[data-eo3-toggle]")
        player.locator("[data-eo3-speed-toggle]").click()
        player.locator('[data-eo3-speed="1.5"]').click()
        play.click()
        self.enter_audio_pin()
        expect(player.locator("[data-eo3-prepare-status]")).to_contain_text("Cet enregistrement est déjà en cours")
        expect(play).to_be_enabled()
        busy.status = "failed"
        busy.save(update_fields=["status"])
        play.click()
        provider.assert_not_called()
        self.enter_audio_pin()
        expect(play).to_have_attribute("aria-pressed", "true")
        self.assertEqual(player.locator("audio").evaluate("a => a.playbackRate"), 1.5)
        provider.assert_called_once()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    def test_listening_lost_confirmation_keeps_device_playback_without_a_second_post(self):
        from study.catalogue import loader as content
        from study.management.commands.import_content import Command

        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([test])
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_question_study", args=[test.slug, 37]))
        player = self.page.locator("[data-co-audio-reader]")
        play = player.locator("[data-eo3-toggle]")
        url = self.live_server_url + player.get_attribute("data-co-prepare")
        self.page.route(url, lambda route: route.fulfill(status=502, content_type="text/html", body="<!DOCTYPE html>"))
        play.click()
        self.enter_audio_pin()
        status = player.locator("[data-eo3-prepare-status]")
        expect(status).to_contain_text("Actualisez la page")
        expect(status).to_contain_text("HTTP 502")
        expect(status).not_to_contain_text("DOCTYPE")
        play.click()
        expect(play).to_have_attribute("aria-pressed", "true")
        self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 1.25)
        self.assertEqual(self.requests.count(url), 1)

    def listening_series(self):
        from study.catalogue.loader import load_comprehension_tests
        from study.management.commands.import_content import Command

        test = next(t for t in load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([replace(test, questions=test.questions[:3], expected_question_count=3)])
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_test", args=[test.slug]))
        return self.page.locator("[data-co-series]")

    def assert_listening_download_ready(self, toggle):
        ready = self.page.locator(".co-cover").get_by_role("img", name="Audios prêts")
        expect(ready).to_be_visible()
        expect(ready).to_have_attribute("title", "Audios prêts")
        expect(ready).to_have_js_property("tabIndex", -1)
        expect(ready.locator('[data-icon="headphones"]')).to_be_visible()
        expect(ready.locator('[data-icon="check"]')).to_be_visible()
        expect(toggle).to_have_count(0)
        expect(self.page.locator("[data-eo3-series-panel]")).to_be_hidden()
        expect(self.page.locator("[data-eo3-series-audio]")).to_have_count(0)
        return ready

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_listening_series_only_prepares_missing_questions_then_shows_a_ready_icon(self, provider):
        self.page.set_viewport_size({"width": 320, "height": 640})
        toggle = self.listening_series()
        provider.return_value = self.silent_audio, []
        expect(toggle).to_have_accessible_name("Télécharger les audios du test")
        expect(toggle.locator("[data-co-series-download]")).to_be_visible()
        expect(self.page.locator("[data-co-audio-ready]")).to_be_hidden()
        url = toggle.get_attribute("data-eo3-series-url")
        first, second, third = self.client.get(url).json()["missing"]
        provider.assert_not_called()
        toggle.click()
        dialog = self.page.locator("[data-audio-pin-dialog]")
        expect(dialog.get_by_role("heading")).to_contain_text("Télécharger les audios")
        expect(dialog).to_contain_text("3 audios manquants")
        expect(dialog.locator("[data-audio-pin-device]")).to_be_hidden()
        dialog.get_by_role("button", name="Annuler").click()
        expect(toggle).to_have_attribute("aria-pressed", "false")
        provider.assert_not_called()

        # Another listener prepared Q2 after this page loaded.
        self.client.post(second["prepare_url"], {"confirm_cost": True, "pin": AUDIO_PIN}, content_type="application/json")
        toggle.click()
        expect(dialog).to_contain_text("2 audios manquants")
        expect(dialog).to_contain_text(f'{first["characters"] + third["characters"]} caractères')
        expect(dialog).to_contain_text("crédits ElevenLabs")
        self.enter_audio_pin()
        ready = self.assert_listening_download_ready(toggle)
        expect(self.page.locator("[data-eo3-series-status]")).to_have_text("Les audios sont prêts.")
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        playlist_requests = self.requests.count(self.live_server_url + url)
        ready.click()
        self.page.set_viewport_size({"width": 1280, "height": 844})
        self.page.reload()
        self.assert_listening_download_ready(toggle)
        expect(self.page.locator("[data-eo3-series-panel]")).to_have_count(0)
        expect(dialog).to_be_hidden()
        self.assertEqual(self.requests.count(self.live_server_url + url), playlist_requests)
        self.assertFalse(any(re.search(r"/comprehension/orale/audio/\d+/[a-f0-9]{64}/$", u) for u in self.requests))
        self.assertEqual([urlsplit(u).path for u in self.requests if "/preparer/" in u], [
            first["prepare_url"], third["prepare_url"],
        ])
        self.assertEqual(provider.call_count, 3)

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_listening_download_stays_silent_if_all_questions_were_prepared_since_page_load(self, provider):
        toggle = self.listening_series()
        provider.return_value = self.silent_audio, []
        for item in self.client.get(toggle.get_attribute("data-eo3-series-url")).json()["missing"]:
            self.client.post(item["prepare_url"], {"confirm_cost": True, "pin": AUDIO_PIN}, content_type="application/json")
        toggle.click()
        self.assert_listening_download_ready(toggle)
        expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
        self.assertEqual(provider.call_count, 3)

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_listening_download_does_not_mark_an_incomplete_test_ready(self, provider):
        toggle = self.listening_series()
        provider.return_value = self.silent_audio, []
        ComprehensionQuestion.objects.filter(test__slug="co-test-1", number=3).update(listening={})
        toggle.click()
        self.enter_audio_pin()
        expect(self.page.locator("[data-eo3-series-status]")).to_contain_text("indisponibles")
        expect(self.page.locator("[data-co-audio-ready]")).to_be_hidden()
        self.page.reload()
        expect(self.page.locator("[data-co-series], [data-co-audio-ready]")).to_have_count(0)
        self.assertEqual(provider.call_count, 2)

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_listening_estimates_highlights_for_previous_audio_until_bulk_refresh(self, provider):
        toggle = self.listening_series()
        detail = self.page.url
        provider.return_value = listening_mp3("anullsrc=r=44100:cl=mono:d=10"), TIMING
        first = self.client.get(toggle.get_attribute("data-eo3-series-url")).json()["missing"][0]
        self.client.post(first["prepare_url"], {"confirm_cost": True, "pin": AUDIO_PIN}, content_type="application/json")
        ComprehensionQuestion.objects.filter(test__slug="co-test-1", number=1).update(prompt_fr="Observez la photo.")
        self.page.get_by_role("button", name="Nouvelle pratique").click()
        player = self.page.locator("[data-co-audio-reader]")
        expect(player.locator("[data-eo3-saved-version]")).to_contain_text("surlignage approximatif")
        self.page.get_by_role("button", name="Voir la transcription").click()
        paint = "[...CSS.highlights.get('eo3-reading')][0]?.toString()"
        self.page.wait_for_function(f"() => {paint} === 'Observez la photo.'")
        player.locator("audio").evaluate("a => { a.pause(); a.currentTime = a.duration - 1.05; }")
        self.page.wait_for_function(f"() => {paint}?.includes('envie')")
        self.assertEqual(self.page.evaluate("__spoken.length"), 0)
        dialog = self.page.locator("[data-audio-pin-dialog]")
        expect(dialog).to_be_hidden()
        provider.assert_called_once()

        self.page.goto(detail)
        expect(toggle).to_have_accessible_name("Télécharger les audios du test")
        toggle.click()
        expect(dialog).to_contain_text("2 audios manquants")
        expect(dialog).to_contain_text("1 audio à mettre à jour")
        self.enter_audio_pin()
        self.assert_listening_download_ready(toggle)
        self.assertEqual(provider.call_count, 4)

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_listening_series_stops_on_error_and_needs_new_consent_for_remaining_questions(self, provider):
        toggle = self.listening_series()
        recording = self.silent_audio, []
        provider.side_effect = [recording, NarrationError("Échec simulé."), recording, recording]
        toggle.click()
        self.enter_audio_pin()
        status = self.page.locator("[data-eo3-series-status]")
        expect(status).to_contain_text("Question 2")
        expect(status).to_contain_text("Échec simulé")
        expect(toggle).to_have_attribute("aria-pressed", "false")
        expect(toggle.locator("[data-co-series-download]")).to_be_visible()
        toggle.click()
        expect(self.page.locator("[data-audio-pin-dialog]")).to_contain_text("2 audios manquants")
        self.assertEqual(provider.call_count, 2)
        self.enter_audio_pin()
        self.assert_listening_download_ready(toggle)
        self.assertEqual(provider.call_count, 4)
        self.assertEqual(provider.call_args_list[1], provider.call_args_list[2])

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_listening_series_stops_before_spending_on_invalid_pin_or_busy_recording(self, provider):
        toggle = self.listening_series()
        status = self.page.locator("[data-eo3-series-status]")
        toggle.click()
        self.enter_audio_pin("incorrect")
        expect(status).to_contain_text("Question 1 : Code incorrect")
        busy = working_listening_recording("co-test-1", 1)
        toggle.click()
        self.enter_audio_pin()
        expect(status).to_contain_text("Question 1 : Cet enregistrement est déjà en cours")
        expect(toggle).to_have_attribute("aria-pressed", "false")
        provider.assert_not_called()
        busy.status = "failed"
        busy.save(update_fields=["status"])
        provider.return_value = self.silent_audio, []
        toggle.click()
        expect(self.page.locator("[data-audio-pin-dialog]")).to_contain_text("3 audios manquants")
        self.enter_audio_pin()
        self.assert_listening_download_ready(toggle)
        self.assertEqual(provider.call_count, 3)

    @override_settings(ADMIN_PIN="", FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_admin_confirms_the_whole_listening_series_without_a_pin(self, provider):
        self.user.username = "corn"
        self.user.is_staff = self.user.is_superuser = True
        self.user.save(update_fields=["username", "is_staff", "is_superuser"])
        provider.return_value = self.silent_audio, []
        requests = []
        self.page.on("request", lambda r: requests.append(r.post_data_json) if "/preparer/" in r.url else None)
        toggle = self.listening_series()
        toggle.click()
        dialog = self.page.locator("[data-audio-pin-dialog]")
        expect(dialog).to_contain_text("3 audios manquants")
        expect(dialog.locator("[data-audio-pin-input]")).to_be_hidden()
        download = dialog.get_by_role("button", name="Télécharger l’audio")
        icon = download.locator('[data-icon="download"]')
        expect(icon).to_be_visible()
        expect(icon).to_have_css("color", download.evaluate("button => getComputedStyle(button).color"))
        provider.assert_not_called()
        download.click()
        self.assert_listening_download_ready(toggle)
        self.assertEqual(requests, [{"confirm_cost": True}] * 3)
        self.assertEqual(provider.call_count, 3)

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_stopping_or_leaving_the_test_cancels_pending_listening_preparations(self, provider):
        toggle = self.listening_series()
        pending = []
        self.page.route("**/comprehension/orale/audio/*/*/preparer/", lambda route: pending.append(route))
        for event in ("stop", "pagehide"):
            toggle.click()
            with self.page.expect_request("**/preparer/"):
                self.enter_audio_pin()
            expect(self.page.get_by_role("progressbar", name="Progression de la préparation")).to_be_visible()
            expect(self.page.locator("[data-eo3-series-pause]")).to_have_count(0)
            if event == "stop":
                self.page.get_by_role("button", name="Arrêter la préparation").click()
            else:
                self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
            expect(toggle).to_have_attribute("aria-pressed", "false")
            pending[-1].fulfill(json={"state": "ready"})
            expect(self.page.locator("[data-eo3-series-panel]")).to_be_hidden()
        self.assertEqual(len(pending), 2)
        self.assertFalse(FrenchNarration.objects.exists())
        provider.assert_not_called()

    def test_listening_simulation_table_filters_sorts_and_refreshes_bookmarks(self):
        from study.models import ComprehensionMode

        for number in (1, 2):
            factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=number)
        picker = self.live_server_url + reverse("study:listening_simulation")
        self.page.goto(picker)
        table = self.page.get_by_role("table", name="Tests de simulation · Compréhension orale")
        rows = table.locator("tbody tr")
        expect(rows).to_have_count(2)
        start = rows.first.get_by_role("button", name="Démarrer la simulation")
        status = rows.first.locator(".progress-status")
        for width in (1280, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            self.assertTrue(table.evaluate("table => table.scrollWidth <= table.parentElement.clientWidth"))
            expect(start).to_be_in_viewport()
            self.assertLessEqual(status.bounding_box()["height"], start.bounding_box()["height"])

        filters = self.page.get_by_role("form", name="Filtrer et trier les tests")
        filters.get_by_role("button", name="Tri Ordre du catalogue").click()
        filters.get_by_role("option", name="Numéro décroissant").click()
        expect(rows.first).to_contain_text("Test 2")
        retry = self.page.get_by_role("button", name="À refaire : Test 2")
        retry.click()
        expect(self.page.locator(".oral-sujet-result-count")).to_contain_text("1 à refaire")
        filters.get_by_role("button", name="Statut Tous les statuts").click()
        filters.get_by_role("option", name="À refaire").click()
        expect(rows).to_have_count(1)
        search = self.page.get_by_role("searchbox", name="Rechercher un test")
        search.fill("Test 2")
        search.press("Enter")
        expect(self.page).to_have_url(re.compile(r"q=Test[+]2&etat=retry&tri=za"))
        expect(retry).to_have_attribute("aria-pressed", "true")
        self.page.evaluate("window.pickerDocument = true")
        retry.click()
        expect(self.page.get_by_text("Aucun test ne correspond à ces filtres.")).to_be_visible()
        self.assertTrue(self.page.evaluate("window.pickerDocument"))
        filters.get_by_role("link", name="Réinitialiser les filtres").click()
        expect(self.page).to_have_url(picker)
        expect(rows).to_have_count(2)

    def test_listening_simulation_plays_one_normal_speed_sequence_and_restores_the_lock(self):
        from study.catalogue import loader as content
        from study.management.commands.import_content import Command

        tests = [t for t in content.load_comprehension_tests() if t.mode == "orale"]
        Command()._import_comprehension_tests(tests)
        test = next(t for t in tests if t.slug == "co-test-2")
        self.page.goto(self.live_server_url + reverse("study:simulation"))
        self.page.get_by_role("link", name="Compréhension orale", exact=True).click()
        row = self.page.get_by_role("row").filter(has_text=test.title)
        row.get_by_role("button", name="Démarrer la simulation").click()
        expect(self.page.locator("h1")).to_have_text("Question 1")
        player = self.page.locator("[data-co-audio-reader]")
        play = player.get_by_role("button")
        expect(play).to_have_count(1)
        expect(player.locator("[data-eo3-speed-toggle], [data-co-audio-stop], [data-eo3-restart]")).to_have_count(0)
        expect(self.page.locator(".co-map, .co-feedback, .co-reveal, .co-notebook")).to_have_count(0)
        for width in (1280, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        expect(play).to_have_attribute("aria-pressed", "true")
        expect(play).to_be_disabled()
        expect(self.page.locator("[data-narrator]")).to_be_hidden()
        question = test.questions[0]
        expected = [question.prompt_fr, *(f"{c.letter}. {c.text_fr}" for c in question.choices)]
        self.assertEqual(self.finish_listening(), " ".join(expected))
        self.assertTrue(self.page.evaluate("__utterances.every(utterance => utterance.rate === 1)"))
        self.page.reload()
        expect(play).to_be_disabled()
        expect(player.get_by_role("status")).to_have_text("Écoute utilisée")
        self.page.get_by_role("radio", name="C", exact=True).check()
        self.page.get_by_role("button", name="Suivante").click()
        expect(self.page.locator("h1")).to_have_text("Question 2")
        expect(play).to_have_attribute("aria-pressed", "true")
        self.assertEqual(self.finish_listening(), " ".join(f"{c.letter}. {c.text_fr}" for c in test.questions[1].choices))
        self.page.get_by_role("link", name="Compréhension orale", exact=True).click()
        row.get_by_role("link", name="Reprendre · Q2").click()
        expect(self.page.locator("h1")).to_have_text("Question 2")
        expect(play).to_be_disabled()
        expect(player.get_by_role("status")).to_have_text("Écoute utilisée")
        expect(self.page.locator(".co-feedback")).to_have_count(0)
        self.page.get_by_role("button", name="Terminer").click()
        expect(self.page.locator(".ce-results-hero")).to_contain_text("Simulation terminée")
        expect(self.page.locator(".ce-results-hero")).to_contain_text("38 sans réponse")
        second = self.page.locator("#question-2")
        second.locator(":scope > summary").click()
        second.locator("[data-eo3-toggle]").click()
        self.page.evaluate("__utterances.at(-1).onboundary({name: 'word', charIndex: 0})")
        expect(self.page.locator("[data-co-transcript][open]")).to_have_count(1)
        self.assertTrue(second.evaluate("""el => {
            const [range] = CSS.highlights.get("eo3-reading");
            return range.toString() === "A." && el.contains(range.startContainer);
        }"""))
        self.assert_no_general_audio_requests()

    def test_comprehension_question_dialogue_share_transport_and_rate(self):
        from study.models import ComprehensionMode

        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        self.page.goto(self.live_server_url + reverse(
            "study:comprehension_oral_question_study", args=[test.slug, 1],
        ))
        self.cache('[data-co-audio-text="dialogue"]')
        self.cache('[data-co-audio-text="question"]')
        player = self.page.locator("[data-eo3-player]")
        dialogue = player.locator('[data-co-audio-target="dialogue"]')
        expect(player.locator("[data-eo3-toggle]")).to_have_count(1)
        speed = player.locator("[data-eo3-speed-toggle]")
        self.page.evaluate("HeureuxNarrator.start({source: 'selection', text: 'Bonjour'})")
        expect(self.page.locator("[data-narrator]")).to_be_visible()
        dialogue.click()
        expect(self.page.locator("[data-narrator]")).to_be_hidden()
        self.assertEqual(self.page.evaluate("__spoken.at(-1).text"), "Passage français 1.")
        self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 1.25)
        dialogue.click()
        expect(player.get_by_role("status")).to_have_text("Lecture en pause.")
        expect(dialogue).to_have_accessible_name("Reprendre le dialogue puis la question en français")
        paused = self.page.evaluate("__spoken.length")
        speed.click()
        player.locator('[data-eo3-speed="2"]').click()
        self.assertEqual(self.page.evaluate("__spoken.length"), paused)
        expect(speed).to_have_text("2×")
        expect(self.page.locator("[data-narrator] [data-eo3-speed-toggle]")).to_have_text("2×")
        dialogue.click()
        self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 2)
        self.page.evaluate("__utterances.at(-2).onend()")
        self.assertEqual(self.page.evaluate("__spoken.at(-1).text"), "Passage français 1.")
        self.page.evaluate("__utterances.at(-1).onend()")
        expect(dialogue).to_have_attribute("aria-pressed", "true")
        self.assertEqual(self.page.evaluate("__spoken.at(-1).text"), "Question française 1 ?")
        self.page.evaluate("__utterances.at(-1).onend()")
        expect(dialogue).to_have_attribute("aria-pressed", "false")
        player.locator("[data-eo3-restart]").click()
        self.assertEqual(self.page.evaluate("__spoken.length"), paused + 3)
        self.assertEqual(self.page.evaluate("__spoken.at(-1).text"), "Passage français 1.")
        self.assertEqual(self.page.evaluate("__spoken.at(-1).rate"), 2)
        expect(self.page.locator("[data-narrator]")).to_be_hidden()
        self.page.locator("[data-co-audio-stop]").click()
        expect(dialogue).to_have_attribute("aria-pressed", "false")
        expect(self.page.locator("[data-narrator]")).to_be_hidden()
        self.assert_no_general_audio_requests()

    def test_general_read_ignores_premium_service_failure_and_uses_browser_speech(self):
        self.writing()
        self.page.route("**" + self.resolve_path, lambda route: route.fulfill(
            status=503, body=json.dumps({"message": "Quota fournisseur indisponible."}),
            content_type="application/json",
        ))
        self.page.locator(".writing-response-controls [data-read-aloud]").first.click()
        self.assertEqual(self.page.evaluate("__spoken.length"), 1)
        expect(self.page.locator("[data-narrator-status]")).to_contain_text("Voix du navigateur")
        self.assert_no_general_audio_requests()

    def test_hidden_recall_and_late_native_callback_after_card_flip_never_play(self):
        card = factories.make_spine_card(user=self.user)
        self.page.goto(self.live_server_url + review_url({"kind": "spine", "response": card.response_id}))
        expect(self.page.locator("#card-front .prompt-text")).to_be_visible()
        self.page.locator("[data-review-card] [data-read-aloud]").click()
        self.assertEqual(self.page.evaluate("__spoken.length"), 1)
        self.page.locator("#reveal").click()
        self.page.evaluate("() => window.__utterances.at(-1).onend()")
        expect(self.page.locator("[data-narrator]")).to_be_hidden()
        self.assertEqual(self.page.evaluate("__spoken.length"), 1)
        self.page.locator("#reveal").click()
        self.page.locator("#card-front .prompt-text").evaluate("node => node.setAttribute('inert', '')")
        self.page.locator("[data-review-card] [data-read-aloud]").click()
        self.assertEqual(self.page.evaluate("__spoken.length"), 1)
        self.assert_no_general_audio_requests()

    @override_settings(ELEVENLABS_VOICE_ID="kENkNtk0xyzG09WW40xE")
    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_confirmed_sample_prepares_in_app_and_returns_existing_native_player(self, provider):
        call_command("import_content", stdout=StringIO())
        prompt = Prompt.objects.select_related("theme__task__part").get(content_key="culture:p1")
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        button = self.page.locator("[data-eo3-toggle]")
        expect(button).to_be_enabled()
        expect(self.page.locator("[data-eo3-player]")).to_be_visible()
        self.assertLessEqual(float(button.evaluate("button => getComputedStyle(button).opacity")), 0.4)
        completion = self.page.locator(".subject-progress-control [role=checkbox]")
        completion.click()
        expect(completion).to_have_attribute("aria-checked", "true")
        button.click()
        dialog = self.page.locator("[data-confirm-dialog]")
        expect(dialog).to_be_visible()
        expect(dialog.locator("[data-confirm-icon='download']")).to_be_visible()
        expect(dialog.locator("[data-confirm-icon='danger']")).to_be_hidden()
        self.page.get_by_role("button", name="Annuler", exact=True).click()
        provider.assert_not_called()
        button.click()
        self.page.get_by_role("button", name="Confirmer et préparer cet extrait").click()
        pin_dialog = self.page.locator("[data-audio-pin-dialog]")
        expect(pin_dialog).to_be_visible()
        expect(pin_dialog.locator("[data-audio-voice-field]")).to_be_hidden()
        self.assertNotIn(self.live_server_url + self.voices_path, self.requests)
        provider.assert_not_called()
        self.enter_audio_pin()
        audio = self.page.locator("[data-eo3-audio]")
        expect(self.page.locator("[data-eo3-seek]")).to_be_visible()
        self.assertTrue(audio.evaluate("audio => audio.paused"))
        self.assertEqual(audio.evaluate("audio => audio.playbackRate"), 0.85)
        self.assertEqual(self.page.locator("[data-eo3-prepare]").count(), 0)
        expect(completion).to_have_attribute("aria-checked", "true")
        expect(self.page.locator("#eo3-response-player")).to_be_visible()
        button.click()
        self.page.wait_for_function("() => !document.querySelector('[data-eo3-audio]').paused")
        expect(button).to_have_attribute("aria-pressed", "true")
        provider.assert_called_once()

    @override_settings(ELEVENLABS_VOICE_ID="kENkNtk0xyzG09WW40xE")
    @patch("study.audio.french.synthesize", side_effect=NarrationError("Provider timeout; inspect usage."))
    def test_sample_preparation_failure_is_visible_from_the_header(self, provider):
        call_command("import_content", stdout=StringIO())
        prompt = Prompt.objects.select_related("theme__task__part").get(
            theme__task__part__slug="eo", theme__task__slug="tache-3", content_key="culture:p1",
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        self.page.locator("[data-eo3-toggle]").click()
        dialog = self.page.locator("[data-confirm-dialog]")
        dialog.get_by_role("button", name="Confirmer et préparer cet extrait", exact=True).click()
        self.enter_audio_pin()
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text("Provider timeout; inspect usage.")
        expect(self.page.locator("[data-eo3-toggle]")).to_be_disabled()
        dialog.locator("[data-confirm-accept]").click()
        self.assertEqual(self.page.locator("[data-eo3-audio]").count(), 0)
        provider.assert_called_once()

    @override_settings(ELEVENLABS_VOICE_ID="kENkNtk0xyzG09WW40xE")
    @patch("study.expression.eo.tache_3.audio.httpx.HTTPTransport")
    def test_verified_plan_rejection_then_configured_voice_change_prepares_and_plays(self, factory):
        responses = [
            upstream(json.dumps({
                "detail": {"code": "free_users_not_allowed", "message": "private provider detail"},
            }).encode(), "application/json", 403),
        ]
        requests = []

        def handle(request):
            requests.append(request)
            return responses.pop(0) if responses else timed_upstream(json.loads(request.content)["text"])

        factory.return_value = httpx.MockTransport(handle)
        call_command("import_content", stdout=StringIO())
        prompt = Prompt.objects.select_related("theme__task__part").get(content_key="culture:p1")
        url = self.live_server_url + prompt_detail_url(prompt)
        self.page.goto(url)
        self.page.locator("[data-eo3-toggle]").click()
        dialog = self.page.locator("[data-confirm-dialog]")
        dialog.locator("[data-confirm-accept]").click()
        self.enter_audio_pin()
        expect(dialog).to_contain_text("voix par défaut")
        expect(dialog).not_to_contain_text("private provider detail")
        dialog.locator("[data-confirm-accept]").click()
        self.page.reload()
        expect(self.page.locator("[data-eo3-toggle]")).to_be_disabled()
        self.assertEqual(len(requests), 1)
        with self.settings(ELEVENLABS_VOICE_ID="DefaultVoice"):
            self.page.reload()
            toggle = self.page.locator("[data-eo3-toggle]")
            expect(toggle).to_be_enabled()
            toggle.click()
            expect(dialog).to_contain_text("DefaultVoice")
            dialog.get_by_role("button", name="Annuler", exact=True).click()
            self.assertEqual(len(requests), 1)
            toggle.click()
            dialog.locator("[data-confirm-accept]").click()
            self.enter_audio_pin()
            audio = self.page.locator("[data-eo3-audio]")
            expect(self.page.locator("[data-eo3-seek]")).to_be_visible()
            self.assertTrue(audio.evaluate("audio => audio.paused"))
            toggle.click()
            self.page.wait_for_function("() => document.querySelector('[data-eo3-audio]').currentTime > 0")
            expect(toggle).to_have_attribute("aria-pressed", "true")
            toggle.click()
            expect(toggle).to_have_attribute("aria-pressed", "false")
        self.assertEqual(len(requests), 2)
        self.assertIn("/DefaultVoice/with-timestamps?", str(requests[-1].url))

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=1_000_000)
    @patch("study.expression.eo.tache_3.audio.httpx.HTTPTransport")
    def test_play_generates_missing_response_audio_then_plays_and_reuses_it(self, factory):
        requests = []

        def handle(request):
            requests.append(request)
            return timed_upstream(json.loads(request.content)["text"])

        factory.return_value = httpx.MockTransport(handle)
        preview_url = f"{PUBLIC_CLIPS}CancelledVoice/preview.mp3"
        self.voice_lookups["CancelledVoice"] = {
            "id": "CancelledVoice", "name": "Preview voice", "preview_url": preview_url,
            "preview_in_french": False,
        }
        call_command("import_content", stdout=StringIO())
        prompt = Prompt.objects.select_related("theme__task__part").exclude(
            content_key="culture:p1",
        ).filter(theme__task__part__slug="eo", theme__task__slug="tache-3").order_by("pk").first()
        self.page.goto(self.live_server_url + prompt_detail_url(prompt))
        toggle = self.page.locator("[data-eo3-toggle]")
        expect(toggle).to_be_enabled()
        toggle.click()
        expect(self.page.locator("[data-confirm-dialog]")).to_be_hidden()
        pin_dialog = self.page.locator("[data-audio-pin-dialog]")
        expect(pin_dialog).to_be_visible()
        chooser = pin_dialog.locator("[data-audio-voice-choice]")
        expect(chooser).to_have_text("Voix par défaut")
        expect(chooser).to_be_focused()
        expect(pin_dialog.get_by_role("button", name="Voix au hasard")).to_be_disabled()
        expect(pin_dialog.locator("[data-audio-voice-status]")).to_have_text("")
        chooser.press("Space")
        expect(chooser).to_have_attribute("aria-expanded", "true")
        chooser.press("Escape")
        expect(chooser).to_have_attribute("aria-expanded", "false")
        expect(pin_dialog).to_be_visible()
        chooser.click()
        manual = pin_dialog.get_by_role("button", name="Autre voix (saisir un ID)", exact=True)
        manual.click()
        voice = pin_dialog.get_by_label("ID de voix (facultatif)")
        expect(voice).to_be_visible()
        self.assertTrue(voice.evaluate("""input => {
            const radius = parseFloat(getComputedStyle(input).borderTopLeftRadius);
            return radius > 0 && radius < input.offsetHeight / 2;
        }"""))
        voice.fill("CancelledVoice")
        self.assertFalse(any("voice_id=CancelledVoice" in url for url in self.requests))
        voice.press("Enter")
        preview = self.play_voice_preview(
            pin_dialog, pin_dialog.get_by_role("button", name="Extrait : Preview voice"), preview_url,
        )
        self.assertEqual(len(requests), 0)
        self.page.set_viewport_size({"width": 320, "height": 360})
        submit_box = pin_dialog.locator("[type=submit]").bounding_box()
        self.assertGreaterEqual(submit_box["y"], 0)
        self.assertLessEqual(submit_box["y"] + submit_box["height"], 361)
        self.assertTrue(pin_dialog.evaluate("dialog => dialog.scrollWidth <= dialog.clientWidth"))
        self.page.set_viewport_size({"width": 390, "height": 844})
        pin_dialog.locator("[data-audio-pin-cancel]").first.click()
        self.assertTrue(preview.evaluate("audio => audio.paused && !audio.hasAttribute('src')"))
        expect(toggle).to_be_enabled()
        expect(self.page.locator("[data-eo3-audio]")).to_have_count(0)
        toggle.click()
        expect(chooser).to_have_text("Voix par défaut")
        expect(voice).to_be_hidden()
        chooser.click()
        manual.click()
        expect(voice).to_have_value("")
        voice.fill("BrowserVoice")
        pin_dialog.get_by_role("button", name="Rechercher un extrait").click()
        expect(pin_dialog.locator("[data-audio-voice-status]")).to_contain_text("Aucun extrait public")
        self.enter_audio_pin("incorrect")
        expect(pin_dialog.locator("[data-audio-pin-error]")).to_contain_text("incorrect")
        expect(chooser).to_have_text("Autre voix (saisir un ID)")
        expect(voice).to_have_value("BrowserVoice")
        self.assertEqual(len(requests), 0)
        self.enter_audio_pin()
        audio = self.page.locator("[data-eo3-audio]")
        expect(self.page.locator("[data-eo3-seek]")).to_be_visible()
        self.page.wait_for_function("() => document.querySelector('[data-eo3-audio]').currentTime > 0")
        expect(toggle).to_have_attribute("aria-pressed", "true")
        toggle.click()
        expect(toggle).to_have_attribute("aria-pressed", "false")
        expect(pin_dialog.locator("[data-audio-pin-input]")).to_have_value("")
        expect(pin_dialog.locator("[data-audio-voice-input]")).to_have_value("")
        self.assertFalse(any(AUDIO_PIN in url for url in self.requests))
        self.assertNotIn(AUDIO_PIN, self.page.evaluate("JSON.stringify({...localStorage, ...sessionStorage})"))
        with self.settings(ADMIN_PIN=""):
            self.page.reload()
            expect(self.page.locator("[data-eo3-audio]")).to_have_count(1)
            self.page.locator("[data-eo3-toggle]").click()
            self.page.wait_for_function("() => document.querySelector('[data-eo3-audio]').currentTime > 0")
            expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
        self.assertEqual(len(requests), 1)
        self.assertIn("/BrowserVoice/with-timestamps?", str(requests[0].url))

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=100000)
    @patch("study.audio.french.synthesize", return_value=AUDIO)
    def test_private_reader_never_offers_paid_preparation_even_when_generation_is_enabled(self, provider):
        self.private_presentation()
        read = self.page.get_by_role("button", name="Lire ma présentation en français")
        read.click()
        self.assertEqual(self.page.evaluate("__spoken.length"), 1)
        expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
        expect(self.page.locator("[data-confirm-dialog]")).to_be_hidden()
        self.assert_no_general_audio_requests()
        self.page.locator("[data-narrator-close]").click()
        with self.settings(ADMIN_PIN=""):
            read.click()
            self.assertEqual(self.page.evaluate("__spoken.length"), 2)
        provider.assert_not_called()
        self.assertFalse(FrenchNarration.objects.exists())
        self.assert_no_general_audio_requests()

    def test_private_voice_loading_resumes_when_local_voices_become_available(self):
        self.private_presentation()
        self.page.evaluate("() => speechSynthesis.getVoices = () => []")
        self.page.get_by_role("button", name="Lire ma présentation en français").click()
        expect(self.page.locator("[data-narrator-status]")).to_contain_text("Chargement")
        self.assertEqual(self.page.evaluate("__spoken.length"), 0)
        self.page.evaluate("""() => {
          speechSynthesis.getVoices = () => [{
            name: "Audrey Premium", lang: "fr-FR", localService: true
          }];
          window.__voiceHandlers.forEach(handler => handler());
        }""")
        self.assertEqual(self.page.evaluate("__spoken[0].voice"), "Audrey Premium")
        self.assert_no_general_audio_requests()

    def test_stopping_reader_cancels_pending_local_voice_loading(self):
        self.private_presentation()
        self.page.clock.install()
        self.page.evaluate("() => speechSynthesis.getVoices = () => []")
        self.page.get_by_role("button", name="Lire ma présentation en français").click()
        expect(self.page.locator("[data-narrator-status]")).to_contain_text("Chargement")
        self.page.locator("[data-narrator-close]").click()
        self.page.evaluate("""() => {
          speechSynthesis.getVoices = () => [{
            name: "Audrey Premium", lang: "fr-FR", localService: true
          }];
          window.__voiceHandlers.forEach(handler => handler());
        }""")
        self.page.clock.fast_forward(2000)
        expect(self.page.locator("[data-narrator]")).to_be_hidden()
        self.assertEqual(self.page.evaluate("__spoken.length"), 0)
        self.assert_no_general_audio_requests()

    @override_settings(FRENCH_AUDIO_ENABLED=False, ELEVENLABS_API_KEY="")
    def test_general_read_does_not_depend_on_elevenlabs_settings(self):
        self.writing()
        self.page.locator(".writing-response-controls [data-read-aloud]").first.click()
        self.assertEqual(self.page.evaluate("__spoken.length"), 1)
        self.assert_no_general_audio_requests()

    def test_public_read_uses_french_browser_default_before_voice_metadata_loads(self):
        self.writing()
        self.page.evaluate("() => speechSynthesis.getVoices = () => []")
        self.page.locator(".writing-response-controls [data-read-aloud]").first.click()
        self.assertEqual(self.page.evaluate("__spoken.length"), 1)
        self.assertEqual(self.page.evaluate("__utterances[0].lang"), "fr-FR")
        self.assertIsNone(self.page.evaluate("__utterances[0].voice || null"))
        self.assert_no_general_audio_requests()

    def test_unsupported_browser_hides_native_controls_without_using_cloud(self):
        script = (
            'Object.defineProperty(window, "speechSynthesis", {value: undefined, configurable: true});'
            + (settings.BASE_DIR / "study/static/study/js/audio/speech.js").read_text()
        )
        self.page.route(
            re.compile(r".*/study/js/audio/speech\.js(?:\?.*)?$"),
            lambda route: route.fulfill(body=script, content_type="application/javascript"),
        )
        self.writing()
        expect(self.page.locator(".writing-response-controls [data-read-aloud]").first).to_be_hidden()
        self.assertFalse(self.page.evaluate("HeureuxNarrator.supported"))
        self.assertEqual(self.page.evaluate("__spoken.length"), 0)
        self.assert_no_general_audio_requests()

    def test_confirmation_icons_match_the_action_and_reset_between_dialogs(self):
        self.page.goto(self.live_server_url + "/")
        dialog = self.page.locator("[data-confirm-dialog]")
        for options, icon in (
            ({"tone": "safe"}, "safe"),
            ({"tone": "safe", "icon": "download"}, "download"),
            ({"tone": "danger", "icon": "download"}, "danger"),
            ({"tone": "safe"}, "safe"),
        ):
            with self.subTest(icon=icon):
                self.page.evaluate("(options) => { window.HeureuxConfirm(options); }", options)
                expect(dialog).to_be_visible()
                visible = dialog.locator("[data-confirm-accept] svg:visible")
                expect(visible).to_have_count(1)
                expect(visible).to_have_attribute("data-confirm-icon", icon)
                dialog.get_by_role("button", name="Annuler", exact=True).click()
                expect(dialog).to_be_hidden()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=1_000_000, ON_VERCEL=False)
    @patch("study.audio.french.synthesize")
    def test_disconnecting_on_a_subject_blocks_audio_preparation_before_the_pin(self, provider):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        sujet = factories.make_writing_sujet(task)
        self.page.goto(self.live_server_url + reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk]))
        toggle = self.page.locator("#ee2-response-player [data-eo3-toggle]")
        self.context.set_offline(True)
        expect(self.page.locator("[data-offline-badge]")).to_be_visible()
        toggle.click()
        expect(self.page.locator("[data-connection-notice]")).to_contain_text("connexion Internet")
        expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
        self.assertFalse(any("/preparer/" in url for url in self.requests))
        self.context.set_offline(False)
        expect(self.page.locator("[data-offline-badge]")).to_be_hidden()
        expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
        toggle.click()
        expect(self.page.locator("[data-audio-pin-dialog]")).to_be_visible()
        provider.assert_not_called()

    def open_offline_library(self):
        cookies = self.context.cookies()
        self.context.close()
        self.context = self.browser.new_context(service_workers="allow")
        self.context.add_cookies(cookies)
        self.context.add_init_script(LOCAL_SPEECH)
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.goto(self.live_server_url + reverse("study:offline_library"))
        self.page.locator("[data-offline-personal]").click()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_offline_listening_plays_saved_audio_then_keeps_the_picture_and_device_voice(self, provider):
        from study.catalogue import loader as content
        from study.management.commands.import_content import Command

        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        Command()._import_comprehension_tests([replace(test, questions=test.questions[:2], expected_question_count=2)])
        take = working_listening_recording(test.slug, 1)
        take.status = "ready"
        take.save(update_fields=["status"])
        EO3Narration.objects.create(
            pk=take.pk, group=take.target_group, voice_id=take.voice_id, model_id=take.model_id,
            audio=listening_mp3("anullsrc=r=44100:cl=mono:d=5"),
        )
        self.open_offline_library()
        self.page.locator("[data-offline-audio-option]").check()
        self.page.locator("[data-offline-all]").click()
        row = self.page.locator(".offline-entry .offline-open")
        expect(row).to_contain_text("2 questions · 1 audio", timeout=20000)
        self.page.evaluate("localStorage.setItem('theme', 'reader')")
        self.context.set_offline(True)
        self.page.goto(self.live_server_url + reverse("study:comprehension_oral_question_study", args=[test.slug, 1]))
        picture = self.page.locator(".co-picture")
        expect(picture).to_have_attribute("src", re.compile("^blob:"))
        expect(picture).not_to_have_js_property("naturalWidth", 0)
        audio = self.page.locator("[data-offline-audio]")
        expect(audio).to_have_attribute("src", re.compile("^blob:"))
        play = self.page.locator("[data-co-audio-target]")
        play.click()
        expect(audio).not_to_have_js_property("currentTime", 0)
        self.page.get_by_role("button", name="Voir la réponse").click()
        expect(audio).to_have_js_property("paused", True)
        expect(self.page.locator(".co-feedback [data-co-transcript]")).to_be_visible()
        self.page.get_by_role("button", name="Sommaire").click()
        self.page.locator("[data-offline-home]").click()
        self.page.locator("[data-offline-storage] summary").click()
        self.page.locator("[data-offline-remove-audio]").click()
        self.page.locator("[data-confirm-accept]").click()
        expect(row).not_to_contain_text("audio")
        self.page.get_by_role("button", name="Reprendre").click()
        expect(picture).not_to_have_js_property("naturalWidth", 0)
        expect(audio).to_have_count(0)
        play.click()
        self.assert_spoken_question(test.questions[0])
        self.page.get_by_role("button", name="Question suivante").click()
        play.click()
        self.assert_spoken_question(test.questions[1])
        provider.assert_not_called()
        self.assertFalse(FrenchNarrationBudget.objects.exists())

    def test_offline_audio_update_keeps_the_previous_theme_on_failure_then_plays_locally(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        first = factories.make_writing_sujet(task, order=1)
        self.open_offline_library()
        self.page.locator("[data-offline-all]").click()
        row = self.page.locator(".offline-entry .offline-open")
        expect(row).to_contain_text("1 fiche", timeout=20000)

        second = factories.make_writing_sujet(task, order=2)
        takes = [saved_writing_take(sujet) for sujet in (first, second)]
        EO3Narration.objects.filter(pk__in=[take.fingerprint for take in takes]).update(audio=self.silent_audio)
        partial = "**/" + takes[1].fingerprint + "/"
        self.page.route(partial, lambda route: route.fulfill(status=206, body=AUDIO, content_type="audio/mpeg"))
        self.page.locator("[data-offline-storage] summary").click()
        self.page.locator("[data-offline-add-audio]").click()
        expect(self.page.locator("[data-offline-status]")).to_contain_text("indisponible")
        expect(row).to_contain_text("1 fiche")
        self.page.unroute(partial)
        self.page.locator("[data-offline-add-audio]").click()
        expect(row).to_contain_text("2 fiches · 2 audios")
        self.page.evaluate("""() => {
          localStorage.setItem("theme", "reader");
          localStorage.setItem("layout", "tablet");
        }""")
        self.context.set_offline(True)
        self.page.set_viewport_size({"width": 1404, "height": 1872})
        self.page.goto(self.live_server_url + reverse(
            "study:writing_sujet_detail", args=["ee", task.slug, first.pk],
        ))
        audio = self.page.locator("[data-eo3-audio]")
        expect(audio).to_have_attribute("src", re.compile("^blob:"))
        self.assertGreater(self.page.locator(".offline-document").bounding_box()["width"], 1404 * 0.9)
        self.page.locator("[data-eo3-toggle]").click()
        expect(audio).not_to_have_js_property("currentTime", 0)
        self.page.locator("[data-offline-list]").click()
        self.page.locator("[data-offline-home]").click()
        self.page.locator("[data-offline-storage] summary").click()
        self.page.locator("[data-offline-remove-audio]").click()
        self.page.locator("[data-confirm-accept]").click()
        expect(row).not_to_contain_text("audios")
        self.page.get_by_role("button", name="Reprendre").click()
        expect(self.page.locator(".t1-response__body")).to_be_visible()
        expect(self.page.locator("[data-eo3-player]")).to_have_count(0)
        self.page.get_by_role("button", name="Télécharger l’audio", exact=True).click()
        expect(self.page.locator("[data-connection-notice]")).to_contain_text("ElevenLabs")
        self.context.set_offline(False)
        expect(self.page.locator("[data-offline-online]")).to_have_attribute("href", reverse(
            "study:writing_sujet_detail", args=["ee", task.slug, first.pk],
        ))
        expect(self.page.locator("[data-offline-online]")).to_be_visible()
        expect(self.page.locator("[data-offline-get-audio]")).to_be_hidden()
        self.context.set_offline(True)
        expect(self.page.locator("[data-offline-get-audio]")).to_be_visible()
        expect(self.page.locator("[data-offline-online]")).to_be_hidden()
        expect(self.page.locator(".t1-response__body")).to_be_visible()
        self.assertFalse(FrenchNarrationBudget.objects.exists())

    def test_ee2_tablet_portrait_gives_the_prompt_player_and_answer_the_full_width(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        factories.make_writing_sujet(task, order=1)
        sujet = factories.make_writing_sujet(task, order=2)
        factories.make_writing_sujet(task, order=3)
        self.cached_audio(saved_writing_take(sujet), 20)
        self.page.set_viewport_size({"width": 930, "height": 1240})
        self.page.goto(self.live_server_url + reverse(
            "study:writing_sujet_detail", args=["ee", task.slug, sujet.pk],
        ))
        grid = self.page.locator(".detail-grid")
        prompt = grid.locator(".ee-subject-consigne")
        player = grid.locator("#ee2-response-player .eo3-audio__row")
        answer = grid.locator(".section-card--model")
        progress = grid.locator(".response-sidebar-card--status")
        text = answer.locator(".t1-response__body")
        font_size = "el => parseFloat(getComputedStyle(el).fontSize)"
        original_size = text.evaluate(font_size)
        normal = answer.bounding_box()
        self.assertGreater(progress.bounding_box()["x"], normal["x"] + normal["width"])

        self.page.locator("[data-nav-more] summary").click()
        self.page.get_by_role("button", name="Tablette", exact=True).click()
        self.page.keyboard.press("Escape")
        for width, height in ((930, 1240), (1024, 1366), (1404, 1872)):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": height})
                bounds = grid.bounding_box()
                self.assertGreater(bounds["width"], width * 0.9)
                bottom = bounds["y"]
                for block in (prompt, player, answer, progress):
                    box = block.bounding_box()
                    self.assertAlmostEqual(box["x"], bounds["x"], delta=1)
                    self.assertAlmostEqual(box["width"], bounds["width"], delta=1)
                    self.assertGreaterEqual(box["y"], bottom)
                    bottom = box["y"] + box["height"]
                self.assertGreater(text.evaluate(font_size), original_size)
                self.assertGreater(prompt.locator("p").evaluate(font_size), original_size)
                self.assertGreaterEqual(player.locator("[data-eo3-toggle]").bounding_box()["height"], 44)
                self.assertTrue(self.page.evaluate(
                    "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"
                ))

        self.page.set_viewport_size({"width": 1240, "height": 930})
        landscape = answer.bounding_box()
        self.assertGreater(progress.bounding_box()["x"], landscape["x"] + landscape["width"])
        self.assertEqual(text.evaluate(font_size), original_size)
        self.page.set_viewport_size({"width": 930, "height": 1240})
        self.assertGreater(progress.bounding_box()["y"], answer.bounding_box()["y"])
        self.assertGreater(text.evaluate(font_size), original_size)

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=10000)
    @patch("study.audio.french.synthesize")
    def test_ee3_reading_skips_documents_and_follows_the_title_and_both_parts(self, provider):
        prompt = ee3_audio_prompt()
        path = prompt_detail_url(prompt)
        model = prompt.model_content
        fields = [prompt.text, model["reformulation"], model["position"], model["position_claire"]]
        text = "\n\n".join(fields)
        starts = [index * 0.01 for index in range(len(text))]
        provider.return_value = AUDIO, word_timings(text, list(text), starts, [t + 0.01 for t in starts])
        player = self.client.get(path).context["ee3_audio"]
        reply = self.client.post(player["prepare_url"], {
            "pin": AUDIO_PIN, "confirm_cost": True,
        }, content_type="application/json")
        self.assertEqual(reply.status_code, 200, reply.content)
        self.cached_audio(provider.call_args.args[0], 20)
        self.page.goto(self.live_server_url + path)
        answer = self.page.locator("#ee3-response-player-text")
        expect(answer.locator("[data-read-aloud-text]")).to_have_attribute("data-read-aloud-value", text)
        player = self.page.locator("#ee3-response-player")
        player.locator("[data-eo3-toggle]").click()
        self.page.wait_for_function("() => document.querySelector('#ee3-response-player audio').currentTime > 0")
        audio = player.locator("audio")
        for index, selector in enumerate((
            "[data-eo3-read-prompt]", ".ee-response-card__head h2",
            ".section-card--ee-synthese p", ".section-card--ee-point-de-vue p",
        )):
            with self.subTest(selector=selector):
                time = starts[text.index(fields[index])] + 0.02
                audio.evaluate("(a, t) => { a.pause(); a.currentTime = t; }", time)
                self.page.wait_for_function("""selector => {
                    const range = [...CSS.highlights.get('eo3-reading')][0];
                    return range && document.querySelector(selector).contains(range.startContainer);
                }""", arg=selector, timeout=3000)
        self.page.locator("[data-eo3-series-toggle]").click()
        self.page.wait_for_function("() => document.querySelector('[data-eo3-series-audio]').currentTime > 0")
        expect(self.page.locator("[data-eo3-series-title]")).to_have_attribute("href", self.live_server_url + path)
        provider.assert_called_once()

    def test_ee2_reader_follows_whole_sentences_across_formatting_and_seeks(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        sujet = factories.make_writing_sujet(
            task, prompt="Racontez votre voyage.",
            versions=("Bonjour.\n\n" * 16 + "Enfin, nous **sommes** arrivés. Le soleil brille.",),
        )
        self.cached_audio(saved_writing_take(sujet, timing=[
            [["Racontez", 0, 150]],
            [["Enfin", 200, 2000], ["nous", 2000, 3000], ["sommes", 3000, 4000],
             ["arrivés", 4000, 5000], ["Le", 5000, 6000], ["soleil", 6000, 7000], ["brille", 7000, 8000]],
        ]), 20)
        self.page.add_init_script("""
            localStorage.setItem("theme", "reader");
            localStorage.setItem("readerAudio", "sentence");
        """)
        self.page.goto(self.live_server_url + reverse(
            "study:writing_sujet_detail", args=["ee", task.slug, sujet.pk],
        ))
        player = self.page.locator("#ee2-response-player")
        answer = self.page.locator("#ee2-response-player-text")
        before = answer.inner_html()
        expect(player.get_by_role("button", name="Surligner la phrase lue")).to_be_visible()
        player.locator("[data-eo3-toggle]").click()
        self.page.wait_for_function("""() => {
            const [phrase] = CSS.highlights.get("eo3-reading");
            if (!phrase || phrase.toString() !== "Enfin, nous sommes arrivés.") return false;
            const box = phrase.getBoundingClientRect();
            return box.top > 60 && box.bottom < innerHeight;
        }""")
        audio = player.locator("audio")
        audio.evaluate("""audio => {
            audio.pause();
            window.firstPhrase = [...CSS.highlights.get("eo3-reading")][0];
            audio.currentTime = 3.5;
        }""")
        self.page.wait_for_function("() => !document.querySelector('[data-eo3-audio]').seeking")
        self.assertTrue(self.page.evaluate("CSS.highlights.get('eo3-reading').has(firstPhrase)"))
        audio.evaluate("audio => { audio.currentTime = 6.5; }")
        self.page.wait_for_function("""() => [...CSS.highlights.get("eo3-reading")][0]?.toString() === "Le soleil brille." """)
        self.page.locator("[data-nav-toggle]").click()
        self.page.locator("[data-nav-more] summary").click()
        self.page.get_by_role("button", name="Liseuse sombre").click()
        self.assertEqual(self.page.evaluate("""() => {
            const [range] = CSS.highlights.get("eo3-reading");
            const style = getComputedStyle(range.startContainer.parentElement, "::highlight(eo3-reading)");
            return [range.toString(), style.color, style.backgroundColor];
        }"""), ["Le soleil brille.", "rgb(0, 0, 0)", "rgb(255, 255, 255)"])
        self.page.get_by_role("button", name="Réglages de lecture", exact=True).click()
        self.page.get_by_role("button", name="Mot par mot").click()
        self.page.keyboard.press("Escape")
        expect(player.get_by_role("button", name="Surligner le mot lu")).to_be_visible()
        self.assertEqual(self.page.evaluate("[...CSS.highlights.get('eo3-reading')][0].toString()"), "soleil")
        self.assertEqual(answer.inner_html(), before)

    def test_ee2_timed_player_controls_and_read_along_follow_the_active_card(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        factories.make_writing_sujet(task, order=1)
        sujet = factories.make_writing_sujet(
            task, order=2, prompt="Analysez le sujet d'examen suivant : INFOS FAMILLES Lisez ceci.\nConsigne à suivre.",
            versions=("**Écoutez** la réponse modèle.",),
        )
        personal = PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body="Bonjour, voici mon article.")
        following = factories.make_writing_sujet(task, order=3)
        self.cached_audio(saved_writing_take(sujet, personal=personal), 20)
        self.cached_audio(saved_writing_take(sujet, timing=[
            [["Lisez", 0, 100], ["ceci", 100, 200], ["Consigne", 300, 1000]],
            [["Écoutez", 1400, 5000]],
        ]), 20)
        self.cached_audio(saved_writing_take(following), 20)
        path = reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk], query={"deduplicate": "0"})
        self.page.set_viewport_size({"width": 1280, "height": 900})
        self.page.goto(self.live_server_url + path)
        expect(self.page.locator("[data-eo3-read-prompt]")).to_have_text(
            "Lisez ceci.\nConsigne à suivre.", use_inner_text=True,
        )
        main = self.page.locator("#ee2-response-player")
        audio = main.locator("[data-eo3-audio]")
        expect(main.locator("[data-timed-download]")).to_have_attribute("download", re.compile(r"^heureux-ee2-.+\.mp3$"))
        expect(main.locator("[data-eo3-nav]")).to_have_count(2)
        expect(self.page.locator(".section-card [data-timed-response]")).to_have_count(0)
        self.assertTrue(main.evaluate("""player => {
            const card = player.nextElementSibling;
            const progress = player.closest('.detail-grid').querySelector('.response-sidebar-card--status');
            const bar = player.getBoundingClientRect();
            const response = card.getBoundingClientRect();
            const sidebar = progress.getBoundingClientRect();
            return card.matches('.section-card') && bar.left === response.left &&
                bar.right === response.right && sidebar.left >= bar.right && sidebar.top <= bar.top;
        }"""))
        self.page.set_viewport_size({"width": 320, "height": 740})
        self.assertTrue(main.locator(".eo3-audio__row").evaluate("""row => {
            const bounds = row.getBoundingClientRect();
            return document.documentElement.scrollWidth <= innerWidth &&
                [...row.querySelectorAll("a, button, input")].every(control => {
                    const box = control.getBoundingClientRect();
                    return !box.width || (box.left >= bounds.left - 1 && box.right <= bounds.right + 1);
                });
        }"""))
        speed = main.locator("[data-eo3-speed-toggle]")
        speed.scroll_into_view_if_needed()
        speed.click()
        menu = main.get_by_role("menu")
        expect(menu).to_be_in_viewport(ratio=0.99)
        menu.get_by_role("menuitemradio", name="1,25×", exact=True).click()
        main.locator("[data-eo3-loop]").click()
        playback = main.locator("[data-eo3-toggle]")
        playback.click()
        expect(playback).to_have_attribute("aria-pressed", "true")
        self.page.wait_for_function("() => document.querySelector('#ee2-response-player audio').duration === 20")
        main.locator("[data-eo3-seek]").evaluate("""input => {
            input.value = 500;
            input.dispatchEvent(new Event('input', {bubbles: true}));
        }""")
        self.page.wait_for_function("""() => {
            const audio = document.querySelector('#ee2-response-player audio');
            return !audio.seeking && audio.currentTime >= 9.9;
        }""")
        playback.click()
        expect(playback).to_have_attribute("aria-pressed", "false")
        restart = main.get_by_role("button", name="Revenir au début")
        # Start a seek in the same click so it is still pending when restart runs.
        restart.evaluate("""button => {
            const audio = button.closest('[data-eo3-player]').querySelector('audio');
            button.addEventListener('click', () => { audio.currentTime = 15; }, {once: true});
        }""")
        restart.click()
        expect(playback).to_have_attribute("aria-pressed", "true")
        self.page.wait_for_function("""() => {
            const audio = document.querySelector('#ee2-response-player audio');
            return !audio.seeking && audio.currentTime > 0 && audio.currentTime < 2;
        }""")

        model = self.page.locator("#ee2-response-model-1")
        body = self.page.locator(".section-card--model [data-timed-response-text]")
        prose = body.inner_html()
        model.locator("[data-eo3-toggle]").click()
        expect(playback).to_have_attribute("aria-pressed", "false")
        self.page.wait_for_function("""() => {
            const ranges = CSS.highlights.get('eo3-reading');
            const range = ranges && [...ranges][0];
            return range && range.toString() === 'Consigne' &&
                range.startContainer.parentElement.closest('[data-eo3-read-prompt]');
        }""")
        self.page.wait_for_function("""() => {
            const ranges = CSS.highlights.get('eo3-reading');
            const range = ranges && [...ranges][0];
            return range && range.toString() === 'Écoutez' &&
                range.startContainer.parentElement.closest('.section-card--model [data-timed-response-text]');
        }""")
        self.assertEqual(body.inner_html(), prose)
        playback.click()
        expect(model.locator("[data-eo3-toggle]")).to_have_attribute("aria-pressed", "false")
        self.assertTrue(model.locator("audio").evaluate("audio => audio.paused"))
        self.assertTrue(self.page.evaluate("""() => [...CSS.highlights.get('eo3-reading')].every(
            range => !range.startContainer.parentElement.closest('.section-card--model')
        )"""))

        main.get_by_role("link", name="Sujet suivant et lecture").click()
        self.page.wait_for_url(self.live_server_url + reverse(
            "study:writing_sujet_detail", args=["ee", task.slug, following.pk], query={"deduplicate": "0"},
        ))
        expect(main.locator("[data-eo3-speed-toggle]")).to_have_text("1,25×")
        expect(main.locator("[data-eo3-loop]")).to_have_attribute("aria-pressed", "true")
        self.page.wait_for_function("""() => {
            const audio = document.querySelector('#ee2-response-player audio');
            const status = document.querySelector('#ee2-response-player [data-eo3-audio-status]');
            return audio.currentTime > 0 || status.textContent === 'Touchez lecture pour écouter.';
        }""")

    @patch("study.audio.french.synthesize")
    def test_restored_writing_audio_plays_without_preparation_and_keeps_read_along(self, provider):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        sujet = factories.make_writing_sujet(
            task, prompt="Analysez le sujet d'examen suivant : Racontez votre expérience.",
            versions=("Mon récit.",),
        )
        timing = [
            [
                ["Analysez", 0, 80], ["le", 100, 180], ["sujet", 200, 280],
                ["d'examen", 300, 380], ["suivant", 400, 480],
                ["Racontez", 1000, 2200], ["votre", 2300, 2600], ["expérience", 2700, 3200],
            ],
            [["Mon", 3500, 3900], ["récit", 4000, 4800]],
        ]
        with patch("study.expression.ee.audio.display_writing_prompt", side_effect=lambda text: text):
            original = saved_writing_take(sujet, timing=timing)
        sujet.prompt = "Racontez votre expérience."
        sujet.save(update_fields=["prompt"])
        with patch("study.expression.ee.audio_cleanup.trim_recording", return_value=b"restored-audio"):
            call_command("restore_writing_audio", stdout=StringIO())
        restored = EO3Narration.objects.exclude(pk=original.fingerprint).get()
        self.cached_audio(restored, 5)
        self.page.goto(self.live_server_url + reverse(
            "study:writing_sujet_detail", args=["ee", task.slug, sujet.pk],
        ))
        player = self.page.locator("#ee2-response-player")
        expect(player.locator("audio")).to_have_attribute("src", re.compile(restored.pk))
        expect(player.locator("[data-timed-download]")).to_have_attribute("href", re.compile(restored.pk))
        player.locator("[data-eo3-toggle]").click()
        expect(player.locator("[data-eo3-toggle]")).to_have_attribute("aria-pressed", "true")
        self.page.wait_for_function("""() => {
          const ranges = CSS.highlights.get('eo3-reading');
          const range = ranges && [...ranges][0];
          return range && range.toString() === 'Racontez';
        }""")
        expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
        provider.assert_not_called()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=1_000_000, ON_VERCEL=False)
    @patch("study.audio.french.synthesize")
    def test_voice_preview_is_silenced_before_dismissal_and_can_play_again(self, provider):
        clip = f"{PUBLIC_CLIPS}DefaultVoice/preview.mp3"
        self.voice_catalogue = {
            "default": {"id": "DefaultVoice", "name": "Voix de lecture", "preview_url": clip},
            "voices": [],
        }
        self.writing("tache-2")
        for dismissal in ("collapse", "backdrop", "escape", "cancel", "programmatic"):
            with self.subTest(dismissal=dismissal):
                toggle = self.page.locator("#ee2-response-player [data-eo3-toggle]")
                expect(toggle).to_be_enabled()
                toggle.click()
                dialog = self.page.locator("[data-audio-pin-dialog]")
                button = dialog.get_by_role("button", name="Extrait : Voix de lecture")
                preview = self.play_voice_preview(dialog, button, clip)
                self.assertFalse(preview.evaluate("audio => audio.muted"))
                preview.evaluate("""audio => {
                    window.__previewStops = [];
                    const pause = audio.pause.bind(audio);
                    audio.pause = () => {
                        window.__previewStops.push({
                            muted: audio.muted,
                            open: audio.closest("dialog").open,
                            expanded: !document.querySelector("[data-audio-voice-options]").hidden
                        });
                        return pause();
                    };
                }""")
                if dismissal == "collapse":
                    choice = dialog.locator("[data-audio-voice-choice]")
                    choice.click()
                    choice.click()
                elif dismissal == "backdrop":
                    self.page.mouse.click(1, 1)
                elif dismissal == "escape":
                    self.page.keyboard.press("Escape")
                elif dismissal == "cancel":
                    dialog.get_by_role("button", name="Annuler", exact=True).click()
                else:
                    dialog.evaluate("node => node.close()")
                silenced = preview.evaluate("audio => audio.paused && audio.muted && !audio.hasAttribute('src')")
                stops = self.page.evaluate("window.__previewStops")
                if dismissal == "collapse":
                    expect(dialog).to_be_visible()
                    dialog.get_by_role("button", name="Annuler", exact=True).click()
                expect(dialog).to_be_hidden()
                preview.evaluate("audio => { delete audio.pause; }")
                self.assertTrue(silenced)
                self.assertTrue(stops)
                self.assertTrue(all(stop["muted"] for stop in stops), stops)
                self.assertTrue(stops[0]["open"], stops)
                if dismissal == "collapse":
                    self.assertTrue(stops[0]["expanded"], stops)
        provider.assert_not_called()

    @override_settings(
        ADMIN_PIN="", FRENCH_AUDIO_GENERATION_ENABLED=True,
        FRENCH_AUDIO_CHARACTER_BUDGET=1_000_000, ON_VERCEL=False,
    )
    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_admin_can_prepare_ee2_audio_after_one_confirmation_without_a_pin(self, provider):
        self.user.username = "corn"
        self.user.is_staff = self.user.is_superuser = True
        self.user.save(update_fields=["username", "is_staff", "is_superuser"])
        self.voice_catalogue["voices"] = [{"id": "WritingVoice", "name": "Camille", "preview_url": None}]
        self.writing("tache-2")
        player = self.page.locator("#ee2-response-player")
        prepare_url = self.live_server_url + player.locator("[data-eo3-prepare]").get_attribute("data-eo3-prepare")
        requests = []
        self.page.on("request", lambda request: requests.append(request.post_data_json) if request.url == prepare_url else None)

        play = player.locator("[data-eo3-toggle]")
        play.click()
        dialog = self.page.locator("[data-audio-pin-dialog]")
        expect(dialog).to_contain_text("crédits ElevenLabs")
        expect(dialog.get_by_label("Code", exact=True)).to_be_hidden()
        expect(self.page.locator("[data-confirm-dialog]")).to_be_hidden()
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        expect(play).to_be_enabled()
        self.assertEqual(requests, [])
        provider.assert_not_called()

        play.click()
        dialog.locator("[data-audio-voice-choice]").click()
        dialog.get_by_role("button", name="Camille", exact=True).click()
        dialog.get_by_role("button", name="Télécharger l’audio", exact=True).click()
        expect(player.locator("[data-timed-download]")).to_be_visible()
        self.assertEqual(len(requests), 1)
        self.assertIs(requests[0]["confirm_cost"], True)
        self.assertNotIn("pin", requests[0])
        self.assertEqual(provider.call_args.args[0].voice_id, "WritingVoice")
        provider.assert_called_once()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=1_000_000, ON_VERCEL=False)
    @patch("study.audio.french.synthesize")
    def test_ee2_preparing_the_model_leaves_the_private_player_intact(self, provider):
        provider.return_value = self.silent_audio, TIMING
        default_clip = f"{PUBLIC_CLIPS}DefaultVoice/preview.mp3"
        listed_clip = f"{PUBLIC_CLIPS}WritingVoice/french.mp3"
        self.voice_catalogue = {
            "default": {"id": "DefaultVoice", "name": "Voix de lecture", "preview_url": default_clip},
            "voices": [
                {"id": "WritingVoice", "name": "Camille", "preview_url": listed_clip, "preview_in_french": True},
                {"id": "NarratingVoice", "name": "Sacha", "preview_url": None},
            ],
        }
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        sujet = factories.make_writing_sujet(task, versions=("Voici le récit modèle.",))
        personal = PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body="Bonjour, voici mon récit.")
        private_take = saved_writing_take(sujet, personal=personal)
        self.cached_audio(private_take, 20)
        self.page.goto(self.live_server_url + reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk]))
        main = self.page.locator("#ee2-response-player")
        main.locator("[data-eo3-toggle]").click()
        self.page.wait_for_function("() => document.querySelector('#ee2-response-player audio').currentTime > 0")
        model = self.page.locator("#ee2-response-model-1")
        model.locator("[data-eo3-toggle]").click()
        pin_dialog = self.page.locator("[data-audio-pin-dialog]")
        expect(pin_dialog.locator("[data-audio-pin-description]")).to_be_hidden()
        expect(pin_dialog).not_to_contain_text("Écoutez les extraits sans dépenser de crédits")
        chooser = pin_dialog.locator("[data-audio-voice-choice]")
        expect(chooser).to_contain_text("Voix de lecture")
        default_play = pin_dialog.get_by_role("button", name="Extrait : Voix de lecture")
        preview = self.play_voice_preview(pin_dialog, default_play, default_clip)
        self.assertTrue(main.locator("audio").evaluate("audio => audio.paused"))
        self.page.evaluate("""() => document.dispatchEvent(new CustomEvent(
            "heureux:speech-start", {detail: {source: "read-aloud"}}
        ))""")
        self.assertTrue(preview.evaluate("audio => audio.paused && !audio.hasAttribute('src')"))
        expect(default_play).to_have_attribute("aria-pressed", "false")
        self.play_voice_preview(pin_dialog, default_play, default_clip)
        self.page.set_viewport_size({"width": 320, "height": 640})
        shuffle = pin_dialog.get_by_role("button", name="Voix au hasard")
        expect(shuffle).to_have_text("")
        shuffle_box, chooser_box = shuffle.bounding_box(), chooser.bounding_box()
        self.assertAlmostEqual(shuffle_box["y"], chooser_box["y"], delta=1)
        self.assertGreaterEqual(shuffle_box["x"], chooser_box["x"] + chooser_box["width"])
        self.assertGreaterEqual(min(shuffle_box["width"], shuffle_box["height"]), 44)
        for control in (chooser, pin_dialog.locator("[data-audio-pin-input]")):
            self.assertTrue(control.evaluate("""element => {
                const radius = parseFloat(getComputedStyle(element).borderTopLeftRadius);
                return radius > 0 && radius < element.offsetHeight / 2;
            }"""))
        chooser.click()
        options = pin_dialog.get_by_role("group", name="Voix disponibles")
        camille = options.get_by_role("button", name="Camille", exact=True)
        camille_play = options.get_by_role("button", name="Extrait en français : Camille")
        expect(options.get_by_role("button", name="Sacha", exact=True)).to_be_visible()
        expect(options.get_by_role("button", name="Extrait : Sacha")).to_have_count(0)
        expect(camille).to_have_css("border-top-width", "0px")
        expect(camille_play).to_have_css("border-top-width", "0px")
        self.assertGreaterEqual(camille_play.bounding_box()["width"], 44)
        self.play_voice_preview(pin_dialog, camille_play, listed_clip)
        expect(chooser).to_contain_text("Voix de lecture")
        expect(camille).to_have_attribute("aria-pressed", "false")
        expect(options.get_by_role("button", name="Extrait : Voix de lecture")).to_have_attribute("aria-pressed", "false")
        camille.click()
        expect(chooser).to_have_text("Camille")
        expect(chooser).to_have_attribute("aria-expanded", "false")
        self.assertTrue(preview.evaluate("audio => audio.paused && !audio.hasAttribute('src')"))
        shuffle.click()
        expect(chooser).to_have_text("Sacha")
        expect(pin_dialog.locator("[data-audio-voice-status]")).to_have_text("Voix choisie : Sacha")
        shuffle.click()
        expect(chooser).to_have_text("Camille")
        self.assertTrue(preview.evaluate("audio => audio.paused && !audio.hasAttribute('src')"))
        self.assertTrue(pin_dialog.evaluate("dialog => dialog.scrollWidth <= dialog.clientWidth"))
        self.page.set_viewport_size({"width": 390, "height": 844})
        prepare_url = model.locator("[data-eo3-prepare]").get_attribute("data-eo3-prepare")
        self.assertNotIn(self.live_server_url + prepare_url, self.requests)
        provider.assert_not_called()
        with self.page.expect_request(self.live_server_url + prepare_url):
            self.enter_audio_pin()
        expect(model.locator("[data-timed-download]")).to_have_count(1)
        generated = provider.call_args.args[0]
        self.assertEqual(generated.voice_id, "WritingVoice")
        expect(model.locator("[data-timed-download]")).to_have_attribute("href", re.compile(generated.fingerprint))
        self.assertEqual(generated.text, f"{sujet.prompt}\n\nVoici le récit modèle.")
        provider.assert_called_once_with(generated, timing=True)
        expect(model.locator("[data-eo3-toggle]")).to_have_attribute("aria-pressed", "true")
        expect(main.locator("[data-timed-download]")).to_have_attribute("href", re.compile(private_take.fingerprint))
        expect(main.locator("[data-eo3-toggle]")).to_have_attribute("aria-pressed", "false")

    @patch("study.audio.french.synthesize")
    def test_ee2_saved_series_plays_the_next_recording_without_preparing_missing_audio(self, provider):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        first = factories.make_writing_sujet(task, order=1)
        factories.make_writing_sujet(task, order=2)
        last = factories.make_writing_sujet(task, order=3)
        self.cached_audio(saved_writing_take(first), 3)
        self.cached_audio(saved_writing_take(last), 2)
        path = reverse("study:writing_sujet_detail", args=["ee", task.slug, first.pk])
        self.page.goto(self.live_server_url + path)
        self.page.locator("[data-eo3-series-toggle]").click()
        audio = self.page.locator("[data-eo3-series-audio]")
        self.page.wait_for_function("() => document.querySelector('[data-eo3-series-audio]').currentTime > 0")
        title = self.page.locator("[data-eo3-series-title]")
        expect(title).to_have_text(f"Sujet 1 · {first.prompt}")
        self.page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', { value: true });
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        self.assertTrue(audio.evaluate("audio => audio.loop"))
        expect(title).to_have_text(f"Sujet 3 · {last.prompt}")
        expect(title).to_have_attribute("href", self.live_server_url + reverse(
            "study:writing_sujet_detail", args=["ee", task.slug, last.pk],
        ))
        expect(self.page.locator("[data-eo3-series-skips]")).to_contain_text("1 sujet sans audio ignoré")
        expect(self.page.locator("[data-eo3-series-status]")).to_contain_text("Fin des enregistrements")
        self.assertFalse(audio.evaluate("audio => audio.loop"))
        self.assertIsNone(audio.get_attribute("src"))
        self.assertEqual(self.page.url, self.live_server_url + path)
        self.assertFalse(any("/preparer/" in url or self.resolve_path in url for url in self.requests))
        provider.assert_not_called()

    @patch("study.audio.french.synthesize")
    def test_hidden_eo3_series_repeats_each_track_twice_and_skips_a_failed_recording(self, provider):
        prompts, specs = self.cached_theme(ready=(0, 1, 2))
        self.cached_audio(specs[0], 2)
        self.cached_audio(specs[2], 1)
        self.page.route(
            re.compile(r".*/" + specs[1].fingerprint + r"/$"),
            lambda route: route.fulfill(status=404, body="Unavailable"),
        )
        self.page.add_init_script("""
            Object.defineProperty(document, 'hidden', { value: true });
            // Model a locked browser that cannot reopen the session after a natural end.
            let sessionClosed = false;
            document.addEventListener('ended', ({target: audio}) => {
                if (audio.matches?.('[data-eo3-series-audio]') && audio.currentSrc.startsWith(location.origin)) {
                    sessionClosed = true;
                }
            }, true);
            const play = HTMLMediaElement.prototype.play;
            HTMLMediaElement.prototype.play = function () {
                if (sessionClosed && this.matches('[data-eo3-series-audio]')) {
                    return Promise.reject(new DOMException('Session closed', 'NotAllowedError'));
                }
                return play.call(this);
            };
        """)
        self.page.goto(self.live_server_url + prompt_detail_url(prompts[0]))
        toggle = self.page.locator("[data-eo3-series-toggle]")
        self.page.locator("[data-eo3-series-panel]").evaluate("""panel => {
            const state = panel.querySelector('[data-eo3-series-state]');
            const title = panel.querySelector('[data-eo3-series-title]');
            const skips = panel.querySelector('[data-eo3-series-skips]');
            window.seriesRepeats = new Map();
            new MutationObserver(() => {
                if (state.textContent === 'En lecture · écoute 2/2') {
                    window.seriesRepeats.set(title.title, skips.textContent);
                }
            }).observe(state, {childList: true, subtree: true, characterData: true});
        }""")
        toggle.click()
        self.page.locator("[data-eo3-series-repeat]").click()
        expect(toggle).to_have_attribute("aria-pressed", "false", timeout=15000)
        self.assertEqual(self.page.evaluate("Array.from(window.seriesRepeats)"), [
            [prompts[0].text, ""], [prompts[2].text, "1 sujet sans audio ignoré."],
        ])
        expect(self.page.locator("[data-eo3-series-status]")).to_contain_text("Fin des enregistrements")
        self.assertFalse(any("/preparer/" in url or self.resolve_path in url for url in self.requests))
        provider.assert_not_called()

    @override_settings(
        FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=1000000,
        ADMIN_PIN="",
    )
    @patch("study.audio.french.synthesize")
    def test_cached_series_advances_skips_and_finishes_without_generation(self, provider):
        prompts, specs = self.cached_theme(ready=(0, 2))
        for entry, seconds in ((0, 3), (2, 1)):
            self.cached_audio(specs[entry], seconds)
        start = self.live_server_url + prompt_detail_url(prompts[0])
        self.page.goto(start)
        self.page.wait_for_load_state("networkidle")
        requests = []
        self.page.on("request", lambda r: requests.append((r.method, r.url)))
        toggle = self.page.locator("[data-eo3-series-toggle]")
        toggle.click()
        audio = self.page.locator("[data-eo3-series-audio]")
        self.page.wait_for_function("() => document.querySelector('[data-eo3-series-audio]').currentTime > 0")
        expect(self.page.locator("[data-eo3-series-title]")).to_contain_text(prompts[0].text)
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 0.85)
        expect(self.page.locator("[data-eo3-series-repeat]")).to_have_attribute("aria-pressed", "false")
        self.assertTrue(audio.evaluate("a => a.preservesPitch"))
        audio.evaluate("a => a.dataset.samePlayer = 'yes'")
        pause = self.page.locator("[data-eo3-series-pause]")
        pause.click()
        self.assertTrue(audio.evaluate("a => a.paused"))
        pause.click()
        self.page.wait_for_function("() => !document.querySelector('[data-eo3-series-audio]').paused")
        expect(self.page.locator("[data-eo3-series-title]")).to_contain_text(prompts[2].text)
        expect(self.page.locator("[data-eo3-series-skips]")).to_contain_text("1 sujet sans audio ignoré")
        self.assertEqual(audio.get_attribute("data-same-player"), "yes")
        self.assertEqual(self.page.url, start)
        self.page.wait_for_function("() => document.querySelector('[data-eo3-series-audio]').currentTime > 0")
        expect(toggle).to_have_attribute("aria-pressed", "false")
        expect(self.page.locator("[data-eo3-series-status]")).to_contain_text("Fin des enregistrements")
        self.assertTrue(all(method == "GET" for method, _ in requests), requests)
        self.assertFalse(any("/preparer/" in url or self.resolve_path in url for _, url in requests))
        self.assertEqual(sum("/audios-enregistres/" in url for _, url in requests), 1)
        expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
        expect(self.page.locator("[data-confirm-dialog]")).to_be_hidden()
        self.assertFalse(FrenchNarration.objects.exists())
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    @override_settings(
        FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=1000000,
        ADMIN_PIN="",
    )
    @patch("study.audio.french.synthesize")
    def test_cached_series_speed_and_twice_mode_repeat_each_track_exactly_twice(self, provider):
        prompts, specs = self.cached_theme(ready=(0, 2))
        self.cached_audio(specs[0], 3)
        self.cached_audio(specs[2], 2)
        self.page.add_init_script("""
            window.__seriesEnded = [];
            document.addEventListener("ended", event => {
                const audio = event.target;
                if (audio.matches && audio.matches("[data-eo3-series-audio]") &&
                    audio.ended && audio.currentSrc.includes("/audio/")) {
                    window.__seriesEnded.push(audio.currentSrc);
                }
            }, true);
        """)
        start = self.live_server_url + prompt_detail_url(prompts[0])
        self.page.goto(start)
        requests = []
        self.page.on("request", lambda r: requests.append((r.method, r.url)))
        toggle = self.page.locator("[data-eo3-series-toggle]")
        toggle.click()
        series = self.page.locator("[data-eo3-series-panel]")
        series.locator("[data-eo3-speed-toggle]").click()
        series.locator('[data-eo3-speed="2"]').click()
        repeat = self.page.locator("[data-eo3-series-repeat]")
        repeat.click()
        expect(repeat).to_have_attribute("aria-pressed", "true")
        state = self.page.locator("[data-eo3-series-state]")
        expect(state).to_contain_text("écoute 2/2")
        expect(self.page.locator("[data-eo3-series-title]")).to_contain_text(prompts[0].text)
        expect(self.page.locator("[data-eo3-series-title]")).to_contain_text(prompts[2].text)
        expect(state).to_contain_text("écoute 1/2")
        expect(self.page.locator("[data-eo3-series-skips]")).to_contain_text("1 sujet sans audio ignoré")
        audio = self.page.locator("[data-eo3-series-audio]")
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 2)
        self.assertTrue(audio.evaluate("a => a.preservesPitch"))
        self.assertFalse(audio.evaluate("a => a.loop"))
        expect(toggle).to_have_attribute("aria-pressed", "false", timeout=10000)
        ended = self.page.evaluate("window.__seriesEnded")
        self.assertEqual(len(ended), 4, ended)
        self.assertEqual([
            next(index for index, spec in specs.items() if spec.fingerprint in url)
            for url in ended
        ], [0, 0, 2, 2])
        self.assertEqual(self.page.url, start)
        expect(self.page.locator("[data-eo3-series-status]")).to_contain_text("Fin des enregistrements")
        self.assertTrue(all(method == "GET" for method, _ in requests), requests)
        self.assertEqual(sum("/audios-enregistres/" in url for _, url in requests), 1)
        self.assertFalse(any("/preparer/" in url or self.resolve_path in url for _, url in requests))
        expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
        self.assertFalse(FrenchNarration.objects.exists())
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    def test_cached_series_speed_grid_fits_a_narrow_page_and_preserves_paused_audio(self):
        prompts, specs = self.cached_theme(ready=(0,))
        self.cached_audio(specs[0], 10)
        self.page.set_viewport_size({"width": 320, "height": 740})
        self.page.goto(self.live_server_url + prompt_detail_url(prompts[0]))
        self.page.locator("[data-eo3-series-toggle]").click()
        series = self.page.locator("[data-eo3-series-panel]")
        self.page.wait_for_function("""() => {
            const audio = document.querySelector('[data-eo3-series-audio]');
            return audio.currentSrc.includes('/audio/') && audio.currentTime > 0.2;
        }""")
        series.locator("[data-eo3-series-pause]").click()
        audio = series.locator("[data-eo3-series-audio]")
        position = audio.evaluate("a => a.currentTime")
        toggle = series.locator("[data-eo3-speed-toggle]")
        toggle.click()
        menu = series.get_by_role("menu")
        expect(menu).to_be_in_viewport(ratio=0.99)
        self.assertEqual(menu.evaluate(
            "m => getComputedStyle(m).gridTemplateColumns.split(' ').length"
        ), 3)
        expect(menu.get_by_role("menuitemradio")).to_have_count(9)
        self.assertTrue(menu.evaluate("""menu => {
            const bounds = menu.getBoundingClientRect();
            return [...menu.querySelectorAll("button")].every(button => {
                const box = button.getBoundingClientRect();
                return box.left >= bounds.left && box.right <= bounds.right &&
                    box.top >= bounds.top && box.bottom <= bounds.bottom;
            });
        }"""))
        menu.get_by_role("menuitemradio", name="1×", exact=True).click()
        expect(toggle).to_have_text("1×")
        toggle.click()
        expect(menu.get_by_role("menuitemradio", name="1×", exact=True)).to_have_attribute("aria-checked", "true")
        self.page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(toggle).to_be_focused()
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 1)
        self.assertTrue(audio.evaluate("a => a.paused"))
        self.assertAlmostEqual(audio.evaluate("a => a.currentTime"), position, delta=0.05)

    def test_cached_series_speed_while_paused_repeat_toggle_next_and_restart(self):
        prompts, specs = self.cached_theme(ready=(0, 1, 2))
        self.cached_audio(specs[0], 3)
        self.page.goto(self.live_server_url + prompt_detail_url(prompts[0]))
        toggle = self.page.locator("[data-eo3-series-toggle]")
        toggle.click()
        speed = self.page.locator("[data-eo3-series-speed]")
        series = self.page.locator("[data-eo3-series-panel]")
        rate_menu = series.locator("[role=menu]")
        rate_toggle = series.locator("[data-eo3-speed-toggle]")
        rate_toggle.click()
        expect(rate_menu.get_by_role("menuitemradio")).to_have_count(9)
        series.locator('[data-eo3-speed="2"]').click()
        expect(rate_toggle).to_have_text("2×")
        expect(rate_menu).to_be_hidden()
        repeat = self.page.locator("[data-eo3-series-repeat]")
        repeat.click()
        state = self.page.locator("[data-eo3-series-state]")
        expect(state).to_contain_text("écoute 2/2")
        pause = self.page.locator("[data-eo3-series-pause]")
        pause.click()
        audio = self.page.locator("[data-eo3-series-audio]")
        position = audio.evaluate("a => a.currentTime")
        rate_toggle.click()
        expect(series.locator('[data-eo3-speed="2"]')).to_have_attribute("aria-checked", "true")
        self.page.keyboard.press("Escape")
        expect(rate_toggle).to_be_focused()
        rate_toggle.click()
        series.locator('[data-eo3-speed="1.25"]').click()
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 1.25)
        self.assertTrue(audio.evaluate("a => a.paused"))
        self.assertAlmostEqual(audio.evaluate("a => a.currentTime"), position, delta=0.05)
        repeat.click()
        expect(repeat).to_have_attribute("aria-pressed", "false")
        expect(state).to_have_text("En pause")
        repeat.click()
        expect(state).to_contain_text("écoute 2/2")
        pause.click()
        expect(self.page.locator("[data-eo3-series-title]")).to_contain_text(prompts[1].text)
        expect(state).to_contain_text("écoute 1/2")
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 1.25)
        self.page.locator("[data-eo3-series-next]").click()
        expect(self.page.locator("[data-eo3-series-title]")).to_contain_text(prompts[2].text)
        expect(state).to_contain_text("écoute 1/2")
        toggle.click()
        expect(self.page.locator("[data-eo3-series-panel]")).to_be_hidden()
        self.assertIsNone(audio.get_attribute("src"))
        toggle.click()
        expect(self.page.locator("[data-eo3-series-title]")).to_contain_text(prompts[0].text)
        expect(state).to_contain_text("écoute 1/2")
        expect(speed).to_have_value("1.25")
        expect(repeat).to_have_attribute("aria-pressed", "true")
        self.assertEqual(audio.evaluate("a => a.playbackRate"), 1.25)
        toggle.click()

    @override_settings(
        FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=1000000,
    )
    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_saved_subject_plays_after_edit_and_voice_change_refresh_needs_explicit_pin(self, provider):
        prompts, specs = self.cached_theme(ready=(0,), journal=True)
        self.edit_cached_prompt(prompts[0])
        with self.settings(ELEVENLABS_VOICE_ID="NewVoice"):
            self.page.goto(self.live_server_url + prompt_detail_url(prompts[0]))
            player = self.page.locator("#eo3-response-player")
            audio = player.locator("[data-eo3-audio]")
            expect(audio).to_have_attribute("src", re.compile(specs[0].fingerprint))
            expect(player.locator("[data-eo3-saved-version]")).to_be_visible()
            self.assertIsNone(audio.get_attribute("data-eo3-timing"))
            nav = player.locator("[data-eo3-nav]").evaluate_all("links => links.map(a => a.href)")
            player.locator("[data-eo3-toggle]").click()
            self.page.wait_for_function("() => document.querySelector('[data-eo3-audio]').currentTime > 0")
            expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
            provider.assert_not_called()
            player.locator("[data-eo3-toggle]").click()
            player.locator("[data-eo3-speed-toggle]").click()
            player.locator('[data-eo3-speed="1.25"]').click()
            player.locator("[data-eo3-loop]").click()
            player.locator("[data-eo3-refresh]").click()
            confirm = self.page.locator("[data-confirm-dialog]")
            expect(confirm.locator("[data-confirm-icon='download']")).to_be_visible()
            confirm.get_by_role("button", name="Annuler", exact=True).click()
            provider.assert_not_called()
            player.locator("[data-eo3-refresh]").click()
            confirm.locator("[data-confirm-accept]").click()
            pin = self.page.locator("[data-audio-pin-dialog]")
            expect(pin).to_be_visible()
            pin.locator("[data-audio-pin-cancel]").first.click()
            expect(audio).to_have_attribute("src", re.compile(specs[0].fingerprint))
            provider.assert_not_called()
            player.locator("[data-eo3-refresh]").click()
            confirm.locator("[data-confirm-accept]").click()
            self.enter_audio_pin()
            expect(audio).not_to_have_attribute("src", re.compile(specs[0].fingerprint))
            expect(player.locator("[data-eo3-saved-version]")).to_have_count(0)
            self.assertEqual(audio.evaluate("a => a.playbackRate"), 1.25)
            self.assertTrue(audio.evaluate("a => a.paused"))
            self.assertTrue(audio.evaluate("a => a.loop"))
            self.assertEqual(
                player.locator("[data-eo3-nav]").evaluate_all("links => links.map(a => a.href)"), nav,
            )
            self.assertEqual(provider.call_args.args[0].voice_id, "NewVoice")
            provider.assert_called_once()
            self.assertTrue(EO3Narration.objects.filter(pk=specs[0].fingerprint).exists())
            player.locator("[data-eo3-refresh]").click()
            confirm.locator("[data-confirm-accept]").click()
            pin.locator("[data-audio-voice-choice]").click()
            pin.get_by_role("button", name="Autre voix (saisir un ID)", exact=True).click()
            expect(pin.get_by_label("ID de voix (facultatif)")).to_be_visible()
            pin.locator("[data-audio-pin-cancel]").first.click()
            provider.assert_called_once()

    @override_settings(
        FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=1000000,
        ADMIN_PIN="",
    )
    @patch("study.audio.french.synthesize")
    def test_cached_series_reuses_previous_text_and_voice_without_preparing(self, provider):
        prompts, specs = self.cached_theme(ready=(0,), journal=True)
        self.edit_cached_prompt(prompts[0])
        with self.settings(ELEVENLABS_VOICE_ID="NewVoice"):
            self.page.goto(self.live_server_url + prompt_detail_url(prompts[0]))
            requests = []
            self.page.on("request", lambda r: requests.append((r.method, r.url)))
            self.page.locator("[data-eo3-series-toggle]").click()
            audio = self.page.locator("[data-eo3-series-audio]")
            expect(audio).to_have_attribute("src", re.compile(specs[0].fingerprint))
            self.page.wait_for_function("() => document.querySelector('[data-eo3-series-audio]').currentTime > 0")
            expect(self.page.locator("[data-eo3-series-version]")).to_contain_text("Enregistrement précédent")
            expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
            self.assertTrue(all(method == "GET" for method, _ in requests), requests)
            self.assertFalse(any("/preparer/" in url or self.resolve_path in url for _, url in requests))
            self.page.locator("[data-eo3-series-toggle]").click()
        provider.assert_not_called()

    @override_settings(
        FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=1000000,
        ADMIN_PIN="",
    )
    @patch("study.audio.french.synthesize")
    def test_cached_series_with_no_audio_does_not_prepare_or_ask_for_pin(self, provider):
        prompts, _ = self.cached_theme()
        self.page.goto(self.live_server_url + prompt_detail_url(prompts[0]))
        before = len(self.requests)
        self.page.locator("[data-eo3-series-toggle]").click()
        expect(self.page.locator("[data-eo3-series-status]")).to_contain_text("Aucun audio enregistré")
        expect(self.page.locator("[data-eo3-series-toggle]")).to_have_attribute("aria-pressed", "false")
        expect(self.page.locator("[data-audio-pin-dialog]")).to_be_hidden()
        expect(self.page.locator("[data-confirm-dialog]")).to_be_hidden()
        self.assertFalse(any("/preparer/" in url for url in self.requests[before:]))
        self.assertFalse(FrenchNarration.objects.exists())
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    @patch("study.audio.french.synthesize")
    def test_cached_series_skips_a_recording_that_becomes_unavailable(self, provider):
        prompts, specs = self.cached_theme(ready=(0, 1))
        self.page.route(
            re.compile(r".*/" + specs[0].fingerprint + r"/$"),
            lambda route: route.fulfill(status=404, body="Unavailable"),
        )
        self.page.goto(self.live_server_url + prompt_detail_url(prompts[0]))
        self.page.locator("[data-eo3-series-toggle]").click()
        expect(self.page.locator("[data-eo3-series-title]")).to_contain_text(prompts[1].text)
        self.page.wait_for_function("() => document.querySelector('[data-eo3-series-audio]').currentTime > 0")
        expect(self.page.locator("[data-eo3-series-skips]")).to_contain_text("1 sujet sans audio ignoré")
        self.page.locator("[data-eo3-series-toggle]").click()
        expect(self.page.locator("[data-eo3-series-panel]")).to_be_hidden()
        self.assertIsNone(self.page.locator("[data-eo3-series-audio]").get_attribute("src"))
        provider.assert_not_called()

    def test_cached_series_rejects_external_and_preparation_urls(self):
        prompts, _ = self.cached_theme()
        self.page.goto(self.live_server_url + prompt_detail_url(prompts[0]))
        endpoint = self.page.locator("[data-eo3-series-toggle]").get_attribute("data-eo3-series-url")
        for media in (
            "https://api.elevenlabs.io/v1/text-to-speech/unwanted",
            reverse("study:eo3_audio_prepare", args=["culture-p1", "0" * 64]),
        ):
            with self.subTest(media=media):
                self.page.route("**" + endpoint, lambda route: route.fulfill(
                    content_type="application/json", body=json.dumps({
                        "theme": "Culture", "start_position": 1, "total_subjects": 1,
                        "tracks": [{
                            "position": 1, "title": "Invalid media",
                            "source_url": prompt_detail_url(prompts[0]), "audio_url": media,
                        }],
                    }),
                ))
                before = len(self.requests)
                self.page.locator("[data-eo3-series-toggle]").click()
                expect(self.page.locator("[data-eo3-series-status]")).to_contain_text("accepte uniquement")
                self.assertFalse(any("elevenlabs.io" in url or "/preparer/" in url for url in self.requests[before:]))
                self.page.unroute("**" + endpoint)
