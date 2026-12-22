"""Timed narration of a writing prompt followed by a public or private answer."""

import hashlib
import json
import re
from html import unescape

from django.conf import settings
from django.urls import reverse
from django.utils.html import strip_tags

from study.audio.french import EE2_NARRATION_PREFIX, EE3_NARRATION_PREFIX, normalize_text
from study.catalogue.loader import ee_tache_three_answer_text
from study.expression.ee.prompts import display_writing_prompt
from study.expression.eo.tache_3.audio import (
    NarrationError, NarrationSource, on_demand_enabled,
    saved_narrations, text_narration_spec,
)
from study.templatetags.study_markdown import render_markdown_prose


def narration_group(sujet_id, track, *, tache=2):
    prefix = EE3_NARRATION_PREFIX if tache == 3 else EE2_NARRATION_PREFIX
    return f"{prefix}{sujet_id}/{track}"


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


def _source(sujet_id, prompt, track, body, owner=None, *, tache=2):
    prompt_key = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    group = narration_group(sujet_id, f"prompt-{prompt_key}-{track}", tache=tache)
    return NarrationSource(group, f"{prompt}\n\n{body}", owner)


def tache_three_source(prompt, content, user_id):
    # Equivalent publications can have different titles and syntheses.
    answer = ee_tache_three_answer_text(content.reformulation, content.position, content.position_claire)
    return _source(
        prompt.pk, normalize_text(prompt.text), "personal" if content.is_personal else "model",
        answer, user_id if content.is_personal else None, tache=3,
    )


def response_sources(sujet, canonical, cards, personal, user_id):
    prompt = normalize_text(display_writing_prompt(sujet.prompt))
    sujet_id = canonical.pk if prompt == normalize_text(display_writing_prompt(canonical.prompt)) else sujet.pk
    sources = {}
    if personal is not None and (text := narration_text(personal.body)):
        sources["personal"] = _source(sujet_id, prompt, "personal", text, user_id)
    for card in cards:
        if not (text := narration_text(card["content"]["body"])):
            continue
        sources[card["copy_key"]] = _source(sujet_id, prompt, card["key"], text)
    return sources


def _audio_url(source, fingerprint, *, prepare=False):
    _, task, sujet_id, track = source.group.split("/")
    name = "ee3_audio" if task == "tache-3" else "ee2_audio"
    if prepare:
        name += "_prepare"
    return reverse(f"study:{name}", args=[sujet_id, track, fingerprint])


def recording_url(source, fingerprint):
    return _audio_url(source, fingerprint)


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
                prepare_url = _audio_url(source, spec.fingerprint, prepare=True)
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
            task = "ee3" if source.group.startswith(EE3_NARRATION_PREFIX) else "ee2"
            player.update(
                stale=not existing.matches_text,
                timing=json.dumps(timing, ensure_ascii=False, separators=(",", ":")) if timing else "",
                url=recording_url(source, recording.pk),
                download_name=f"heureux-{task}-{recording.pk[:12]}.mp3",
                refresh_url=prepare_url,
            )
        players[key] = player
    return players
