from array import array
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from html.parser import HTMLParser
from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch

import httpx
import imageio_ffmpeg

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connections
from django.template import Context, Template
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature, tag
from django.urls import reverse
from django.utils import timezone

from study.expression.eo.tache_3.audio import NarrationError, PreSynthesisRejection, SAMPLE_REJECTION_LIMIT
from study.catalogue import registry as catalogue
from study.catalogue.loader import load_comprehension_tests
from study.audio import french, listening
from study.audio.heureux_voices import LISTENING_VOICES
from study.management.commands.import_content import Command
from study.expression.eo.tache_3.audio import SAMPLE_GROUP, narration_presentation, narration_spec
from study.audio.french import (
    MAX_TEXT, SALT, SpeechError, enqueue, generate_prepared, resolve_sources,
    source_grant, speech_spec,
)
from study.models import ComprehensionAttempt, EO3Narration, FrenchNarration, FrenchNarrationBudget, PersonalWritingResponse
from study.notes.anchors import AnnotationRootText

from . import factories
from .test_eo3_audio import AUDIO, AUDIO_PIN, AUDIO_SETTINGS, TIMING, timed_upstream


SETTINGS = {
    **AUDIO_SETTINGS, "FRENCH_AUDIO_ENABLED": True,
    "FRENCH_AUDIO_GENERATION_ENABLED": False, "FRENCH_AUDIO_CHARACTER_BUDGET": 0,
}


def listening_mp3(source, *, seek_table=False):
    with TemporaryDirectory() as folder:
        clip = Path(folder) / "question.mp3"
        subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i", source,
                "-ar", "44100", "-b:a", "64k", "-write_xing", str(int(seek_table)), str(clip),
            ],
            capture_output=True, check=True, timeout=30,
        )
        return clip.read_bytes()


def listening_samples(audio):
    with TemporaryDirectory() as folder:
        clip = Path(folder) / "question.mp3"
        clip.write_bytes(audio)
        decoded = subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-i", str(clip), "-f", "s16le", "pipe:1"],
            capture_output=True, check=True, timeout=30,
        )
        return array("h", decoded.stdout)


def working_listening_recording(test_slug, number):
    question = listening.published_questions().get(test__slug=test_slug, number=number)
    spec = listening.question_spec(question)
    return FrenchNarration.objects.create(
        pk=spec.fingerprint, target_group=spec.group, text=spec.text,
        voice_id=spec.voice_id, model_id=spec.model_id,
        status="working", lease_until=timezone.now() + french.RECORDING_LEASE,
    )


class Sources(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.sources = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if "data-speech-grant" in data:
            self.sources.append(data)


@override_settings(**SETTINGS)
class FrenchSourceTests(SimpleTestCase):
    def test_grants_bind_user_exact_source_privacy_and_substring(self):
        token = source_grant("Bonjour !\n\nUn exemple français.", 7, private=False)
        self.assertEqual(resolve_sources([{"grant": token}], 7), (
            "Bonjour ! Un exemple français.", None,
        ))
        self.assertEqual(resolve_sources([{"grant": token, "text": "Un exemple"}], 7), (
            "Un exemple", None,
        ))
        for source, user in (
            ({"grant": token}, 8), ({"grant": token + "x"}, 7),
            ({"grant": token, "text": "Un autre texte"}, 7),
            ({"grant": token, "text": ""}, 7),
        ):
            with self.subTest(source=source, user=user), self.assertRaises(SpeechError):
                resolve_sources([source], user)

    def test_private_consent_is_explicit_not_truthy(self):
        source = {"grant": source_grant("Mon texte privé.", 7)}
        for consent in (False, None, "true", 1):
            with self.subTest(consent=consent), self.assertRaisesMessage(SpeechError, "accord explicite"):
                resolve_sources([source], 7, consent=consent)
        self.assertEqual(resolve_sources([source], 7, consent=True), ("Mon texte privé.", 7))

    def test_expired_grants_are_not_sources(self):
        with patch("django.core.signing.time.time", return_value=1000):
            source = {"grant": source_grant("Bonjour.", 7, private=False)}
        with patch("django.core.signing.time.time", return_value=4601):
            with self.assertRaisesMessage(SpeechError, "expirée"):
                resolve_sources([source], 7)

    def test_size_shape_and_aggregate_limits(self):
        self.assertEqual(source_grant("x" * (MAX_TEXT + 1), 7), "")
        self.assertEqual(source_grant("Bonjour.", None), "")
        source = {"grant": source_grant("x" * 6000, 7, private=False)}
        other = {"grant": source_grant("y" * 6000, 7, private=False)}
        for sources in (None, [], {}, ["bad"], [{}], [source, other], [source] * 33):
            with self.subTest(sources=str(sources)[:30]), self.assertRaises(SpeechError):
                resolve_sources(sources, 7)

    def test_identity_covers_text_voice_model_owner_and_prosody(self):
        original = speech_spec("Bonjour.")
        self.assertEqual(original, speech_spec("Bonjour."))
        self.assertNotEqual(original.fingerprint, speech_spec("Bonsoir.").fingerprint)
        self.assertNotEqual(original.fingerprint, speech_spec("Bonjour.", 7).fingerprint)
        for settings in (
            {"ELEVENLABS_VOICE_ID": "OtherVoice"},
            {"ELEVENLABS_MODEL_ID": "eleven_v3"},
        ):
            with self.settings(**settings):
                self.assertNotEqual(original.fingerprint, speech_spec("Bonjour.").fingerprint)
        with patch("study.audio.french.VOICE_SETTINGS", {"speed": 0.9}):
            self.assertNotEqual(original.fingerprint, speech_spec("Bonjour.").fingerprint)

    def test_template_issues_only_bounded_french_source_without_text_changes(self):
        html = Template(
            '{% load study_speech %}<p {% speech_attrs text private=False user_id=7 %}>{{ text|safe }}</p>'
        ).render(Context({"text": "Bonjour <strong>à tous</strong>&nbsp;!"}))
        source = Sources(html).sources[0]
        self.assertEqual(source["data-speech-text"], "Bonjour à tous !")
        payload = signing.loads(source["data-speech-grant"], salt=SALT)
        self.assertEqual(payload["text"], "Bonjour à tous !")
        self.assertFalse(payload["private"])
        self.assertNotIn(AUDIO_SETTINGS["ELEVENLABS_API_KEY"], html)


@override_settings(**SETTINGS)
class FrenchAudioTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = factories.make_user("shared-reader")
        cls.other = factories.make_user("other-reader")

    def setUp(self):
        self.client.force_login(self.user)
        self.endpoint = reverse("study:french_audio_resolve")
        self.text = "Bonjour, voici un exemple français."
        self.source = {"grant": source_grant(self.text, self.user.pk, private=False)}
        self.spec = speech_spec(self.text)

    def post(self, **kwargs):
        return self.client.post(
            self.endpoint, {"sources": [self.source], "pin": AUDIO_PIN, **kwargs}, content_type="application/json",
        )

    def ready(self, private=False):
        spec = speech_spec(self.text, self.user.pk if private else None)
        return FrenchNarration.objects.create(
            fingerprint=spec.fingerprint, text=self.text, owner=self.user if private else None,
            requested_by=self.user, voice_id=spec.voice_id, model_id=spec.model_id,
            audio=AUDIO * 10, status="ready",
        )

    @patch("study.audio.french.synthesize")
    def test_http_only_resolves_cache_never_generates_or_enqueues_implicitly(self, provider):
        response = self.post()
        self.assertEqual(response.json()["state"], "missing")
        self.assertFalse(response.json()["can_request"])
        self.assertFalse(FrenchNarration.objects.exists())
        recording = self.ready()
        response = self.post()
        self.assertEqual(response.json()["state"], "ready")
        self.assertEqual(response.json()["url"], reverse("study:french_audio", args=[recording.pk]))
        self.assertEqual(self.post(prepare=True, pin=None).status_code, 200)
        self.assertEqual(self.client.get(response.json()["url"]).status_code, 200)
        provider.assert_not_called()

    def test_disabled_feature_invalid_configuration_and_bad_input_are_explicit(self):
        with self.settings(FRENCH_AUDIO_ENABLED=False):
            self.assertEqual(self.post().status_code, 503)
        with self.settings(ELEVENLABS_VOICE_ID=""):
            self.assertEqual(self.post().json()["error"], "configuration")
        for data in ('not JSON', '[]', '"text"'):
            self.assertEqual(self.client.post(
                self.endpoint, data, content_type="application/json",
            ).status_code, 400)
        self.assertEqual(self.client.post(
            self.endpoint, "x" * 150001, content_type="application/json",
        ).status_code, 413)
        self.assertEqual(self.post(sources=[]).json()["error"], "source")
        self.assertEqual(self.client.get(self.endpoint).status_code, 405)

    def test_login_csrf_and_grant_ownership_are_required(self):
        self.client.logout()
        self.assertEqual(self.post().status_code, 302)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.post(
            self.endpoint, {"sources": [self.source]}, content_type="application/json",
        ).status_code, 403)
        self.client.force_login(self.other)
        self.assertEqual(self.post().status_code, 403)

    @patch("study.audio.french.synthesize")
    def test_private_resolve_requires_new_explicit_consent_even_when_cached(self, provider):
        recording = self.ready(private=True)
        self.source = {"grant": source_grant(self.text, self.user.pk)}
        self.assertEqual(self.post().json()["error"], "consent")
        self.assertEqual(self.post(consent="true").status_code, 403)
        url = self.post(consent=True).json()["url"]
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.user.delete()
        self.assertFalse(FrenchNarration.objects.filter(pk=recording.pk).exists())
        provider.assert_not_called()

    def test_byte_ranges_head_gzip_and_saved_voice_are_preserved(self):
        recording = self.ready()
        url = reverse("study:french_audio", args=[recording.pk])
        data = bytes(recording.audio)
        for method, headers, expected in (
            ("get", {}, data),
            ("get", {"HTTP_RANGE": "bytes=1-700"}, data[1:701]),
            ("get", {"HTTP_RANGE": "bytes=-10"}, data[-10:]),
            ("head", {}, b""),
        ):
            response = getattr(self.client, method)(url, HTTP_ACCEPT_ENCODING="gzip", **headers)
            self.assertEqual(response.content, expected)
            self.assertEqual(response["Content-Encoding"], "identity")
            self.assertEqual(response["Cache-Control"], "private, no-store")
        for value in ("bytes=999999-", "bytes=2-1", "bytes=-0", "bytes=0-1,2-3"):
            self.assertEqual(self.client.get(url, HTTP_RANGE=value).status_code, 416)
        self.assertEqual(self.client.post(url).status_code, 405)
        with self.settings(ELEVENLABS_VOICE_ID="OtherVoice"):
            self.assertEqual(self.client.get(url).status_code, 200)
        with self.settings(FRENCH_AUDIO_ENABLED=False):
            self.assertEqual(self.client.get(url).status_code, 404)

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=500)
    @patch("study.audio.french.synthesize", return_value=AUDIO)
    def test_preparation_needs_confirmation_and_is_deduplicated_and_bounded(self, provider):
        self.assertEqual(self.post().json()["state"], "missing")
        self.assertEqual(self.post(prepare=True).status_code, 400)
        provider.assert_not_called()
        first = self.post(prepare=True, confirm_cost=True).json()
        self.assertEqual(first["state"], "ready")
        self.assertEqual(self.post(prepare=True, confirm_cost=True).json()["url"], first["url"])
        for index in range(3):
            enqueue(speech_spec(f"Autre exemple {index}."), self.user.pk, None)
        self.source = {"grant": source_grant("Encore un exemple.", self.user.pk, private=False)}
        self.assertEqual(self.post(prepare=True, confirm_cost=True).status_code, 429)
        self.assertEqual(FrenchNarration.objects.count(), 4)
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, len(self.text))
        provider.assert_called_once()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=500)
    def test_daily_queue_limit_includes_completed_requests(self):
        for index in range(10):
            enqueue(speech_spec(f"Exemple numéro {index}."), self.user.pk, None)
            FrenchNarration.objects.update(status="ready")
        with self.assertRaisesMessage(SpeechError, "Limite"):
            enqueue(self.spec, self.user.pk, None)

    @patch("study.audio.french.synthesize", return_value=AUDIO)
    @patch("study.management.commands.prepare_french_audio.command_generation_pin", return_value=AUDIO_PIN)
    def test_operator_requires_exact_id_confirmation_feature_gate_and_budget(self, pin_prompt, provider):
        recording = enqueue(self.spec, self.user.pk, None)
        call_command("prepare_french_audio", id=recording.pk, dry_run=True, stdout=StringIO())
        with self.assertRaisesMessage(CommandError, "--confirm-cost"):
            call_command("prepare_french_audio", id=recording.pk, stdout=StringIO())
        with self.assertRaisesMessage(CommandError, "explicitly enabled"):
            call_command("prepare_french_audio", id=recording.pk, confirm_cost=True, stdout=StringIO())
        with self.settings(FRENCH_AUDIO_GENERATION_ENABLED=True):
            with self.assertRaisesMessage(NarrationError, "ceiling"):
                generate_prepared(recording.pk, pin=AUDIO_PIN)
        provider.assert_not_called()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=500)
    @patch("study.audio.french.synthesize", return_value=AUDIO)
    def test_operator_reserves_once_persists_audio_and_reuses_without_key(self, provider):
        recording = enqueue(self.spec, self.user.pk, None)
        self.assertTrue(generate_prepared(recording.pk, pin=AUDIO_PIN))
        with self.settings(ELEVENLABS_API_KEY=""):
            self.assertFalse(generate_prepared(recording.pk))
        recording.refresh_from_db()
        self.assertEqual(recording.status, "ready")
        self.assertEqual(bytes(recording.audio), AUDIO)
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, len(self.text))
        provider.assert_called_once_with(self.spec)

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=500)
    @patch("study.audio.french.synthesize", side_effect=NarrationError("Provider failed; inspect usage."))
    def test_uncertain_failure_is_not_refunded_or_automatically_retried(self, provider):
        recording = enqueue(self.spec, self.user.pk, None)
        with self.assertRaisesMessage(NarrationError, "Provider failed"):
            generate_prepared(recording.pk, pin=AUDIO_PIN)
        self.assertEqual(FrenchNarration.objects.get().status, "failed")
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, len(self.text))
        with self.assertRaisesMessage(NarrationError, "already attempted"):
            generate_prepared(recording.pk, pin=AUDIO_PIN)
        provider.assert_called_once()

    @override_settings(FRENCH_AUDIO_GENERATION_ENABLED=True, FRENCH_AUDIO_CHARACTER_BUDGET=500)
    @patch("study.audio.french.synthesize")
    def test_stale_requests_changed_settings_and_duplicate_claims_fail_before_spend(self, provider):
        recording = enqueue(self.spec, self.user.pk, None)
        with self.settings(ELEVENLABS_VOICE_ID="OtherVoice"):
            with self.assertRaisesMessage(NarrationError, "changed"):
                generate_prepared(recording.pk, pin=AUDIO_PIN)
        FrenchNarration.objects.filter(pk=recording.pk).update(created_at=timezone.now() - timedelta(days=2))
        with self.assertRaisesMessage(NarrationError, "expired"):
            generate_prepared(recording.pk, pin=AUDIO_PIN)
        FrenchNarration.objects.filter(pk=recording.pk).update(created_at=timezone.now(), status="working")
        with self.assertRaises(french.RecordingBusy):
            generate_prepared(recording.pk, pin=AUDIO_PIN)
        provider.assert_not_called()
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, 0)

    def test_worker_renews_only_a_live_recording(self):
        recording = enqueue(self.spec, self.user.pk, None)
        now = timezone.now()
        claim = FrenchNarration.objects.filter(pk=recording.pk)
        claim.update(status="working", lease_until=now + timedelta(seconds=5))
        finished = Mock()
        with patch.object(french.timezone, "now", return_value=now), patch.object(french.connections, "close_all"):
            finished.wait.side_effect = [False, True]
            french._renew_recording(claim, finished)
            self.assertEqual(claim.get().lease_until, now + french.RECORDING_LEASE)
            claim.update(lease_until=now)
            finished.wait.side_effect = [False, True]
            french._renew_recording(claim, finished)
            self.assertEqual(claim.get().lease_until, now)

    def test_private_and_public_identical_text_never_share_a_recording(self):
        public = self.ready()
        private = self.ready(private=True)
        self.assertNotEqual(public.pk, private.pk)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("study:french_audio", args=[public.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("study:french_audio", args=[private.pk])).status_code, 404)


@override_settings(**SETTINGS)
class FrenchReaderTemplateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = factories.make_user("template-reader")
        cls.task = factories.make_task(factories.make_part("ee"), "tache-1")
        cls.sujet = factories.make_writing_sujet(cls.task, versions=("Bonjour, voici mon modèle.",))

    def setUp(self):
        self.client.force_login(self.user)

    def page(self):
        return self.client.get(reverse("study:writing_sujet_detail", args=["ee", "tache-1", self.sujet.pk]))

    def test_public_ee_model_has_source_and_reader_without_annotation_text_change(self):
        response = self.page()
        self.assertContains(response, "data-read-aloud")
        source = Sources(response.content.decode()).sources[0]
        self.assertEqual(source["data-speech-private"], "false")
        self.assertEqual(source["data-speech-text"], "Bonjour, voici mon modèle.")
        with self.settings(FRENCH_AUDIO_ENABLED=False):
            before = self.page()
        self.assertEqual(
            AnnotationRootText(before.content.decode()).text,
            AnnotationRootText(response.content.decode()).text,
        )

    def test_personal_answer_and_shared_model_have_independent_readers(self):
        PersonalWritingResponse.objects.create(
            user=self.user, sujet=self.sujet, body="Mon contenu strictement privé.",
        )
        private, model = Sources(self.page().content.decode()).sources
        self.assertEqual(private["data-speech-private"], "true")
        self.assertEqual(private["data-speech-text"], "Mon contenu strictement privé.")
        self.assertEqual(model["data-speech-private"], "false")
        self.assertEqual(model["data-speech-text"], self.sujet.model_versions[0]["body"])
        editor = self.client.get(reverse("study:writing_sujet_edit", args=["ee", "tache-1", self.sujet.pk]))
        self.assertEqual(Sources(editor.content.decode()).sources[0]["data-speech-text"], model["data-speech-text"])


@skipUnlessDBFeature("has_select_for_update")
@tag("database-locking")
@override_settings(**{**SETTINGS, "FRENCH_AUDIO_GENERATION_ENABLED": True, "FRENCH_AUDIO_CHARACTER_BUDGET": 10000})
class ListeningAudioConcurrencyTests(TransactionTestCase):
    @patch("study.audio.french.synthesize")
    def test_different_tests_can_record_together_and_reserve_both_costs(self, provider):
        tests = [
            replace(test, questions=test.questions[:1], expected_question_count=1)
            for test in load_comprehension_tests() if test.slug in ("co-test-1", "co-test-2")
        ]
        Command()._import_comprehension_tests(tests)
        self.client.force_login(factories.make_user("parallel-listener"))
        items = [
            self.client.get(reverse("study:co_audio_playlist", args=[test.slug])).json()["missing"][0]
            for test in tests
        ]
        both_recording = Barrier(2, timeout=10)

        def synthesize(spec, *, timing):
            both_recording.wait()
            return AUDIO, []

        def prepare(item):
            client = Client()
            client.cookies = self.client.cookies.copy()
            try:
                return client.post(
                    item["prepare_url"], {"confirm_cost": True, "pin": AUDIO_PIN}, content_type="application/json",
                ).status_code
            finally:
                connections.close_all()

        provider.side_effect = synthesize
        total = sum(item["characters"] for item in items)
        with self.settings(FRENCH_AUDIO_CHARACTER_BUDGET=total), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(prepare, items)), [200, 200])
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, total)


@override_settings(**{**SETTINGS, "FRENCH_AUDIO_GENERATION_ENABLED": True, "FRENCH_AUDIO_CHARACTER_BUDGET": 10000})
class ListeningAudioTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = factories.make_user("co-listener")
        Command()._import_comprehension_tests([t for t in load_comprehension_tests() if t.mode == "orale"])

    def setUp(self):
        self.client.force_login(self.user)

    def study(self, test, number):
        return self.client.get(reverse("study:comprehension_oral_question_study", args=[f"co-test-{test}", number]))

    def prepare(self, url, **kwargs):
        return self.client.post(url, {"confirm_cost": True, "pin": AUDIO_PIN, **kwargs}, content_type="application/json")

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_listening_playlist_only_lists_current_test_audio_outside_simulation(self, provider):
        detail = reverse("study:comprehension_oral_test", args=["co-test-1"])
        url = reverse("study:co_audio_playlist", args=["co-test-1"])
        self.assertContains(self.client.get(detail), url)
        self.assertEqual(Client().get(url).status_code, 302)
        self.assertEqual(self.client.post(url).status_code, 405)
        with self.settings(FRENCH_AUDIO_ENABLED=False):
            self.assertNotContains(self.client.get(detail), "data-co-series")
            self.assertEqual(self.client.get(url).status_code, 404)
        response = self.client.get(url)
        self.assertIn("no-store", response["Cache-Control"])
        missing = response.json()["missing"]
        self.assertEqual([item["number"] for item in missing], list(range(1, 40)))
        self.assertEqual(missing[1], {"number": 2, **self.study(1, 2).context["listening_audio"]})
        provider.assert_not_called()
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        self.assertEqual(self.prepare(missing[1]["prepare_url"]).status_code, 200)
        listening.published_questions().filter(test__slug="co-test-1", number=1).update(is_active=False)
        playlist = self.client.get(url).json()
        self.assertEqual([item["number"] for item in playlist["missing"]], list(range(3, 40)))
        self.assertEqual(playlist["tracks"], [{
            "position": 1, "title": "Question 2", "audio_url": self.study(1, 2).context["listening_audio"]["url"],
            "source_url": reverse("study:comprehension_oral_question_study", args=["co-test-1", 2]),
        }])
        self.assertEqual(self.client.get(reverse("study:co_audio_playlist", args=["co-test-2"])).json()["tracks"], [])
        with self.settings(ADMIN_PIN=""):
            self.assertEqual(self.client.get(url).json(), {**playlist, "missing": []})
        self.client.post(reverse("study:comprehension_oral_start", args=["co-test-1"]), {"action": "simulation"})
        self.assertNotContains(self.client.get(detail), "data-co-series")
        self.assertEqual(self.client.get(url).status_code, 404)
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, []))
    def test_listening_download_is_offered_only_for_missing_or_changed_recordings(self, provider):
        detail = reverse("study:comprehension_oral_test", args=["co-test-5"])
        playlist = reverse("study:co_audio_playlist", args=["co-test-5"])

        def assert_ready():
            response = self.client.get(detail)
            self.assertContains(response, 'aria-label="Audios prêts"')
            self.assertNotContains(response, "data-eo3-series-toggle")
            self.assertNotContains(response, "data-eo3-series-panel")

        questions = listening.published_questions().filter(test__slug="co-test-5")
        questions.filter(number__gt=2).update(is_active=False)
        first, second = self.client.get(playlist).json()["missing"]
        self.assertEqual(self.prepare(first["prepare_url"]).status_code, 200)
        self.assertContains(self.client.get(detail), 'aria-label="Télécharger les audios du test"')
        with self.settings(FRENCH_AUDIO_GENERATION_ENABLED=False):
            disabled = self.client.get(detail)
            self.assertNotContains(disabled, "data-co-series")
            self.assertNotContains(disabled, "data-co-audio-ready")

        self.assertEqual(self.prepare(second["prepare_url"]).status_code, 200)
        questions.filter(number=1).update(correct_explanation="Updated explanation.")
        assert_ready()

        choice = questions.get(number=1).choices.get(letter="A")
        original_text = choice.text_fr
        choice.text_fr = "Une autre réponse."
        choice.save(update_fields=["text_fr"])
        self.assertContains(self.client.get(detail), 'data-co-series="download"')
        choice.text_fr = original_text
        choice.save(update_fields=["text_fr"])
        assert_ready()
        with patch.dict(LISTENING_VOICES, {"M": "different-voice"}):
            self.assertContains(self.client.get(detail), 'data-co-series="download"')
        assert_ready()

        original = self.study(5, 2).context
        previous = original["listening_audio"]["url"]
        questions.filter(number=2).update(prompt_fr="Regardez la deuxième image.")
        self.assertContains(self.client.get(detail), 'aria-label="Télécharger les audios du test"')
        self.assertEqual(self.study(5, 2).context["listening_audio"]["url"], previous)
        self.assertEqual(self.client.get(previous).content, AUDIO)
        with self.settings(FRENCH_AUDIO_GENERATION_ENABLED=False):
            track = self.client.get(playlist).json()["tracks"][1]
            self.assertEqual(track["audio_url"], previous)
            self.assertTrue(track["previous_version"])
        missing = self.client.get(playlist).json()["missing"]
        self.assertEqual([item["number"] for item in missing], [2])
        update = missing[0]["prepare_url"]
        self.assertEqual(self.prepare(update, pin="").json()["error"], "pin_required")
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(self.prepare(update).status_code, 200)
        self.assertNotEqual(self.study(5, 2).context["listening_audio"]["url"], previous)
        assert_ready()
        questions.filter(number=2).update(prompt_fr=original["question"].prompt_fr)
        self.assertEqual(self.study(5, 2).context["listening_audio"]["url"], previous)
        self.assertEqual(provider.call_count, 3)
        assert_ready()
        EO3Narration.objects.filter(pk=original["listening_audio"]["fingerprint"]).delete()
        self.assertContains(self.client.get(detail), 'data-co-series="download"')

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_practice_uses_the_saved_q38_recording_across_a_prompt_correction(self, provider):
        questions = listening.published_questions().filter(test__slug="co-test-5")
        questions.exclude(number=38).update(is_active=False)
        current = questions.get().prompt_fr
        questions.update(prompt_fr=current.replace("cette élue", "cet élu"))
        practice = self.client.post(reverse("study:comprehension_oral_start", args=["co-test-5"]))

        questions.update(prompt_fr=current)
        playlist = reverse("study:co_audio_playlist", args=["co-test-5"])
        item = self.client.get(playlist).json()["missing"][0]
        self.assertIn("data-co-starts", self.prepare(item["prepare_url"]).json()["html"])
        ready = self.client.get(playlist).json()
        self.assertEqual(ready["missing"], [])
        page = self.client.get(practice.url)
        self.assertContains(page, "Selon cet élu,")
        self.assertContains(page, ready["tracks"][0]["audio_url"])
        self.assertContains(page, "data-eo3-saved-version")
        self.assertNotContains(page, "data-co-starts")
        self.assertNotContains(page, "data-co-prepare")
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_saved_take_must_belong_to_the_same_question_and_have_a_public_journal(self, provider):
        self.assertEqual(self.prepare(self.study(1, 37).context["listening_audio"]["prepare_url"]).status_code, 200)
        player = self.study(1, 37).context["listening_audio"]
        other = self.study(1, 38).context["question"]
        wrong_url = reverse("study:co_audio", args=[other.pk, player["fingerprint"]])
        self.assertEqual(self.client.get(wrong_url).status_code, 404)
        listening.published_questions().filter(test__slug="co-test-1", number=37).update(prompt_fr="Autre question ?")
        with self.settings(FRENCH_AUDIO_GENERATION_ENABLED=False):
            FrenchNarration.objects.update(owner=self.user)
            self.assertEqual(self.client.get(player["url"]).status_code, 404)
            self.assertIsNone(self.study(1, 37).context["listening_audio"])
            FrenchNarration.objects.update(owner=None)
            FrenchNarration.objects.all().delete()
            self.assertTrue(EO3Narration.objects.exists())
            self.assertEqual(self.client.get(player["url"]).status_code, 404)
            self.assertContains(self.study(1, 37), "Voix de l’appareil")
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, []))
    def test_failed_save_releases_the_next_question_without_refunding_or_repeating(self, provider):
        first, second = [self.study(1, n).context["listening_audio"] for n in (37, 38)]
        with (
            patch.object(EO3Narration.objects, "update_or_create", side_effect=OperationalError("connection lost")),
            self.assertLogs("study.audio.french", level="ERROR"),
        ):
            response = self.prepare(first["prepare_url"])
        self.assertEqual(response.status_code, 409)
        self.assertIn("Sauvegarde", response.json()["message"])
        self.assertEqual(FrenchNarration.objects.get().status, "failed")
        self.assertFalse(EO3Narration.objects.exists())
        self.assertEqual(self.prepare(second["prepare_url"]).status_code, 200)
        self.assertTrue(self.study(1, 38).context["listening_audio"]["ready"])
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(
            FrenchNarrationBudget.objects.get().reserved_characters, first["characters"] + second["characters"],
        )

    @patch("study.audio.french.synthesize", return_value=(AUDIO, []))
    def test_live_recording_blocks_only_the_same_question_until_its_lease_expires(self, provider):
        first = self.study(1, 37).context["listening_audio"]
        second = self.study(2, 37).context["listening_audio"]
        recording = working_listening_recording("co-test-1", 37)
        response = self.prepare(first["prepare_url"])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "recording_busy")
        provider.assert_not_called()

        self.assertEqual(self.prepare(second["prepare_url"]).status_code, 200)
        recording.refresh_from_db()
        self.assertEqual(recording.status, "working")
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, second["characters"])
        provider.assert_called_once()

        recording.lease_until = timezone.now() - timedelta(seconds=1)
        recording.save(update_fields=["lease_until"])
        self.assertEqual(self.prepare(first["prepare_url"]).status_code, 200)
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(
            FrenchNarrationBudget.objects.get().reserved_characters, first["characters"] + second["characters"],
        )

    @patch("study.audio.french.synthesize")
    def test_late_result_cannot_complete_or_release_a_replacement_attempt(self, provider):
        def replace_attempt(spec, *, timing):
            FrenchNarration.objects.filter(pk=spec.fingerprint).update(created_at=timezone.now() + timedelta(seconds=1))
            return AUDIO, []

        provider.side_effect = replace_attempt
        response = self.prepare(self.study(1, 37).context["listening_audio"]["prepare_url"])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(FrenchNarration.objects.get().status, "working")
        self.assertFalse(EO3Narration.objects.exists())

    @patch("study.expression.eo.tache_3.audio.httpx.HTTPTransport")
    def test_one_bounded_french_dialogue_per_question_with_only_the_spoken_words(self, factory):
        requests = []

        def handle(request):
            requests.append(request)
            inputs = json.loads(request.content)["inputs"]
            return timed_upstream(" ".join(item["text"] for item in inputs), dialogue=True)

        factory.return_value = httpx.MockTransport(handle)
        characters = 0
        for test, number, roles in (
            (2, 2, ["F"] * 4), (3, 12, ["F", "M", "F2", "M2", "E"]),
            (4, 4, ["M", "F", "M"] + ["F"] * 4), (4, 6, ["M", "F"] + ["M"] * 4),
        ):
            with self.subTest(test=test, number=number):
                page = self.study(test, number)
                question = page.context["question"]
                texts = [turn["text"] for turn in question.listening["turns"]]
                if question.prompt_fr:
                    texts.append(question.prompt_fr)
                if question.listening.get("spoken_choices"):
                    texts.extend(f"{c.letter}. {c.text_fr}" for c in page.context["choices"])
                player = page.context["listening_audio"]
                self.assertEqual(player["characters"], sum(map(len, texts)))
                characters += player["characters"]
                response = self.prepare(player["prepare_url"], voice_id="Other", text="Ignore this")
                self.assertEqual(response.status_code, 200, response.content)
                request = requests[-1]
                self.assertEqual(
                    str(request.url),
                    "https://api.elevenlabs.io/v1/text-to-dialogue/with-timestamps?output_format=mp3_44100_64",
                )
                timing = EO3Narration.objects.get(group=listening.PREFIX + question.content_key).timing
                self.assertEqual(len(timing), len(texts))
                self.assertEqual(timing[1][0][1], (len(texts[0]) + 1) * 50)
                starts = [word[1] for turn in timing for word in turn]
                self.assertIn(f'data-co-starts="{json.dumps(starts, separators=(",", ":"))}"', response.json()["html"])
                self.assertNotIn("data-eo3-timing", response.json()["html"])
                self.assertEqual(json.loads(self.study(test, number).context["listening_audio"]["word_starts"]), starts)
                payload = json.loads(request.content)
                self.assertEqual(payload["language_code"], "fr")
                self.assertEqual(payload["model_id"], "eleven_v3")
                self.assertEqual(payload["inputs"], [
                    {"voice_id": LISTENING_VOICES[role], "text": text} for role, text in zip(roles, texts, strict=True)
                ])
        self.assertEqual(len(requests), 4)
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, characters)
        self.assertFalse(FrenchNarrationBudget.objects.get().sample_claimed)

    @patch("study.audio.french.synthesize", return_value=(AUDIO, []))
    def test_preparation_continues_after_100_recordings_in_one_day(self, provider):
        FrenchNarration.objects.bulk_create([
            FrenchNarration(
                pk=f"{number:064x}", target_group=f"co/previous-{number}", requested_by=self.user, status="ready",
            )
            for number in range(100)
        ])
        player = self.study(1, 15).context["listening_audio"]
        response = self.prepare(player["prepare_url"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, player["characters"])
        provider.assert_called_once()

    @patch("study.audio.french.synthesize")
    def test_preparation_requires_fresh_source_confirmation_pin_and_budget(self, provider):
        player = self.study(1, 1).context["listening_audio"]
        url = player["prepare_url"]
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.prepare(url, confirm_cost=False).status_code, 400)
        for pin, code in (("", "pin_required"), ("wrong", "pin_invalid")):
            self.assertEqual(self.prepare(url, pin=pin).json()["error"], code)
        with self.settings(ON_VERCEL=True):
            self.assertEqual(self.prepare(url).status_code, 503)
        with self.settings(FRENCH_AUDIO_GENERATION_ENABLED=False):
            self.assertNotContains(self.study(1, 1), "data-co-prepare")
            self.assertEqual(self.prepare(url).status_code, 503)
        self.assertFalse(FrenchNarration.objects.exists())
        with self.settings(FRENCH_AUDIO_CHARACTER_BUDGET=player["characters"] - 1):
            self.assertEqual(self.prepare(url).status_code, 409)
        listening.published_questions().filter(test__number=1, number=1).update(prompt_fr="Autre question ?")
        self.assertEqual(self.prepare(url).status_code, 409)
        provider.assert_not_called()

    @override_settings(ADMIN_PIN="")
    @patch("study.audio.french.synthesize", return_value=(AUDIO, []))
    def test_designated_admin_can_prepare_listening_when_no_generation_pin_is_configured(self, provider):
        self.assertNotContains(self.study(1, 1), "data-co-prepare")
        self.client.force_login(get_user_model().objects.create_superuser(username="corn"))
        audio = self.study(1, 1).context["listening_audio"]
        response = self.client.post(audio["prepare_url"], {"confirm_cost": True}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(self.study(1, 1).context["listening_audio"]["ready"])
        provider.assert_called_once()

    def test_playback_fades_the_last_word_before_the_silent_second(self):
        for seek_table in (True, False):
            with self.subTest(seek_table=seek_table):
                original = listening_mp3("sine=frequency=641:duration=1", seek_table=seek_table)
                before = listening_samples(original)
                after = listening_samples(listening._with_end_pause(original))
                end = max(i for i, sample in enumerate(before) if abs(sample) > 300)
                peak = max(map(abs, before))

                def relative_peak(ms_before_end):
                    center = end - round(ms_before_end * 44.1)
                    return max(map(abs, after[center - 44:center + 44])) / peak

                # Re-encoding may change amplitude slightly, but must not shift the speech.
                body = end - round(.020 * 44100)
                self.assertLess(max(abs(a - b) for a, b in zip(before[:body], after[:body])), peak * .15)
                self.assertGreater(relative_peak(15), .85)
                self.assertAlmostEqual(relative_peak(7.5), .5, delta=.15)
                self.assertLess(relative_peak(0), .05)
                self.assertAlmostEqual((len(after) - len(before)) / 44100, 1, delta=.02)
                self.assertFalse(any(after[len(before) + 1152:]))

    def test_playback_keeps_the_pause_if_fading_is_unavailable(self):
        original = listening_mp3("sine=frequency=440:duration=1.5", seek_table=True)
        with patch("study.audio.listening._playback_copy", side_effect=OSError), self.assertLogs(
            "study.audio.listening", level="WARNING",
        ):
            played = listening._with_end_pause(original)
        before, after = listening_samples(original), listening_samples(played)
        self.assertEqual(after[:len(before)], before)
        self.assertAlmostEqual((len(after) - len(before)) / 44100, 1, delta=.02)
        self.assertFalse(any(after[len(before) + 1152:]))

    @patch("study.audio.french.synthesize")
    def test_playback_keeps_ranges_consistent_without_changing_the_saved_question(self, provider):
        original = listening_mp3("sine=frequency=440:duration=1", seek_table=True)
        provider.return_value = original, TIMING
        url = self.study(1, 1).context["listening_audio"]["prepare_url"]
        self.assertEqual(self.prepare(url).status_code, 200)
        with self.settings(FRENCH_AUDIO_GENERATION_ENABLED=False):
            media = self.study(1, 1).context["listening_audio"]["url"]
            response = self.client.get(media)
            played = response.content
            self.assertGreater(len(played), len(original))
            with patch("study.audio.listening.subprocess.run") as ffmpeg:
                self.assertEqual(self.client.head(media)["Content-Length"], str(len(played)))
                tail = self.client.get(media, HTTP_RANGE=f"bytes={len(original)}-", HTTP_IF_RANGE=response["ETag"])
                ffmpeg.assert_not_called()
            self.assertEqual(tail.status_code, 206)
            self.assertEqual(tail.content, played[len(original):])
            with patch("study.audio.listening.MAX_AUDIO_BYTES", len(original)):
                self.assertEqual(self.client.get(media, HTTP_IF_NONE_MATCH=response["ETag"]).content, original)
        saved = EO3Narration.objects.get()
        self.assertEqual(bytes(saved.audio), original)
        self.assertEqual(saved.timing, TIMING)
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_cached_media_is_authenticated_and_exam_claim_is_not_a_reusable_url(self, provider):
        url = self.study(1, 1).context["listening_audio"]["prepare_url"]
        self.assertEqual(self.prepare(url).status_code, 200)
        self.assertEqual(self.prepare(url, pin="").status_code, 200)
        with self.settings(ELEVENLABS_API_KEY="", ADMIN_PIN="", FRENCH_AUDIO_CHARACTER_BUDGET=0):
            media = self.study(1, 1).context["listening_audio"]["url"]
            self.assertEqual(self.client.get(media, HTTP_RANGE="bytes=0-2").content, AUDIO[:3])
            self.assertEqual(Client().get(media).status_code, 302)
            exam = self.client.post(reverse("study:comprehension_oral_start", args=["co-test-1"]), {"action": "simulation"})
            page = self.client.get(exam.url)
            for hidden in (media, "data-co-audio-text", "data-co-prepare", "data-co-starts", "anniversaire"):
                self.assertNotContains(page, hidden)
            self.assertEqual(self.client.get(media).status_code, 404)
            self.assertEqual(self.prepare(url).status_code, 404)
            play = self.client.post(exam.url, {"action": "play"})
            self.assertEqual(play["Content-Type"], "audio/mpeg")
            self.assertEqual(play.content, AUDIO)
            self.assertIn("no-store", play["Cache-Control"])
            self.assertEqual(self.client.post(exam.url, {"action": "play"}).status_code, 409)
            results = self.client.post(exam.url, {"action": "finish"}, follow=True)
            self.assertContains(results, media, count=1)
            self.assertEqual(self.client.get(media).content, AUDIO)
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, []))
    def test_pre_cast_attempt_borrows_only_an_identical_recording(self, provider):
        first = self.client.post(reverse("study:comprehension_oral_start", args=["co-test-1"]))
        attempt = ComprehensionAttempt.objects.get()
        question = attempt.content_snapshot["questions"][0]
        question["listening"].pop("prompt_voice_role")
        question["listening"].pop("spoken_choices_voice_role")
        attempt.save(update_fields=["content_snapshot"])
        url = self.client.get(first.url).context["listening_audio"]["prepare_url"]
        self.assertEqual(self.prepare(url).status_code, 200)
        self.assertContains(self.client.get(first.url), "data-co-recorded")
        question["choices"][0]["text_fr"] = "Une ancienne réponse."
        attempt.save(update_fields=["content_snapshot"])
        page = self.client.get(first.url)
        self.assertNotContains(page, "data-co-recorded")
        self.assertNotContains(page, "data-co-prepare")
        self.assertContains(page, "Une ancienne réponse.")
        provider.assert_called_once()


@override_settings(**{**SETTINGS, "ELEVENLABS_VOICE_ID": "kENkNtk0xyzG09WW40xE"})
class InAppSampleTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("sample-listener")
        self.client.force_login(self.user)
        self.model = catalogue.tache_three_models()[SAMPLE_GROUP]
        self.spec = narration_spec(self.model)
        self.url = reverse("study:eo3_audio_prepare", args=["culture-p1", self.spec.fingerprint])

    def prepare(self, **kwargs):
        return self.client.post(self.url, {"confirm_cost": True, "pin": AUDIO_PIN, **kwargs}, content_type="application/json")

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_one_authorized_public_sample_writes_current_eo3_cache_and_reuses(self, provider):
        self.assertEqual(narration_presentation(self.model)["prepare_url"], self.url)
        response = self.prepare(voice_id="NotTheAuditionVoice")
        self.assertEqual(response.status_code, 200)
        self.assertIn("data-eo3-audio", response.json()["html"])
        self.assertEqual(bytes(EO3Narration.objects.get().audio), AUDIO)
        self.assertEqual(FrenchNarration.objects.get().status, "ready")
        budget = FrenchNarrationBudget.objects.get()
        self.assertTrue(budget.sample_claimed)
        self.assertEqual(budget.reserved_characters, len(self.spec.text))
        self.assertEqual(self.prepare().status_code, 200)
        self.client.force_login(factories.make_user("second-listener"))
        self.assertEqual(self.prepare().status_code, 200)
        self.assertEqual(self.client.get(narration_presentation(self.model)["url"]).content, AUDIO)
        provider.assert_called_once_with(self.spec, timing=True)

    @patch("study.audio.french.synthesize")
    def test_confirmation_csrf_login_group_voice_and_feature_gate(self, provider):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.prepare(confirm_cost=False).status_code, 400)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.post(self.url, {"confirm_cost": True}, content_type="application/json").status_code, 403)
        self.assertEqual(self.client.post(reverse(
            "study:eo3_audio_prepare", args=["culture-p2", self.spec.fingerprint],
        ), {"confirm_cost": True}, content_type="application/json").status_code, 404)
        with self.settings(EO3_AUDIO_SAMPLE_ENABLED=False):
            self.assertEqual(self.prepare().status_code, 403)
        with self.settings(ELEVENLABS_VOICE_ID="OtherVoice"):
            self.assertEqual(self.prepare().status_code, 409)
        with self.settings(ON_VERCEL=True):
            self.assertEqual(self.prepare().status_code, 503)
        self.client.logout()
        self.assertEqual(self.prepare().status_code, 302)
        provider.assert_not_called()
        self.assertFalse(EO3Narration.objects.exists())
        self.assertFalse(FrenchNarrationBudget.objects.exists())

    @patch("study.audio.french.synthesize", side_effect=NarrationError("Provider timeout; inspect usage."))
    def test_ambiguous_sample_failure_claim_is_durable_and_never_retried(self, provider):
        self.assertEqual(self.prepare().status_code, 409)
        self.assertEqual(self.prepare().status_code, 409)
        self.assertTrue(FrenchNarrationBudget.objects.get().sample_claimed)
        self.assertEqual(FrenchNarration.objects.get().status, "failed")
        presentation = narration_presentation(self.model)
        self.assertEqual(presentation["prepare_url"], "")
        self.assertTrue(presentation["sample_attempted"])
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_claim_is_global_even_after_text_or_model_changes(self, provider):
        self.assertEqual(self.prepare().status_code, 200)
        edited = replace(self.model, response=replace(self.model.response, conclusion="Autre conclusion."))
        with patch.object(catalogue, "tache_three_public_models", return_value={SAMPLE_GROUP: edited}):
            self.url = reverse("study:eo3_audio_prepare", args=["culture-p1", narration_spec(edited).fingerprint])
            self.assertEqual(self.prepare().status_code, 200)
            self.assertEqual(self.client.post(self.url, {
                "confirm_cost": True, "pin": AUDIO_PIN, "refresh": True,
            }, content_type="application/json").status_code, 409)
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_missing_key_does_not_consume_the_single_attempt(self, provider):
        with self.settings(ELEVENLABS_API_KEY=""):
            self.assertEqual(self.prepare().status_code, 409)
            self.assertFalse(FrenchNarrationBudget.objects.exists())
        self.assertEqual(self.prepare().status_code, 200)
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", side_effect=PreSynthesisRejection())
    def test_verified_plan_denial_keeps_proof_and_requires_a_different_voice(self, provider):
        response = self.prepare()
        self.assertEqual(response.status_code, 409)
        self.assertIn("voix par défaut", response.json()["message"])
        self.assertEqual(FrenchNarration.objects.get().status, "plan_denied")
        self.assertFalse(FrenchNarrationBudget.objects.get().sample_claimed)
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, len(self.spec.text))
        self.assertFalse(narration_presentation(self.model)["prepare_url"])
        for _ in range(10):
            self.assertEqual(self.prepare().status_code, 409)
        self.client.force_login(factories.make_user("other-retry-listener"))
        self.assertEqual(self.prepare().status_code, 409)
        with self.settings(ELEVENLABS_MODEL_ID="other_model"):
            spec = narration_spec(self.model)
            self.url = reverse("study:eo3_audio_prepare", args=["culture-p1", spec.fingerprint])
            self.assertEqual(self.prepare().status_code, 409)
        provider.assert_called_once()
        with self.settings(ELEVENLABS_VOICE_ID="DefaultVoice"):
            spec = narration_spec(self.model)
            self.url = reverse("study:eo3_audio_prepare", args=["culture-p1", spec.fingerprint])
            self.assertTrue(narration_presentation(self.model)["prepare_url"])
            self.assertEqual(self.prepare(confirm_cost=False).status_code, 400)
            provider.side_effect = None
            provider.return_value = (AUDIO, TIMING)
            self.assertEqual(self.prepare(player_id="eo3-response-player").status_code, 200)
            self.assertEqual(bytes(EO3Narration.objects.get().audio), AUDIO)
            self.assertTrue(FrenchNarrationBudget.objects.get().sample_claimed)
            self.assertEqual(self.prepare().status_code, 200)
        self.assertEqual(provider.call_count, 2)

    @patch("study.audio.french.synthesize", side_effect=PreSynthesisRejection())
    def test_verified_denials_are_globally_bounded_across_voices(self, provider):
        for index in range(SAMPLE_REJECTION_LIMIT + 1):
            with self.settings(ELEVENLABS_VOICE_ID=f"RestrictedVoice{index}"):
                spec = narration_spec(self.model)
                self.url = reverse("study:eo3_audio_prepare", args=["culture-p1", spec.fingerprint])
                self.assertEqual(self.prepare().status_code, 409)
        self.assertEqual(provider.call_count, SAMPLE_REJECTION_LIMIT)
        self.assertEqual(FrenchNarration.objects.filter(status="plan_denied").count(), SAMPLE_REJECTION_LIMIT)
        self.assertFalse(FrenchNarrationBudget.objects.get().sample_claimed)
        self.assertFalse(narration_presentation(self.model)["prepare_url"])

    @patch("study.audio.french.synthesize", side_effect=NarrationError("HTTP 403 without proof."))
    def test_unclassified_legacy_failure_stays_locked_after_voice_change(self, provider):
        self.assertEqual(self.prepare().status_code, 409)
        self.assertEqual(FrenchNarration.objects.get().status, "failed")
        self.assertTrue(FrenchNarrationBudget.objects.get().sample_claimed)
        with self.settings(ELEVENLABS_VOICE_ID="DefaultVoice"):
            spec = narration_spec(self.model)
            self.url = reverse("study:eo3_audio_prepare", args=["culture-p1", spec.fingerprint])
            self.assertEqual(self.prepare().status_code, 409)
            presentation = narration_presentation(self.model)
            self.assertFalse(presentation["prepare_url"])
            self.assertIn("motif exact n’a pas été conservé", presentation["sample_issue"])
        provider.assert_called_once()
