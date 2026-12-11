import hashlib
import json
from unittest.mock import patch

import httpx

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from study.models import FrenchNarration, FrenchNarrationBudget

from . import factories
from .test_audio_pin import PIN_SETTINGS
from .test_eo3_audio import upstream


PUBLIC_CLIPS = "https://storage.googleapis.com/eleven-public-prod/premade/voices/"


def voice(voice_id, **fields):
    return {
        "voice_id": voice_id, "name": voice_id, "category": "premade",
        "preview_url": f"{PUBLIC_CLIPS}{voice_id}/preview.mp3", **fields,
    }


@override_settings(**PIN_SETTINGS, ELEVENLABS_VOICE_COLLECTION_ID="")
class VoicePreviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = factories.make_user("voice-preview-reader")

    def setUp(self):
        self.client.force_login(self.user)
        self.url = reverse("study:french_audio_voices")
        cache.clear()
        self.addCleanup(cache.clear)

    def provider(self, respond):
        requests = []

        def handle(request):
            requests.append(request)
            self.assertEqual((request.method, request.url.scheme, request.url.host), (
                "GET", "https", "api.elevenlabs.io",
            ))
            self.assertEqual(request.headers["xi-api-key"], PIN_SETTINGS["ELEVENLABS_API_KEY"])
            self.assertEqual(request.content, b"")
            return respond(request)

        transport = patch(
            "study.audio.voice_previews.httpx.HTTPTransport", return_value=httpx.MockTransport(handle),
        )
        transport.start()
        self.addCleanup(transport.stop)
        return requests

    @override_settings(ELEVENLABS_VOICE_COLLECTION_ID="ReadingVoices")
    def test_configured_collection_only_returns_public_previews_and_prefers_the_french_clip(self):
        default = voice(PIN_SETTINGS["ELEVENLABS_VOICE_ID"])
        french_clip = f"{PUBLIC_CLIPS}ListedVoice/french.mp3"
        listed = voice(
            "ListedVoice", category="professional", preview_url=None,
            sharing={"status": "copied", "enabled_in_library": True},
            verified_languages=[{"language": "fr", "model_id": "multilingual", "preview_url": french_clip}],
            description="Provider account details",
        )
        voices = [
            default, listed, listed,
            voice("UncollectedStockVoice", collection_ids=[]),
            voice("PrivateVoice", category="cloned", labels={"language": "fr"}),
            voice(
                "RestrictedVoice", category="professional", labels={"language": "fr"},
                sharing={"status": "enabled", "enabled_in_library": True, "whitelisted_emails": ["private"]},
            ),
            voice("ForeignHost", labels={"language": "fr"}, preview_url="https://example.com/preview.mp3"),
            voice("ForeignBucket", labels={"language": "fr"},
                  preview_url="https://storage.googleapis.com/unrelated/preview.mp3"),
        ]
        requests = self.provider(lambda _: upstream(json.dumps({"voices": voices}).encode(), "application/json"))

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json(), {
            "default": {
                "id": default["voice_id"], "name": default["name"],
                "preview_url": default["preview_url"], "preview_in_french": False,
            },
            "voices": [{
                "id": "ListedVoice", "name": "ListedVoice", "preview_url": french_clip, "preview_in_french": True,
            }],
        })
        self.assertEqual(self.client.get(self.url).json(), response.json())
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.path, "/v2/voices")
        self.assertEqual(requests[0].url.params["collection_id"], "ReadingVoices")
        self.assertFalse(FrenchNarration.objects.exists())
        self.assertFalse(FrenchNarrationBudget.objects.exists())

    @override_settings(ELEVENLABS_VOICE_ID="kENkNtk0xyzG09WW40xE")
    @patch("study.audio.voice_previews.httpx.HTTPTransport")
    def test_shared_heureux_collection_includes_voices_without_previews(self, transport):
        digest = hashlib.sha256(b"SharedCollection").hexdigest()
        with patch("study.audio.voice_previews.HEUREUX_COLLECTION_ID_SHA256", digest):
            for collection_id in ("", "SharedCollection"):
                with self.subTest(collection_id=collection_id), self.settings(ELEVENLABS_VOICE_COLLECTION_ID=collection_id):
                    response = self.client.get(self.url)
                    self.assertEqual(response.status_code, 200)
                    data = response.json()
                    voices = {item["name"]: item for item in data["voices"]}
                    self.assertTrue(voices["Alex - Native French"]["preview_in_french"])
                    self.assertIsNone(voices["Justine - Serene French Woman"]["preview_url"])
                    self.assertEqual(data["default"], voices["Marcel - Warm and Conversational"])
        transport.assert_not_called()
        self.assertFalse(FrenchNarration.objects.exists())
        self.assertFalse(FrenchNarrationBudget.objects.exists())

    @override_settings(ELEVENLABS_VOICE_COLLECTION_ID="ReadingVoices")
    def test_empty_collection_keeps_the_default_without_fetching_stock_voices(self):
        default = voice(PIN_SETTINGS["ELEVENLABS_VOICE_ID"])

        def respond(request):
            data = default if request.url.path == f"/v1/voices/{default['voice_id']}" else {"voices": []}
            return upstream(json.dumps(data).encode(), "application/json")

        requests = self.provider(respond)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["voices"], [])
        self.assertEqual(data["default"]["id"], default["voice_id"])
        self.assertEqual([(request.url.path, request.url.params.get("collection_id")) for request in requests], [
            ("/v2/voices", "ReadingVoices"), (f"/v1/voices/{default['voice_id']}", None),
        ])

    @override_settings(ELEVENLABS_VOICE_COLLECTION_ID="ReadingVoices")
    def test_collection_lists_only_voices_from_its_pages_without_an_account_wide_fallback(self):
        default = voice(PIN_SETTINGS["ELEVENLABS_VOICE_ID"])
        first = voice("FirstVoice", collection_ids=["ReadingVoices"])
        second = voice(
            "SecondVoice", collection_ids=["ReadingVoices"], category="professional", is_bookmarked=False,
            sharing={"status": "copied", "enabled_in_library": True},
        )

        def respond(request):
            if request.url.params.get("collection_id") == "MissingCollection":
                return upstream(b"{}", "application/json", 404)
            if "next_page_token" in request.url.params:
                data = {"voices": [second, default]}
            else:
                data = {
                    "voices": [first, voice("OutsideCollection", collection_ids=["AnotherCollection"])],
                    "has_more": True, "next_page_token": "second-page",
                }
            return upstream(json.dumps(data).encode(), "application/json")

        requests = self.provider(respond)
        data = self.client.get(self.url).json()
        self.assertEqual([item["id"] for item in data["voices"]], ["FirstVoice", "SecondVoice"])
        self.assertEqual(data["default"]["id"], default["voice_id"])
        with self.settings(ELEVENLABS_VOICE_COLLECTION_ID="MissingCollection"):
            self.assertEqual(self.client.get(self.url).status_code, 503)
        self.assertEqual([
            (request.url.params.get("collection_id"), request.url.params.get("next_page_token"))
            for request in requests
        ], [("ReadingVoices", None), ("ReadingVoices", "second-page"), ("MissingCollection", None)])
        self.assertTrue(all(request.url.path == "/v2/voices" and "voice_type" not in request.url.params
                            for request in requests))

    def test_manual_lookup_does_not_expose_private_signed_or_unknown_clips(self):
        tested = {
            "PublicVoice": voice("PublicVoice"),
            "PrivateVoice": voice("PrivateVoice", category="cloned"),
            "SignedVoice": voice("SignedVoice", preview_url=f"{PUBLIC_CLIPS}SignedVoice/preview.mp3?signature=test"),
            "NoClip": voice("NoClip", preview_url=None),
        }

        def respond(request):
            item = tested.get(request.url.path.rsplit("/", 1)[-1])
            if item is None:
                return upstream(b'{"detail": "private provider detail"}', "application/json", 404)
            return upstream(json.dumps(item).encode(), "application/json")

        requests = self.provider(respond)
        public = self.client.get(self.url, {"voice_id": " PublicVoice "}).json()
        self.assertEqual(public["voice"]["preview_url"], tested["PublicVoice"]["preview_url"])
        for voice_id in ("PrivateVoice", "SignedVoice", "NoClip", "UnknownVoice"):
            with self.subTest(voice_id=voice_id):
                for _ in range(2):
                    self.assertEqual(self.client.get(self.url, {"voice_id": voice_id}).json(), {"voice": None})
        self.assertEqual([request.url.path for request in requests], [
            f"/v1/voices/{voice_id}" for voice_id in ("PublicVoice", "PrivateVoice", "SignedVoice", "NoClip", "UnknownVoice")
        ])

    @patch("study.audio.voice_previews.httpx.HTTPTransport")
    def test_unavailable_generation_or_invalid_requests_do_not_contact_provider(self, transport):
        self.assertEqual(self.client.get(self.url, {"voice_id": "invalid/id"}).status_code, 400)
        self.assertEqual(self.client.post(self.url).status_code, 405)
        with self.settings(FRENCH_AUDIO_GENERATION_ENABLED=False):
            self.assertEqual(self.client.get(self.url).status_code, 503)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        transport.assert_not_called()

    @override_settings(ELEVENLABS_VOICE_COLLECTION_ID="ReadingVoices")
    def test_provider_permission_errors_and_redirects_stay_private_and_are_not_retried(self):
        def respond(request):
            if request.url.path.endswith("/RedirectedVoice"):
                return upstream(b"", "application/json", 302, {"Location": "https://example.com/"})
            return upstream(b'{"detail": "private provider detail"}', "application/json", 403)

        requests = self.provider(respond)
        for params in ({}, {"voice_id": "RedirectedVoice"}):
            for _ in range(2):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 503)
                self.assertNotContains(response, "private provider detail", status_code=503)
        self.assertEqual(len(requests), 2)
