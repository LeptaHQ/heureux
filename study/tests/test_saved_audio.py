from dataclasses import asdict
import hashlib
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from study.catalogue import registry as catalogue
from study.expression.ee.audio import narration_group, narration_text, response_sources
from study.expression.ee.adoption import adopt_ee2_defaults, preview_ee2_adoption
from study.expression.ee.responses import model_version_keys, writing_model_versions
from study.expression.eo.tache_3.audio import (
    generate_narration, narration_presentation, narration_source, narration_spec,
    text_narration_spec,
)
from study.audio.french import enqueue, generate_prepared, source_grant, speech_spec
from study.models import (
    Annotation, AnnotationKind, EO3Narration, FrenchNarration, FrenchNarrationBudget, PersonalResponse, PersonalWritingResponse,
    Prompt, WritingResponseOverride,
)
from study.expression.personalization import effective_response
from study.navigation.routing import prompt_detail_url

from . import factories
from .test_eo3_audio import AUDIO, AUDIO_PIN, ON_DEMAND_SETTINGS, TIMING


def saved_writing_take(sujet, index=0, *, timing=TIMING, tracked=True, response_only=False):
    card = writing_model_versions(sujet, {})[index]
    if response_only:
        spec = text_narration_spec(narration_group(sujet.pk, card["key"]), narration_text(card["content"]["body"]))
    else:
        source = response_sources(sujet, sujet, [card], None, None)[card["copy_key"]]
        spec = text_narration_spec(source.group, source.text)
    EO3Narration.objects.create(
        fingerprint=spec.fingerprint, group=spec.group, voice_id=spec.voice_id,
        model_id=spec.model_id, audio=AUDIO, timing=timing,
    )
    if tracked:
        FrenchNarration.objects.create(
            pk=spec.fingerprint, target_group=spec.group, text=spec.text,
            voice_id=spec.voice_id, model_id=spec.model_id, status="ready",
        )
    return spec


@override_settings(**ON_DEMAND_SETTINGS)
class SavedSubjectAudioTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("import_content", stdout=StringIO())
        cls.user = factories.make_user("saved-subject-reader")
        cls.other = factories.make_user("other-saved-reader")
        cls.prompt = Prompt.objects.select_related(
            "response__semantic_owner", "theme__task__part",
        ).get(content_key="culture:p26")

    def setUp(self):
        self.client.force_login(self.user)
        self.model = catalogue.tache_three_models()[self.prompt.response.semantic_group]
        self.source = narration_source(self.model)

    def take(self, text=None, owner=None, tracked=True):
        text = self.source.text if text is None else text
        spec = text_narration_spec(self.model.group, text, owner.pk if owner else None)
        EO3Narration.objects.create(
            fingerprint=spec.fingerprint, group=spec.group, voice_id=spec.voice_id,
            model_id=spec.model_id, audio=AUDIO, timing=TIMING,
        )
        if tracked:
            FrenchNarration.objects.create(
                pk=spec.fingerprint, target_group=spec.group, text=text,
                owner=owner, requested_by=self.user, status="ready",
                voice_id=spec.voice_id, model_id=spec.model_id,
            )
        return spec

    def prepare(self, *, refresh=False, pin=None, **data):
        spec = narration_spec(self.model)
        return self.client.post(reverse("study:eo3_audio_prepare", args=[
            self.model.group.removeprefix("eo/tache-3/"), spec.fingerprint,
        ]), {
            "confirm_cost": True, "refresh": refresh, "pin": pin, **data,
        }, content_type="application/json")

    def edit(self, introduction):
        content = self.model.response
        personal, _ = PersonalResponse.objects.update_or_create(
            user=self.user, response=self.prompt.response, defaults={
                "source_prompt": self.prompt, "position_claire": introduction,
                "arguments": [asdict(argument) for argument in content.arguments],
                "nuance": content.nuance, "conclusion": content.conclusion,
            },
        )
        return effective_response(self.prompt.response, self.user, personal=personal)

    @patch("study.audio.french.synthesize")
    def test_voice_change_keeps_saved_audio_with_no_key_pin_or_generation_budget(self, provider):
        old = self.take()
        with self.settings(
            ELEVENLABS_VOICE_ID="NewVoice", ELEVENLABS_API_KEY="", ADMIN_PIN="",
            FRENCH_AUDIO_GENERATION_ENABLED=False, FRENCH_AUDIO_CHARACTER_BUDGET=0,
        ):
            presentation = narration_presentation(self.model)
            self.assertTrue(presentation["ready"])
            self.assertFalse(presentation["stale"])
            self.assertIn(old.fingerprint, presentation["url"])
            self.assertEqual(self.client.get(presentation["url"]).content, AUDIO)
            playlist = self.client.get(reverse("study:eo3_audio_playlist", args=[self.prompt.pk])).json()
            self.assertEqual(len(playlist["tracks"]), 1)
            self.assertIn(old.fingerprint, playlist["tracks"][0]["audio_url"])
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    @patch("study.audio.french.synthesize")
    def test_earlier_text_is_playable_but_not_highlighted_or_silently_regenerated(self, provider):
        old = self.take(self.source.text + "\n\nUne ancienne conclusion.")
        presentation = narration_presentation(self.model)
        self.assertTrue(presentation["stale"])
        self.assertEqual(presentation["timing"], "")
        self.assertIn(old.fingerprint, presentation["url"])
        self.assertTrue(presentation["refresh_url"])
        page = self.client.get(prompt_detail_url(self.prompt))
        self.assertContains(page, "Enregistrement précédent")
        self.assertNotContains(page, "data-eo3-timing=")
        self.assertEqual(self.client.get(presentation["url"]).content, AUDIO)
        reply = self.prepare()
        self.assertEqual(reply.status_code, 200, reply.content)
        self.assertIn(old.fingerprint, reply.json()["html"])
        playlist = self.client.get(reverse("study:eo3_audio_playlist", args=[self.prompt.pk])).json()
        self.assertTrue(playlist["tracks"][0]["previous_version"])
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_only_explicit_refresh_with_pin_creates_current_text_and_voice(self, provider):
        old = self.take(self.source.text + "\n\nUne ancienne conclusion.")
        with self.settings(ELEVENLABS_VOICE_ID="NewVoice"):
            denied = self.prepare(refresh=True)
            self.assertEqual(denied.json()["error"], "pin_required")
            provider.assert_not_called()
            ready = self.prepare(refresh=True, pin=AUDIO_PIN)
            self.assertEqual(ready.status_code, 200, ready.content)
            generated = provider.call_args.args[0]
            self.assertEqual(generated.text, self.source.text)
            self.assertEqual(generated.voice_id, "NewVoice")
            self.assertNotEqual(generated.fingerprint, old.fingerprint)
            presentation = narration_presentation(self.model)
            self.assertFalse(presentation["stale"])
            self.assertIn(generated.fingerprint, presentation["url"])
            self.assertEqual(EO3Narration.objects.count(), 2)
            self.assertEqual(self.client.get(reverse("study:eo3_audio", args=[
                self.model.group.removeprefix("eo/tache-3/"), old.fingerprint,
            ])).content, AUDIO)
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_a_genuinely_missing_recording_uses_new_voice_and_requires_pin(self, provider):
        with self.settings(ELEVENLABS_VOICE_ID="NewVoice"):
            self.assertEqual(self.prepare().json()["error"], "pin_required")
            self.assertEqual(self.prepare(pin=AUDIO_PIN, voice_id="  ").status_code, 200)
        self.assertEqual(provider.call_args.args[0].voice_id, "NewVoice")
        provider.assert_called_once()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_explicit_voice_change_keeps_the_default_take_and_reuses_the_selected_voice(self, provider):
        old = self.take()
        group = self.model.group.removeprefix("eo/tache-3/")
        old_url = reverse("study:eo3_audio", args=[group, old.fingerprint])
        voice = "  Chosen_voice-1  "
        cached = self.prepare(voice_id=voice)
        self.assertEqual(cached.status_code, 200, cached.content)
        self.assertIn(f'src="{old_url}"', cached.json()["html"])
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        self.assertEqual(self.prepare(refresh=True, voice_id=voice).json()["error"], "pin_required")
        provider.assert_not_called()

        ready = self.prepare(refresh=True, voice_id=voice, pin=AUDIO_PIN)
        self.assertEqual(ready.status_code, 200, ready.content)
        spec = provider.call_args.args[0]
        self.assertEqual(spec.voice_id, voice.strip())
        self.assertEqual(spec.text, old.text)
        new_url = reverse("study:eo3_audio", args=[group, spec.fingerprint])
        self.assertIn(f'src="{new_url}"', ready.json()["html"])
        reused = self.prepare(refresh=True, voice_id=voice)
        self.assertEqual(reused.status_code, 200, reused.content)
        self.assertIn(f'src="{new_url}"', reused.json()["html"])
        default = self.prepare(refresh=True, voice_id="")
        self.assertEqual(default.status_code, 200, default.content)
        self.assertIn(f'src="{old_url}"', default.json()["html"])
        self.assertEqual(narration_presentation(self.model)["url"], old_url)
        for url in (old_url, new_url):
            self.assertEqual(self.client.get(url).content, AUDIO)
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, len(old.text))
        provider.assert_called_once_with(spec, timing=True)

    @patch("study.audio.french.synthesize")
    def test_invalid_voice_ids_do_not_queue_or_reserve_audio(self, provider):
        for voice in (None, 42, "not/a/voice", "a" * 129):
            with self.subTest(voice=voice):
                reply = self.prepare(voice_id=voice, pin=AUDIO_PIN)
                self.assertEqual(reply.status_code, 400, reply.content)
                self.assertEqual(reply.json()["error"], "voice_id")
        self.assertFalse(FrenchNarration.objects.exists())
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    def test_earlier_private_take_remains_owner_only_after_edit_and_voice_change(self):
        first = self.edit("Ma première introduction.")
        private_source = narration_source(self.model, first, self.user.pk)
        old = self.take(private_source.text, self.user)
        second = self.edit("Une nouvelle introduction.")
        with self.settings(ELEVENLABS_VOICE_ID="NewVoice"):
            presentation = narration_presentation(self.model, second, self.user.pk)
            self.assertTrue(presentation["stale"])
            self.assertIn(old.fingerprint, presentation["url"])
            reply = self.client.get(presentation["url"])
            self.assertEqual(reply.content, AUDIO)
            self.assertEqual(reply["Cache-Control"], "private, no-store")
            self.client.force_login(self.other)
            self.assertEqual(self.client.get(presentation["url"]).status_code, 404)
            self.assertFalse(narration_presentation(self.model)["ready"])

    @patch("study.audio.french.synthesize")
    def test_offline_theme_uses_only_the_readers_response_and_authorized_recordings(self, provider):
        personal = self.edit("Mon introduction hors ligne.")
        private = self.take(narration_source(self.model, personal, self.user.pk).text, self.user)
        theme = catalogue.eo_tache_three_taxonomy().by_source[self.prompt.content_key].theme
        url = reverse("study:offline_theme", args=["eo", "tache-3", theme.slug])
        self.assertEqual(self.client.get(url).json()["tracks"], [])
        bundle = self.client.get(url, {"audio": "1"}).json()
        self.assertEqual(bundle["account"], str(self.user.pk))
        item = next(item for item in bundle["items"] if item["url"] == prompt_detail_url(self.prompt))
        self.assertIn(personal.position_claire, item["html"])
        self.assertIn("data-eo3-english=", item["html"])
        self.assertIn("subject-hints__french", item["html"])
        self.assertIn("data-eo3-timing=", item["html"])
        self.assertEqual(len(bundle["tracks"]), 1)
        recording = bundle["tracks"][0]
        self.assertIn(private.fingerprint, recording)
        self.assertIn(f'data-offline-audio="{recording}"', item["html"])
        self.assertEqual(self.client.get(recording).content, AUDIO)
        self.edit("Une introduction plus récente.")
        updated = self.client.get(url, {"audio": "1"})
        self.assertContains(updated, "data-eo3-saved-version")
        for control in ("data-eo3-timing", "data-eo3-prepare", "data-speech-grant", "csrfmiddlewaretoken"):
            self.assertNotContains(updated, control)
        self.client.force_login(self.other)
        other = self.client.get(url, {"audio": "1"})
        self.assertNotContains(other, "Une introduction plus récente.")
        self.assertNotContains(other, private.fingerprint)
        self.assertEqual(self.client.get(recording).status_code, 404)
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    def test_private_orphan_is_never_treated_as_a_public_previous_version(self):
        private = self.take(self.source.text, self.other, tracked=False)
        self.assertFalse(narration_presentation(self.model)["ready"])
        url = reverse("study:eo3_audio", args=[
            self.model.group.removeprefix("eo/tache-3/"), private.fingerprint,
        ])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_private_journal_never_becomes_public_and_account_deletion_removes_all_takes(self):
        public = self.take()
        first = self.take(self.source.text, self.other)
        second = self.take(self.source.text + "\n\nUne autre version privée.", self.other)
        FrenchNarration.objects.filter(pk=first.fingerprint).update(status="superseded")
        presentation = narration_presentation(self.model)
        self.assertIn(public.fingerprint, presentation["url"])
        private_url = reverse("study:eo3_audio", args=[
            self.model.group.removeprefix("eo/tache-3/"), first.fingerprint,
        ])
        self.assertEqual(self.client.get(private_url).status_code, 404)
        self.other.delete()
        self.assertFalse(EO3Narration.objects.filter(pk__in=[
            first.fingerprint, second.fingerprint,
        ]).exists())
        self.assertTrue(EO3Narration.objects.filter(pk=public.fingerprint).exists())

    def test_matching_text_is_preferred_over_a_newer_take_of_previous_text(self):
        exact = self.take()
        with self.settings(ELEVENLABS_VOICE_ID="AnotherVoice"):
            self.take(self.source.text + "\n\nUne ancienne conclusion.")
        with self.settings(ELEVENLABS_VOICE_ID="NewVoice"):
            presentation = narration_presentation(self.model)
        self.assertIn(exact.fingerprint, presentation["url"])
        self.assertFalse(presentation["stale"])

    @patch("study.expression.eo.tache_3.audio.synthesize")
    @patch("study.management.commands.generate_eo3_audio.command_generation_pin")
    def test_operator_reuses_saved_subject_and_refresh_estimate_is_explicit(self, pin, provider):
        self.take(self.source.text + "\n\nUne ancienne conclusion.")
        with self.settings(ELEVENLABS_VOICE_ID="NewVoice", ADMIN_PIN=""):
            output = StringIO()
            call_command("generate_eo3_audio", group=self.model.group, confirm_cost=True, stdout=output)
            self.assertIn("0 to generate", output.getvalue())
            output = StringIO()
            call_command("generate_eo3_audio", group=self.model.group, refresh=True, dry_run=True, stdout=output)
            self.assertIn("1 to generate", output.getvalue())
            self.assertFalse(generate_narration(narration_spec(self.model)))
        pin.assert_not_called()
        provider.assert_not_called()

    def test_source_and_owner_journal_must_match_before_reusing_older_text(self):
        old = self.take("Une ancienne intervention.")
        FrenchNarration.objects.filter(pk=old.fingerprint).update(target_group="eo/tache-3/other")
        self.assertFalse(narration_presentation(self.model)["ready"])


@override_settings(**{**ON_DEMAND_SETTINGS, "FRENCH_AUDIO_ENABLED": True, "EO3_AUDIO_ENABLED": False})
class SavedWritingAudioTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = factories.make_user("ee2-audio-reader")
        cls.other = factories.make_user("other-ee2-audio-reader")
        cls.task = factories.make_task(factories.make_part("ee"), "tache-2")
        cls.sujet = factories.make_writing_sujet(
            cls.task, versions=("Bonjour, **l’équipe** !\n\nVoici mon article.",),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def detail(self, sujet, **query):
        return self.client.get(reverse("study:writing_sujet_detail", args=["ee", "tache-2", sujet.pk]), query)

    def playlist(self, sujet, **query):
        return self.client.get(reverse("study:ee2_audio_playlist", args=[sujet.pk]), query).json()

    def prepare(self, player, **data):
        return self.client.post(player["prepare_url"], data, content_type="application/json")

    def test_offline_equivalents_use_visible_canonical_versions_and_share_the_same_track(self):
        theme = {"category": "voyages", "category_label": "Voyages"}
        canonical = factories.make_writing_sujet(
            self.task, slug="avril-combinaison-4", order=1, versions=("Modèle initial.", "Autre modèle."), **theme,
        )
        factories.make_writing_sujet(
            self.task, slug="aout-combinaison-13", prompt=canonical.prompt, order=2, versions=(), **theme,
        )
        saved = saved_writing_take(canonical)
        PersonalWritingResponse.objects.create(user=self.user, sujet=canonical, body="Mon voyage personnel.")
        WritingResponseOverride.objects.create(
            user=self.user, sujet=canonical, version_key=model_version_keys(canonical.model_versions)[1],
            body="Ma seconde version.",
        )
        url = reverse("study:offline_theme", args=["ee", "tache-2", "voyages"])
        own = self.client.get(url, {"audio": "1"}).json()
        self.assertEqual(own["tracks"], [])
        first, alias, vocabulary = own["items"]
        self.assertFalse(first["duplicate"])
        self.assertTrue(alias["duplicate"])
        for item in (first, alias):
            self.assertIn("Mon voyage personnel.", item["html"])
            self.assertIn("Ma seconde version.", item["html"])
            self.assertNotIn("Modèle initial.", item["html"])
            self.assertNotIn("Autre modèle.", item["html"])
        self.assertIn('lang="en"', vocabulary["html"])
        self.client.force_login(self.other)
        shared = self.client.get(url, {"audio": "1"}).json()
        self.assertEqual(len(shared["tracks"]), 1)
        self.assertIn(saved.fingerprint, shared["tracks"][0])
        for item in shared["items"][:2]:
            self.assertIn(shared["tracks"][0], item["html"])
            self.assertNotIn("Mon voyage personnel.", item["html"])
            self.assertIn("Modèle initial.", item["html"])

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_prompt_cleanup_excludes_old_audio_and_preserves_original_downloads_and_notes(self, provider):
        question = self.sujet.prompt
        self.sujet.slug = "janvier-combinaison-9"
        self.sujet.prompt = "Analysez le sujet d'examen suivant : INFOS FAMILLES " + question
        self.sujet.save(update_fields=["slug", "prompt"])
        card = writing_model_versions(self.sujet, {})[0]
        prompt_key = hashlib.sha256(self.sujet.prompt.encode()).hexdigest()[:16]
        spec = text_narration_spec(
            narration_group(self.sujet.pk, f"prompt-{prompt_key}-{card['key']}"),
            f"{self.sujet.prompt}\n\n{narration_text(card['content']['body'])}",
        )
        EO3Narration.objects.create(
            pk=spec.fingerprint, group=spec.group, voice_id=spec.voice_id,
            model_id=spec.model_id, audio=AUDIO, timing=TIMING,
        )
        FrenchNarration.objects.create(
            pk=spec.fingerprint, target_group=spec.group, text=spec.text,
            voice_id=spec.voice_id, model_id=spec.model_id, status="ready",
        )
        for kind in (AnnotationKind.HIGHLIGHT, AnnotationKind.NOTE):
            Annotation.objects.create(
                user=self.user, task=self.task, kind=kind,
                source_key=f"writing-sujet:{self.sujet.pk}:model-1",
                quote="Bonjour", start_offset=0, end_offset=7, body="Ma note.",
            )
        annotations = list(Annotation.objects.order_by("pk").values())
        recording = EO3Narration.objects.values().get(pk=spec.fingerprint)
        journal = FrenchNarration.objects.values().get(pk=spec.fingerprint)
        page = self.detail(self.sujet)
        self.assertEqual(page.context["prompt"], question)
        player = page.context["primary_version_card"]["audio"]
        self.assertFalse(player["ready"])
        self.assertNotContains(page, spec.fingerprint)
        self.assertEqual(self.playlist(self.sujet)["tracks"], [])
        original_url = reverse("study:ee2_audio", args=[
            self.sujet.pk, spec.group.rsplit("/", 1)[-1], spec.fingerprint,
        ])
        self.assertEqual(self.client.get(original_url).content, AUDIO)
        self.assertEqual(EO3Narration.objects.values().get(pk=spec.fingerprint), recording)
        self.assertEqual(FrenchNarration.objects.values().get(pk=spec.fingerprint), journal)
        self.assertEqual(list(Annotation.objects.order_by("pk").values()), annotations)
        provider.assert_not_called()
        self.assertEqual(self.prepare(player, confirm_cost=True).json()["error"], "pin_required")
        provider.assert_not_called()
        reply = self.prepare(player, confirm_cost=True, pin=AUDIO_PIN)
        self.assertEqual(reply.status_code, 200, reply.content)
        prepared = provider.call_args.args[0]
        self.assertEqual(prepared.text, f"{question}\n\n{narration_text(card['content']['body'])}")
        self.assertNotEqual(prepared.fingerprint, spec.fingerprint)
        self.assertIn(prepared.fingerprint, self.playlist(self.sujet)["tracks"][0]["audio_url"])
        self.assertEqual(self.client.get(original_url).content, AUDIO)
        self.assertEqual(list(Annotation.objects.order_by("pk").values()), annotations)
        provider.assert_called_once_with(prepared, timing=True)

    def test_prefix_only_alias_uses_the_same_clean_source_as_its_canonical(self):
        canonical = factories.make_writing_sujet(self.task, prompt="Racontez votre expérience.")
        alias = factories.make_writing_sujet(
            self.task, prompt="Analysez le sujet d'examen suivant : INFOS FAMILLES Racontez votre expérience.",
        )
        cards = writing_model_versions(canonical, {})
        clean = response_sources(canonical, canonical, cards, None, self.user.pk)
        self.assertEqual(response_sources(alias, canonical, cards, None, self.user.pk), clean)
        private = PersonalWritingResponse.objects.create(
            user=self.user, sujet=canonical, body="Mon expérience privée.",
        )
        sources = response_sources(alias, canonical, cards, private, self.user.pk)
        self.assertEqual(sources["personal"].owner_id, self.user.pk)
        self.assertEqual(sources["personal"].text, "Racontez votre expérience.\n\nMon expérience privée.")
        self.assertIsNone(sources["model-1"].owner_id)

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_confirmed_generation_reads_prompt_then_saved_response_and_reuses_the_download(self, provider):
        page = self.detail(self.sujet)
        player = page.context["primary_version_card"]["audio"]
        self.assertContains(page, "data-timed-response")
        self.assertContains(page, "data-eo3-read-prompt")
        self.assertEqual(self.prepare(player, pin=AUDIO_PIN).status_code, 400)
        self.assertEqual(self.prepare(player, confirm_cost=True).json()["error"], "pin_required")
        self.assertFalse(FrenchNarration.objects.exists())

        payload = {
            "confirm_cost": True, "pin": AUDIO_PIN, "voice_id": "  WritingVoice  ",
            "text": "Ne pas envoyer ce texte.",
        }
        ready = self.prepare(player, **payload)
        self.assertEqual(ready.status_code, 200, ready.content)
        self.assertIn("data-timed-download", ready.json()["html"])
        spec = provider.call_args.args[0]
        self.assertEqual(spec.voice_id, "WritingVoice")
        self.assertEqual(spec.text, f"{self.sujet.prompt}\n\nBonjour, l’équipe !\n\nVoici mon article.")
        cached = self.prepare(player, confirm_cost=True, voice_id="AnotherVoice")
        self.assertEqual(cached.status_code, 200, cached.content)
        self.assertEqual(cached.json()["html"], ready.json()["html"])
        provider.assert_called_once_with(spec, timing=True)
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, len(spec.text))

        self.client.force_login(self.other)
        with self.settings(
            ELEVENLABS_VOICE_ID="OtherVoice", ELEVENLABS_API_KEY="", ADMIN_PIN="",
            FRENCH_AUDIO_GENERATION_ENABLED=False, FRENCH_AUDIO_CHARACTER_BUDGET=0,
        ):
            player = self.detail(self.sujet).context["primary_version_card"]["audio"]
            self.assertTrue(player["ready"])
            self.assertFalse(player["stale"])
            self.assertEqual(self.client.get(player["url"]).content, AUDIO)
            self.assertEqual(self.client.head(player["url"])["Content-Type"], "audio/mpeg")
            partial = self.client.get(player["url"], HTTP_RANGE="bytes=0-9")
            self.assertEqual(partial.status_code, 206)
            self.assertEqual(partial.content, AUDIO[:10])

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_private_answer_and_edited_model_require_consent_and_stay_owner_only(self, provider):
        for kind in ("personal", "edited"):
            with self.subTest(kind=kind):
                sujet = factories.make_writing_sujet(self.task)
                body = "Voici ma réponse privée."
                if kind == "personal":
                    answer = PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body=body)
                    player = self.detail(sujet).context["personal_audio"]
                else:
                    answer = WritingResponseOverride.objects.create(
                        user=self.user, sujet=sujet, body=body,
                        version_key=model_version_keys(sujet.model_versions)[0],
                    )
                    player = self.detail(sujet).context["primary_version_card"]["audio"]
                provider.reset_mock()
                payload = {"confirm_cost": True, "pin": AUDIO_PIN, "voice_id": "PrivateVoice"}
                denied = self.prepare(player, **payload)
                self.assertEqual(denied.status_code, 403)
                self.assertIn("ElevenLabs", denied.json()["message"])
                provider.assert_not_called()
                ready = self.prepare(player, consent=True, **payload)
                self.assertEqual(ready.status_code, 200, ready.content)
                spec = provider.call_args.args[0]
                self.assertEqual(spec.text, f"{sujet.prompt}\n\n{body}")
                self.assertEqual(spec.voice_id, "PrivateVoice")
                provider.assert_called_once_with(spec, timing=True)
                self.assertEqual(FrenchNarration.objects.get(pk=spec.fingerprint).owner, self.user)

                answer.body = "Une nouvelle version personnelle."
                answer.save()
                page = self.detail(sujet)
                stale = page.context["personal_audio"] if kind == "personal" else page.context["primary_version_card"]["audio"]
                self.assertTrue(stale["stale"])
                self.assertFalse(stale["timing"])
                self.assertEqual(self.playlist(sujet)["tracks"][0]["audio_url"], stale["url"])
                self.assertEqual(self.client.get(stale["url"])["Cache-Control"], "private, no-store")
                self.client.force_login(self.other)
                self.assertEqual(self.client.get(stale["url"]).status_code, 404)
                self.assertEqual(self.playlist(sujet)["tracks"], [])
                self.assertEqual(self.prepare(
                    player, consent=True, **payload,
                ).status_code, 404)
                self.client.force_login(self.user)

    @patch("study.audio.french.synthesize")
    def test_refresh_reuses_superseded_voice_saved_during_preparation(self, provider):
        personal = PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body="Ma réponse.")
        player = self.detail(self.sujet).context["personal_audio"]
        source = response_sources(self.sujet, self.sujet, [], personal, self.user.pk)["personal"]
        spec = text_narration_spec(source.group, source.text, source.owner_id, voice_id="EarlierVoice")

        def finish_other_preparation(request, pin):
            EO3Narration.objects.create(
                pk=spec.fingerprint, group=spec.group, voice_id=spec.voice_id,
                model_id=spec.model_id, audio=AUDIO, timing=TIMING,
            )
            FrenchNarration.objects.create(
                pk=spec.fingerprint, target_group=spec.group, text=spec.text, owner=self.user,
                voice_id=spec.voice_id, model_id=spec.model_id, status="superseded",
            )

        with patch("study.views.audio.authorize_audio_generation", side_effect=finish_other_preparation):
            ready = self.prepare(
                player, confirm_cost=True, refresh=True, consent=True, pin=AUDIO_PIN, voice_id=spec.voice_id,
            )
        self.assertEqual(ready.status_code, 200, ready.content)
        url = reverse("study:ee2_audio", args=[self.sujet.pk, source.group.rsplit("/", 1)[-1], spec.fingerprint])
        self.assertIn(f'src="{url}"', ready.json()["html"])
        self.assertEqual(self.client.get(url).content, AUDIO)
        self.assertEqual(FrenchNarration.objects.get(pk=spec.fingerprint).status, "superseded")
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    @patch("study.audio.french.synthesize")
    def test_saved_series_matches_subject_order_skips_orphans_and_reuses_equivalents(self, provider):
        theme = {"category": "artistes-personnalites", "category_label": "Artistes & personnalités"}
        canonical = factories.make_writing_sujet(self.task, slug="avril-combinaison-4", order=1, **theme)
        alias = factories.make_writing_sujet(
            self.task, slug="aout-combinaison-13", prompt=canonical.prompt, order=2, versions=(), **theme,
        )
        skipped = factories.make_writing_sujet(self.task, order=3, **theme)
        last = factories.make_writing_sujet(self.task, order=4, **theme)
        shared = saved_writing_take(canonical)
        saved_writing_take(last)
        orphan = saved_writing_take(skipped, tracked=False)
        orphan_url = reverse("study:ee2_audio", args=[skipped.pk, orphan.group.rsplit("/", 1)[-1], orphan.fingerprint])
        self.assertEqual(self.client.get(orphan_url).status_code, 404)
        # A private journal cannot grant access to a public response slot.
        FrenchNarration.objects.create(
            pk=orphan.fingerprint, target_group=orphan.group, text=orphan.text, owner=self.user,
            voice_id=orphan.voice_id, model_id=orphan.model_id, status="ready",
        )
        self.assertEqual(self.client.get(orphan_url).status_code, 404)
        self.assertFalse(self.detail(skipped).context["primary_version_card"]["audio"]["ready"])
        self.assertIn(shared.fingerprint, self.detail(alias).context["primary_version_card"]["audio"]["url"])
        for deduplicate, positions in (("1", [1, 3]), ("0", [1, 2, 4])):
            with self.subTest(deduplicate=deduplicate):
                detail = self.detail(canonical, deduplicate=deduplicate)
                series = self.playlist(canonical, deduplicate=deduplicate)
                self.assertEqual(series["total_subjects"], detail.context["total"])
                self.assertEqual([track["position"] for track in series["tracks"]], positions)
                self.assertEqual(
                    [track["source_url"] for track in series["tracks"]],
                    [detail.context["sujet_choices"][position - 1]["url"] for position in positions],
                )
                if deduplicate == "0":
                    self.assertEqual(series["tracks"][0]["audio_url"], series["tracks"][1]["audio_url"])
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    @patch("study.audio.french.synthesize", return_value=(AUDIO, TIMING))
    def test_distinct_equivalent_prompt_uses_its_own_take_of_the_canonical_response(self, provider):
        canonical = factories.make_writing_sujet(self.task, slug="avril-combinaison-4", order=1)
        alias = factories.make_writing_sujet(
            self.task, slug="aout-combinaison-13", prompt="Un autre énoncé.\nDonnez votre avis.", order=2, versions=(),
        )
        shared = saved_writing_take(canonical)
        player = self.detail(alias).context["primary_version_card"]["audio"]
        self.assertFalse(player["ready"])
        self.assertEqual(self.playlist(alias, deduplicate="0")["tracks"], [])
        self.assertEqual(self.prepare(player, confirm_cost=True, pin=AUDIO_PIN).status_code, 200)
        generated = provider.call_args.args[0]
        self.assertEqual(generated.text, f"Un autre énoncé. Donnez votre avis.\n\n{canonical.model_versions[0]['body']}")
        provider.assert_called_once_with(generated, timing=True)
        tracks = self.playlist(canonical, deduplicate="0")["tracks"]
        self.assertEqual([track["position"] for track in tracks], [1, 2])
        self.assertIn(shared.fingerprint, tracks[0]["audio_url"])
        self.assertIn(generated.fingerprint, tracks[1]["audio_url"])

    @patch("study.audio.french.synthesize")
    def test_answer_only_and_changed_prompt_takes_are_not_selected_but_remain_downloadable(self, provider):
        old = saved_writing_take(self.sujet, response_only=True)
        self.assertFalse(self.detail(self.sujet).context["primary_version_card"]["audio"]["ready"])
        self.assertEqual(self.playlist(self.sujet)["tracks"], [])

        full = saved_writing_take(self.sujet)
        self.assertIn(full.fingerprint, self.detail(self.sujet).context["primary_version_card"]["audio"]["url"])
        self.sujet.prompt = "Une nouvelle consigne."
        self.sujet.save(update_fields=["prompt"])
        self.assertFalse(self.detail(self.sujet).context["primary_version_card"]["audio"]["ready"])
        self.assertEqual(self.playlist(self.sujet)["tracks"], [])
        for take in (old, full):
            url = reverse("study:ee2_audio", args=[self.sujet.pk, take.group.rsplit("/", 1)[-1], take.fingerprint])
            self.assertEqual(self.client.get(url).content, AUDIO)
        provider.assert_not_called()

    @patch("study.audio.french.synthesize")
    def test_adopting_a_model_reuses_private_takes_without_changing_original_downloads(self, provider):
        for kind in ("personal", "edited"):
            with self.subTest(kind=kind):
                sujet = factories.make_writing_sujet(self.task)
                body = "Voici la réponse désormais publiée."
                original_models = sujet.model_versions
                if kind == "personal":
                    answer = PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body=body)
                    source = response_sources(sujet, sujet, [], answer, self.user.pk)["personal"]
                else:
                    old_key = model_version_keys(original_models)[0]
                    answer = WritingResponseOverride.objects.create(
                        user=self.user, sujet=sujet, body=body, version_key=old_key,
                    )
                    cards = writing_model_versions(sujet, {old_key: answer})
                    source = response_sources(sujet, sujet, cards, None, self.user.pk)["model-1"]
                spec = text_narration_spec(source.group, source.text, self.user.pk, voice_id="SavedVoice")
                EO3Narration.objects.create(
                    pk=spec.fingerprint, group=spec.group, voice_id=spec.voice_id,
                    model_id=spec.model_id, audio=AUDIO, timing=TIMING,
                )
                FrenchNarration.objects.create(
                    pk=spec.fingerprint, target_group=spec.group, text=spec.text, owner=self.user,
                    voice_id=spec.voice_id, model_id=spec.model_id, status="ready",
                )
                old_url = reverse("study:ee2_audio", args=[
                    sujet.pk, source.group.rsplit("/", 1)[-1], spec.fingerprint,
                ])
                original_recording = EO3Narration.objects.values().get(pk=spec.fingerprint)
                original_journal = FrenchNarration.objects.values().get(pk=spec.fingerprint)
                sujet.versions = [{"body": body, "origin": "practice"}]
                sujet.save(update_fields=["versions"])
                if kind == "edited":
                    answer.version_key = model_version_keys(sujet.model_versions)[0]
                    answer.save(update_fields=["version_key"])

                preview = preview_ee2_adoption(self.user)
                self.assertEqual(preview["recordings"], 1)
                adopt_ee2_defaults(self.user, preview["snapshot"])
                self.assertEqual(EO3Narration.objects.values().get(pk=spec.fingerprint), original_recording)
                self.assertEqual(FrenchNarration.objects.values().get(pk=spec.fingerprint), original_journal)
                self.assertEqual(self.client.get(old_url).content, AUDIO)
                self.assertNotContains(self.detail(sujet), "Version personnelle")

                self.client.force_login(self.other)
                page = self.detail(sujet)
                player = page.context["primary_version_card"]["audio"]
                self.assertTrue(player["ready"])
                self.assertFalse(player["private"])
                self.assertFalse(player["stale"])
                self.assertEqual(self.client.get(player["url"]).content, AUDIO)
                self.assertEqual(EO3Narration.objects.get(
                    pk=player["url"].rstrip("/").rsplit("/", 1)[-1],
                ).timing, TIMING)
                self.assertEqual(self.playlist(sujet)["tracks"][0]["audio_url"], player["url"])
                self.assertEqual(self.client.get(old_url).status_code, 404)
                self.client.force_login(self.user)
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    @patch("study.audio.french.synthesize")
    def test_adoption_does_not_publish_another_users_or_an_earlier_answers_recording(self, provider):
        body = self.sujet.model_versions[0]["body"]
        PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=body)
        for owner, text in ((self.other, body), (self.user, "Une ancienne réponse privée.")):
            personal = PersonalWritingResponse(user=owner, sujet=self.sujet, body=text)
            source = response_sources(self.sujet, self.sujet, [], personal, owner.pk)["personal"]
            spec = text_narration_spec(source.group, source.text, owner.pk)
            EO3Narration.objects.create(
                pk=spec.fingerprint, group=spec.group, voice_id=spec.voice_id,
                model_id=spec.model_id, audio=AUDIO, timing=TIMING,
            )
            FrenchNarration.objects.create(
                pk=spec.fingerprint, target_group=spec.group, text=spec.text, owner=owner,
                voice_id=spec.voice_id, model_id=spec.model_id, status="ready",
            )
        before = list(EO3Narration.objects.order_by("pk").values())
        preview = preview_ee2_adoption(self.user)
        self.assertEqual(preview["recordings"], 0)
        adopt_ee2_defaults(self.user, preview["snapshot"])
        self.assertEqual(list(EO3Narration.objects.order_by("pk").values()), before)
        self.assertFalse(FrenchNarration.objects.filter(owner__isnull=True).exists())
        self.assertFalse(self.detail(self.sujet).context["primary_version_card"]["audio"]["ready"])
        provider.assert_not_called()


@override_settings(**ON_DEMAND_SETTINGS, FRENCH_AUDIO_ENABLED=True)
class SavedFrenchAudioTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("saved-french-reader")
        self.client.force_login(self.user)
        self.text = "Un texte français déjà enregistré."
        self.spec = speech_spec(self.text)
        self.recording = FrenchNarration.objects.create(
            pk=self.spec.fingerprint, text=self.text, voice_id=self.spec.voice_id,
            model_id=self.spec.model_id, status="ready", audio=AUDIO,
        )

    @patch("study.audio.french.synthesize")
    def test_voice_change_reuses_owned_scope_without_pin_queue_or_spend(self, provider):
        source = {"grant": source_grant(self.text, self.user.pk, private=False)}
        with self.settings(ELEVENLABS_VOICE_ID="NewVoice", ADMIN_PIN=""):
            reply = self.client.post(reverse("study:french_audio_resolve"), {
                "sources": [source], "prepare": True, "confirm_cost": True,
            }, content_type="application/json")
            self.assertEqual(reply.status_code, 200, reply.content)
            self.assertEqual(reply.json()["state"], "ready")
            self.assertIn(self.recording.pk, reply.json()["url"])
            self.assertEqual(self.client.get(reply.json()["url"]).content, AUDIO)
            self.assertEqual(enqueue(speech_spec(self.text), self.user.pk, None).pk, self.recording.pk)
        self.assertFalse(FrenchNarrationBudget.objects.exists())
        provider.assert_not_called()

    @patch("study.audio.french.synthesize")
    def test_pending_duplicate_does_not_spend_after_another_voice_is_already_saved(self, provider):
        with self.settings(ELEVENLABS_VOICE_ID="NewVoice"):
            current = speech_spec(self.text)
            pending = FrenchNarration.objects.create(
                pk=current.fingerprint, text=self.text, voice_id=current.voice_id,
                model_id=current.model_id, requested_by=self.user,
            )
            self.assertFalse(generate_prepared(pending.pk))
        self.assertEqual(FrenchNarrationBudget.objects.get().reserved_characters, 0)
        provider.assert_not_called()
