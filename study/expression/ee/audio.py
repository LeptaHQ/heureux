"""Timed narration of EE2's displayed response versions."""

import hashlib
import json
import re
from html import unescape

from django.conf import settings
from django.db.models import Q
from django.urls import reverse
from django.utils.html import strip_tags

from study.audio.french import EE2_NARRATION_PREFIX, normalize_text
from study.expression.ee.prompts import display_writing_prompt
from study.expression.eo.tache_3.audio import (
    NarrationError, NarrationSource, narration_fingerprint, on_demand_enabled,
    saved_narrations, text_narration_spec,
)
from study.models import EO3Narration, FrenchNarration
from study.templatetags.study_markdown import render_markdown_prose


def narration_group(sujet_id, track):
    return f"{EE2_NARRATION_PREFIX}{sujet_id}/{track}"


def private_track(track):
    if track.startswith("prompt-"):
        track = track.split("-", 2)[-1]
    return track == "personal" or track.startswith("copy-")


def narration_text(body):
    html = render_markdown_prose(body)
    html = re.sub(r"<br\s*/?>|</t[dh]>", " ", html)
    html = re.sub(r"</(?:p|li|h[1-6]|tr|blockquote)>", "\n\n", html)
    text = unescape(strip_tags(html))
    return "\n\n".join(filter(None, (normalize_text(block) for block in text.split("\n\n"))))


def response_sources(sujet, canonical, cards, personal, user_id):
    prompt = normalize_text(display_writing_prompt(sujet.prompt))
    sujet_id = canonical.pk if prompt == normalize_text(display_writing_prompt(canonical.prompt)) else sujet.pk
    prompt_key = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]

    def source(track, body, owner=None):
        return NarrationSource(narration_group(sujet_id, f"prompt-{prompt_key}-{track}"), f"{prompt}\n\n{body}", owner)

    sources = {}
    if personal is not None and (text := narration_text(personal.body)):
        sources["personal"] = source("personal", text, user_id)
    for card in cards:
        if not (text := narration_text(card["content"]["body"])):
            continue
        private = card["content"].get("origin") == "personal"
        track = f"copy-{card['key']}" if private else card["key"]
        sources[card["copy_key"]] = source(track, text, user_id if private else None)
    return sources


def _audio_args(source, fingerprint):
    sujet_id, track = source.group.removeprefix(EE2_NARRATION_PREFIX).split("/")
    return sujet_id, track, fingerprint


def recording_url(source, fingerprint):
    return reverse("study:ee2_audio", args=_audio_args(source, fingerprint))


def model_audio_publications(user, sujets, adopted_ids, *, lock=False):
    """Find only this learner's exact takes of the models being adopted."""
    from study.catalogue.loader import ee_writing_canonical_slug_by_slug
    from study.expression.ee.responses import writing_model_versions

    canonical_slugs = ee_writing_canonical_slug_by_slug(2)
    by_slug = {sujet.slug: sujet for sujet in sujets}
    sources = {}
    for sujet in sujets:
        canonical = by_slug.get(canonical_slugs.get(sujet.slug, sujet.slug))
        if canonical is None or canonical.pk not in adopted_ids or not sujet.is_active:
            continue
        cards = writing_model_versions(canonical, {})[:1]
        for source in response_sources(sujet, canonical, cards, None, None).values():
            sujet_id = _audio_args(source, "")[0]
            sources[(sujet_id, source.text)] = source
    if not sources:
        return []
    groups = Q()
    for sujet_id in {sujet_id for sujet_id, _ in sources}:
        groups |= Q(target_group__startswith=f"{EE2_NARRATION_PREFIX}{sujet_id}/")
    journals = FrenchNarration.objects.filter(
        groups, owner=user, status__in=("ready", "superseded"),
    ).defer("audio").order_by("pk")
    if lock:
        journals = journals.select_for_update(of=("self",))
    publications = []
    for journal in journals:
        sujet_id, track = journal.target_group.removeprefix(EE2_NARRATION_PREFIX).split("/", 1)
        source = sources.get((sujet_id, journal.text))
        if source is None or not private_track(track):
            continue
        expected = narration_fingerprint(
            journal.target_group, journal.text, user.pk, journal.voice_id, journal.model_id,
        )
        if journal.pk == expected and EO3Narration.objects.filter(
            pk=journal.pk, group=journal.target_group,
            voice_id=journal.voice_id, model_id=journal.model_id,
        ).exclude(audio=b"").exists():
            publications.append((journal.pk, source))
    return publications


def publish_model_audio(user, publications):
    """Copy verified takes to shared identities; preserve original download URLs."""
    for fingerprint, source in publications:
        journal = FrenchNarration.objects.get(pk=fingerprint, owner=user)
        recording = EO3Narration.objects.get(pk=fingerprint)
        shared_key = narration_fingerprint(
            source.group, source.text, None, recording.voice_id, recording.model_id,
        )
        shared, _ = EO3Narration.objects.get_or_create(
            pk=shared_key,
            defaults={
                "group": source.group, "voice_id": recording.voice_id,
                "model_id": recording.model_id, "audio": recording.audio,
                "timing": recording.timing, "created_at": recording.created_at,
            },
        )
        public, _ = FrenchNarration.objects.get_or_create(
            pk=shared_key,
            defaults={
                "target_group": source.group, "text": source.text,
                "voice_id": recording.voice_id, "model_id": recording.model_id,
                "owner": None, "requested_by": user, "status": "ready",
                "created_at": journal.created_at,
            },
        )
        if (
            shared.group != source.group or not shared.audio
            or public.owner_id is not None or public.text != source.text
            or public.target_group != source.group or public.status not in ("ready", "superseded")
            or (public.voice_id, public.model_id) != (shared.voice_id, shared.model_id)
        ):
            raise NarrationError("The shared recording conflicts with an existing take.")


def response_players(sources, *, voice_id=None):
    if not settings.FRENCH_AUDIO_ENABLED or not sources:
        return {}
    saved = saved_narrations(sources.values(), require_journal=True, with_timing=True, voice_id=voice_id)
    can_prepare = on_demand_enabled()
    players = {}
    for key, source in sources.items():
        existing = saved.get(source)
        prepare_url = ""
        if can_prepare:
            try:
                spec = text_narration_spec(source.group, source.text, source.owner_id)
            except NarrationError:
                pass
            else:
                prepare_url = reverse("study:ee2_audio_prepare", args=_audio_args(source, spec.fingerprint))
        if existing is None and not prepare_url:
            continue
        player = {
            "writing": True,
            "private": source.owner_id is not None,
            "ready": existing is not None,
            "characters": len(source.text),
        }
        if existing is None:
            player.update(on_demand=True, prepare_url=prepare_url)
        else:
            recording = existing.recording
            timing = recording.timing if existing.matches_text else []
            player.update(
                stale=not existing.matches_text,
                timing=json.dumps(timing, ensure_ascii=False, separators=(",", ":")) if timing else "",
                url=recording_url(source, recording.pk),
                download_name=f"heureux-ee2-{recording.pk[:12]}.mp3",
                refresh_url=prepare_url,
            )
        players[key] = player
    return players
