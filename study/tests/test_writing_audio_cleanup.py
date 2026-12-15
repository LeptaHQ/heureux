from array import array
import hashlib
from io import StringIO
import subprocess
from unittest.mock import patch

import imageio_ffmpeg
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from study.expression.ee.audio import narration_group, recording_url, response_sources
from study.expression.ee.responses import model_version_keys, writing_model_versions
from study.expression.eo.tache_3.audio import WORD, NarrationSource, text_narration_spec
from study.models import (
    Annotation, AnnotationKind, EO3Narration, FrenchNarration, FrenchNarrationBudget,
    PersonalWritingResponse, WritingResponseOverride,
)

from . import factories
from .test_eo3_audio import ON_DEMAND_SETTINGS


@override_settings(**ON_DEMAND_SETTINGS)
class WritingAudioCleanupTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = factories.make_user("restored-audio-owner")
        cls.other = factories.make_user("restored-audio-other")
        cls.task = factories.make_task(factories.make_part("ee"), "tache-2")
        cls.sujet = factories.make_writing_sujet(
            cls.task, prompt="Racontez votre expérience.", versions=("Mon récit.",),
        )
        cls.audio = subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=0.9",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=0.1",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]",
                "-map", "[a]", "-ar", "44100", "-ac", "1", "-b:a", "64k", "-f", "mp3", "pipe:1",
            ],
            capture_output=True, check=True, timeout=30,
        ).stdout

    def setUp(self):
        self.client.force_login(self.user)

    def original(self, *, kind="public", sujet=None, canonical=None, prefix=None):
        sujet = sujet or self.sujet
        canonical = canonical or sujet
        personal, overrides = None, {}
        owner = None
        if kind == "personal":
            owner = self.user.pk
            personal = PersonalWritingResponse.objects.create(
                user=self.user, sujet=canonical, body="Mon texte privé.",
            )
        elif kind == "copy":
            owner = self.user.pk
            key = model_version_keys(canonical.model_versions)[0]
            overrides[key] = WritingResponseOverride.objects.create(
                user=self.user, sujet=canonical, version_key=key, body="Ma copie privée.",
            )
        cards = writing_model_versions(canonical, overrides)
        sources = response_sources(sujet, canonical, cards, personal, owner)
        self.source = sources["personal" if personal else "model-1"]
        prompt = (prefix or "Analysez le sujet d'examen suivant : INFOS FAMILLES ") + sujet.prompt
        track = self.source.group.rsplit("/", 1)[-1].split("-", 2)[-1]
        key = hashlib.sha256(prompt.encode()).hexdigest()[:16]
        body = self.source.text.partition("\n\n")[2]
        spec = text_narration_spec(
            narration_group(sujet.pk, f"prompt-{key}-{track}"),
            f"{prompt}\n\n{body}", owner,
            voice_id="OriginalVoice",
        )
        words = WORD.findall(prompt)
        removed = len(words) - len(WORD.findall(sujet.prompt))
        timing = [
            [
                [word, round(index * 900 / removed), round((index + .8) * 900 / removed)]
                for index, word in enumerate(words[:removed])
            ] + [
                [word, 1000 + index * 100, 1080 + index * 100]
                for index, word in enumerate(words[removed:])
            ],
            [
                [word, 2000 + index * 200, 2180 + index * 200]
                for index, word in enumerate(WORD.findall(self.source.text.partition("\n\n")[2]))
            ],
        ]
        EO3Narration.objects.create(
            pk=spec.fingerprint, group=spec.group, voice_id=spec.voice_id, model_id=spec.model_id,
            audio=self.audio, timing=timing,
        )
        FrenchNarration.objects.create(
            pk=spec.fingerprint, target_group=spec.group, text=spec.text,
            owner_id=owner, requested_by=self.user, voice_id=spec.voice_id,
            model_id=spec.model_id, status="ready",
        )
        return spec

    def restore(self):
        output, errors = StringIO(), StringIO()
        call_command("restore_writing_audio", stdout=output, stderr=errors)
        return output.getvalue(), errors.getvalue()

    def detail(self, sujet=None):
        return self.client.get(reverse(
            "study:writing_sujet_detail", args=["ee", "tache-2", (sujet or self.sujet).pk],
        ))

    @patch("study.audio.french.synthesize")
    def test_existing_audio_returns_trimmed_with_timing_without_paid_generation_or_lost_data(self, provider):
        original = self.original()
        for kind in (AnnotationKind.HIGHLIGHT, AnnotationKind.NOTE):
            Annotation.objects.create(
                user=self.user, task=self.task, kind=kind,
                source_key=f"writing-sujet:{self.sujet.pk}:model-1",
                quote="Mon récit", start_offset=0, end_offset=9, body="Ma note.",
            )
        originals = (
            EO3Narration.objects.values().get(pk=original.fingerprint),
            FrenchNarration.objects.values().get(pk=original.fingerprint),
            list(Annotation.objects.values()),
        )
        output, errors = self.restore()
        self.assertIn("1 restored locally", output)
        self.assertEqual(errors, "")
        with self.settings(FRENCH_AUDIO_GENERATION_ENABLED=False, ELEVENLABS_API_KEY=""):
            page = self.detail()
            player = page.context["primary_version_card"]["audio"]
            self.assertTrue(player["ready"])
            self.assertFalse(player["stale"])
            self.assertNotContains(page, "Consigne corrigée")
            restored = EO3Narration.objects.exclude(pk=original.fingerprint).get()
            self.assertEqual(player["url"], recording_url(self.source, restored.pk))
            self.assertEqual(self.client.get(player["url"]).content, bytes(restored.audio))
            playlist = self.client.get(reverse("study:ee2_audio_playlist", args=[self.sujet.pk])).json()
            self.assertIn(restored.pk, playlist["tracks"][0]["audio_url"])
        self.assertEqual(restored.voice_id, original.voice_id)
        self.assertEqual(restored.created_at, originals[0]["created_at"])
        self.assertEqual(
            [[item[0] for item in paragraph] for paragraph in restored.timing],
            [WORD.findall(part) for part in self.source.text.split("\n\n")],
        )
        self.assertLess(restored.timing[0][0][1], 120)
        journal = FrenchNarration.objects.exclude(pk=original.fingerprint).get()
        self.assertEqual(journal.text, self.source.text)
        self.assertIsNone(journal.owner_id)
        self.assertEqual(journal.requested_by_id, self.user.pk)
        self.assertEqual(self.client.get(recording_url(
            NarrationSource(original.group, original.text), original.fingerprint,
        )).content, self.audio)
        self.assertEqual(EO3Narration.objects.values().get(pk=original.fingerprint), originals[0])
        self.assertEqual(FrenchNarration.objects.values().get(pk=original.fingerprint), originals[1])
        self.assertEqual(list(Annotation.objects.values()), originals[2])
        decoded = subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
                "-f", "mp3", "-i", "pipe:0", "-ar", "8000", "-ac", "1", "-f", "f32le", "pipe:1",
            ],
            input=bytes(restored.audio), capture_output=True, check=True, timeout=30,
        ).stdout
        samples = array("f")
        samples.frombytes(decoded)
        self.assertAlmostEqual(len(samples) / 8000, 2.1, delta=.15)
        segment = samples[1600:5600]
        frequency = sum(a <= 0 < b for a, b in zip(segment, segment[1:])) * 8000 / len(segment)
        self.assertAlmostEqual(frequency, 880, delta=20)
        snapshot = list(EO3Narration.objects.order_by("pk").values())
        with patch("study.expression.ee.audio_cleanup.trim_recording") as trim:
            output, errors = self.restore()
        self.assertIn("1 already ready", output)
        self.assertEqual(errors, "")
        trim.assert_not_called()
        self.assertEqual(list(EO3Narration.objects.order_by("pk").values()), snapshot)
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    @patch("study.audio.french.synthesize")
    def test_private_personal_and_model_copies_remain_owner_only(self, provider):
        for kind in ("personal", "copy"):
            sujet = factories.make_writing_sujet(
                self.task, prompt="Racontez votre expérience.", versions=("Mon récit.",),
            )
            original = self.original(kind=kind, sujet=sujet)
            output, errors = self.restore()
            self.assertEqual(errors, "")
            journal = FrenchNarration.objects.get(target_group=self.source.group)
            self.assertEqual(journal.owner_id, self.user.pk)
            url = recording_url(self.source, journal.pk)
            self.assertEqual(self.client.get(url).status_code, 200)
            self.client.force_login(self.other)
            self.assertEqual(self.client.get(url).status_code, 404)
            self.client.force_login(self.user)
            self.assertEqual(bytes(EO3Narration.objects.get(pk=original.fingerprint).audio), self.audio)
        provider.assert_not_called()

    def test_alias_restores_to_its_clean_canonical_without_duplicate_takes(self):
        self.sujet.slug = "janvier-combinaison-9"
        self.sujet.save(update_fields=["slug"])
        alias = factories.make_writing_sujet(
            self.task, slug="decembre-combinaison-2", prompt=self.sujet.prompt,
        )
        self.original(sujet=alias, canonical=self.sujet, prefix="INFOS FAMILLES ")
        output, errors = self.restore()
        self.assertIn("1 restored locally", output)
        self.assertEqual(errors, "")
        for sujet in (self.sujet, alias):
            self.assertTrue(self.detail(sujet).context["primary_version_card"]["audio"]["ready"])
        self.assertEqual(EO3Narration.objects.count(), 2)

    def test_missing_timing_and_changed_private_response_are_not_guessed(self):
        original = self.original(kind="personal")
        PersonalWritingResponse.objects.filter(user=self.user, sujet=self.sujet).update(body="Une réponse modifiée.")
        with patch("study.expression.ee.audio_cleanup.trim_recording") as trim:
            output, errors = self.restore()
        self.assertIn("1 originals retained", output)
        self.assertIn("no longer the current response", errors)
        trim.assert_not_called()
        PersonalWritingResponse.objects.filter(user=self.user, sujet=self.sujet).update(body="Mon texte privé.")
        EO3Narration.objects.filter(pk=original.fingerprint).update(timing=[])
        with (
            patch("study.expression.ee.audio_cleanup.trim_recording") as trim,
            self.assertRaisesMessage(CommandError, "1 current writing audio sources remain unavailable"),
        ):
            self.restore()
        trim.assert_not_called()
        self.assertEqual(EO3Narration.objects.count(), 1)

    def test_in_flight_corrected_identity_is_not_overwritten(self):
        self.original()
        spec = text_narration_spec(self.source.group, self.source.text, voice_id="OriginalVoice")
        FrenchNarration.objects.create(
            pk=spec.fingerprint, target_group=spec.group, text=spec.text,
            voice_id=spec.voice_id, model_id=spec.model_id, status="working",
        )
        before = list(FrenchNarration.objects.order_by("pk").values())
        with self.assertRaisesMessage(CommandError, "1 current writing audio sources remain unavailable"):
            self.restore()
        self.assertEqual(list(FrenchNarration.objects.order_by("pk").values()), before)
        self.assertEqual(EO3Narration.objects.count(), 1)

    def test_out_of_bounds_cuts_and_truncated_audio_cannot_be_marked_ready(self):
        original = self.original()
        timing = EO3Narration.objects.get(pk=original.fingerprint).timing
        beyond_end = [
            [[word, start + 10000, end + 10000] for word, start, end in paragraph]
            for paragraph in timing
        ]
        timing[-1][-1][2] = 30000
        for invalid in (beyond_end, timing):
            with self.subTest(timing=invalid):
                EO3Narration.objects.filter(pk=original.fingerprint).update(timing=invalid)
                with self.assertRaisesMessage(CommandError, "1 current writing audio sources remain unavailable"):
                    self.restore()
                self.assertEqual(EO3Narration.objects.count(), 1)
                self.assertEqual(FrenchNarration.objects.count(), 1)
                self.assertEqual(bytes(EO3Narration.objects.get(pk=original.fingerprint).audio), self.audio)

    def test_another_original_can_resolve_a_failed_current_candidate(self):
        self.original()
        self.original(prefix="INFOS FAMILLES ")
        first = EO3Narration.objects.order_by("pk").first()
        EO3Narration.objects.filter(pk=first.pk).update(timing=[])
        output, errors = self.restore()
        self.assertIn("1 restored locally", output)
        self.assertIn("1 originals retained", output)
        self.assertIn("cannot be located safely", errors)
        self.assertTrue(self.detail().context["primary_version_card"]["audio"]["ready"])
        self.assertEqual(EO3Narration.objects.count(), 3)

    def test_an_existing_clean_take_can_resolve_an_unrestorable_current_candidate(self):
        original = self.original()
        EO3Narration.objects.filter(pk=original.fingerprint).update(timing=[])
        spec = text_narration_spec(self.source.group, self.source.text, voice_id="AnotherVoice")
        EO3Narration.objects.create(
            pk=spec.fingerprint, group=spec.group, voice_id=spec.voice_id, model_id=spec.model_id,
            audio=self.audio,
        )
        FrenchNarration.objects.create(
            pk=spec.fingerprint, target_group=spec.group, text=spec.text,
            voice_id=spec.voice_id, model_id=spec.model_id, status="ready",
        )
        with patch("study.expression.ee.audio_cleanup.trim_recording") as trim:
            output, errors = self.restore()
        self.assertIn("0 restored locally", output)
        self.assertIn("1 originals retained", output)
        self.assertIn("cannot be located safely", errors)
        trim.assert_not_called()
        self.assertTrue(self.detail().context["primary_version_card"]["audio"]["ready"])
        self.assertEqual(EO3Narration.objects.count(), 2)
