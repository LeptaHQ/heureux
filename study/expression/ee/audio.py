"""Timed narration of EE2's displayed response versions."""

import hashlib
import json
import re
from html import unescape

from django.conf import settings
from django.urls import reverse
from django.utils.html import strip_tags

from study.audio.french import EE2_NARRATION_PREFIX, normalize_text
from study.expression.eo.tache_3.audio import (
    NarrationError, NarrationSource, on_demand_enabled, saved_narrations, text_narration_spec,
)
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
    prompt = normalize_text(sujet.prompt)
    sujet_id = canonical.pk if prompt == normalize_text(canonical.prompt) else sujet.pk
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


def response_players(sources):
    if not settings.FRENCH_AUDIO_ENABLED or not sources:
        return {}
    saved = saved_narrations(sources.values(), require_journal=True, with_timing=True)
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
                if existing is None or spec.fingerprint != existing.recording.pk:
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
