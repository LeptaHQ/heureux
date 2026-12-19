"""Prepare the published CO script and play the best saved take for each question."""

import hashlib
import json

from django.conf import settings
from django.contrib.postgres.expressions import ArraySubquery
from django.core.cache import cache
from django.db import connections
from django.db.models import Case, F, Func, JSONField, OuterRef, Prefetch, TextField, Value, When, prefetch_related_objects
from django.db.models.functions import Cast, JSONArray, MD5
from django.urls import reverse

from study.audio.heureux_voices import LISTENING_VOICES
from study.audio.pins import generation_authorization_available
from study.expression.eo.tache_3.audio import (
    MAX_AUDIO_BYTES, MAX_DIALOGUE_CHARACTERS, NarrationSpec, OUTPUT_FORMAT, SavedNarration,
    on_demand_enabled, saved_recordings,
)
from study.models import ComprehensionChoice, ComprehensionMode, ComprehensionQuestion


PREFIX = "co/"
MODEL_ID = "eleven_v3"
END_PAUSE_FRAMES = round(2 * 44100 / 1152)  # Two seconds of MPEG-1 Layer III audio.
SCRIPT_FIELDS = ("turns", "prompt_voice_role", "spoken_choices", "spoken_choices_voice_role")


def published_questions():
    return ComprehensionQuestion.objects.filter(
        is_active=True, test__mode=ComprehensionMode.ORALE, test__is_active=True, test__is_published=True,
    ).only("test_id", "number", "content_key", "passage_fr", "prompt_fr", "listening")


def script_rows(questions):
    """Batch audio lookups don't need the bilingual notes, vocabulary or illustrations."""
    return questions.only("test_id", "is_active", "number", "content_key", "passage_fr", "prompt_fr").annotate(
        **{key: F(f"listening__{key}") for key in SCRIPT_FIELDS},
    )


def _script(question):
    if hasattr(question, "turns"):
        return {key: getattr(question, key) for key in SCRIPT_FIELDS if getattr(question, key) is not None}
    return question.listening


def _prefetch_spoken_choices(questions):
    prefetch_related_objects(
        [question for question in questions if _script(question).get("spoken_choices")],
        Prefetch(
            "choices",
            queryset=ComprehensionChoice.objects.filter(is_active=True).only("question_id", "letter", "text_fr"),
        ),
    )


def question_spec(question, snapshot=None):
    listening = _script(question)
    turns = listening.get("turns", [])
    if question.passage_fr != "\n\n".join(turn["text"] for turn in turns):
        return None
    parts = [(turn.get("voice_role"), turn["text"]) for turn in turns]
    if question.prompt_fr:
        parts.append((listening.get("prompt_voice_role"), question.prompt_fr))
    replies = []
    if listening.get("spoken_choices"):
        if hasattr(question, "script_replies"):
            replies = [(letter, text) for letter, text in question.script_replies]
        else:
            _prefetch_spoken_choices([question])
            replies = [(choice.letter, choice.text_fr) for choice in question.choices.all()]
        if [letter for letter, _ in replies] != list("ABCD"):
            return None
        parts.extend((listening.get("spoken_choices_voice_role"), f"{letter}. {text}") for letter, text in replies)
    if not parts or any(role not in LISTENING_VOICES for role, _ in parts):
        return None

    # Only the published script can be prepared. Older attempts can still play saved takes.
    if snapshot is not None:
        saved = snapshot.get("listening", {})
        if (
            snapshot.get("content_key") != question.content_key
            or snapshot["passage_fr"] != question.passage_fr or snapshot["prompt_fr"] != question.prompt_fr
            or [(t["speaker"], t["text"]) for t in saved.get("turns", [])]
            != [(t["speaker"], t["text"]) for t in turns]
            or bool(saved.get("spoken_choices")) != bool(replies)
            or (replies and replies != [(c["letter"], c["text_fr"]) for c in snapshot["choices"]])
        ):
            return None

    group = PREFIX + question.content_key
    dialogue = tuple((LISTENING_VOICES[role], text) for role, text in parts)
    text = "".join(part for _, part in dialogue)
    if len(text) > MAX_DIALOGUE_CHARACTERS:
        return None
    identity = [group, MODEL_ID, "fr", OUTPUT_FORMAT, dialogue]
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    cast = "-".join(dict.fromkeys(voice for voice, _ in dialogue))
    return NarrationSpec(group, text, cast, MODEL_ID, fingerprint, dialogue)


def recordings(groups, *, with_timing=False):
    takes = saved_recordings(groups, with_timing=with_timing).filter(
        saved_text__isnull=False, saved_owner_id__isnull=True,
    )
    if with_timing and connections[takes.db].vendor == "postgresql":
        # The listening player uses the start time, not each word and end time.
        takes = takes.defer("timing").annotate(word_starts=Func(
            "timing", Value("$[*][*][1]"), function="jsonb_path_query_array", output_field=JSONField(),
        ))
    return takes


def _with_end_pause(audio):
    """Append silence to the playback copy without re-encoding the speech."""
    start = 0
    if audio.startswith(b"ID3"):
        # The four seven-bit ID3v2 size bytes exclude the ten-byte header.
        for digit in audio[6:10]:
            start = (start << 7) | digit
        start += 10

    # Only pad ElevenLabs' mp3_44100_64 format. A padded frame is 209 bytes;
    # zero side information and data encode silence in the original channel mode.
    header = audio[start:start + 4]
    if len(audio) < start + 208 or header[:2] != b"\xff\xfb" or header[2] & 0xFC != 0x50:
        return audio
    mode = header[3] & 0xC0
    frame = bytes((0xFF, 0xFB, 0x52, mode)).ljust(209, b"\0")
    pause = frame * END_PAUSE_FRAMES
    if len(audio) + len(pause) > MAX_AUDIO_BYTES:
        return audio

    # WebKit trusts the frame and byte counts after the mono/stereo side information.
    tag = start + 4 + (17 if mode == 0xC0 else 32)
    if audio[tag:tag + 4] not in (b"Xing", b"Info"):
        return audio + pause
    result = bytearray(audio)
    offset = tag + 8
    for flag, extra in ((1, END_PAUSE_FRAMES), (2, len(pause))):
        if audio[tag + 7] & flag:
            count = int.from_bytes(audio[offset:offset + 4], "big")
            if count > len(audio):
                return audio
            result[offset:offset + 4] = (count + extra).to_bytes(4, "big")
            offset += 4
    result.extend(pause)
    return bytes(result)


def recorded_audio(content_key, fingerprint):
    audio = recordings([PREFIX + content_key]).filter(pk=fingerprint).values_list("audio", flat=True).first()
    return _with_end_pause(bytes(audio)) if audio else None


def _saved_take(question, snapshot, spec, takes, *, current_only):
    if not takes:
        return None
    if spec:
        for take in takes:
            if take.pk == spec.fingerprint:
                return SavedNarration(take, True)
        if current_only:
            return None

    if snapshot is not None:
        listening = snapshot.get("listening", {})
        prompt = snapshot["prompt_fr"]
        choices = ((choice["letter"], choice["text_fr"]) for choice in snapshot["choices"])
    else:
        listening = _script(question)
        prompt = question.prompt_fr
        spoken = question.choices.all() if listening.get("spoken_choices") else ()
        choices = ((choice.letter, choice.text_fr) for choice in spoken)
    replies = "".join(f"{letter}. {text}" for letter, text in choices) if listening.get("spoken_choices") else ""
    text = "".join(turn["text"] for turn in listening.get("turns", [])) + prompt + replies

    # Newest first, but prefer the displayed words and never read different A–D options.
    previous = None
    for take in takes:
        if take.saved_text == text:
            return SavedNarration(take, True)
        if previous is None and (not replies or take.saved_text.endswith(replies)):
            previous = take
    return SavedNarration(previous, False) if previous else None


def can_prepare(user):
    return settings.FRENCH_AUDIO_ENABLED and on_demand_enabled() and generation_authorization_available(user)


def _recording_state(expected, questions):
    if not expected:
        return None
    saved = recordings([group for group, _ in expected]).filter(pk__in=[pk for _, pk in expected]).order_by()
    if not expected.issubset(saved.values_list("group", "pk")):
        return "download"
    return "ready" if len(expected) == sum(q.is_active for q in questions) else None


def _script_revision(questions):
    return MODEL_ID, OUTPUT_FORMAT, LISTENING_VOICES, tuple(q.script_revision for q in questions if q.is_active)


def preparation_index(rows, test_id):
    """Cache only the published script identities, never availability or learner data."""
    postgres = connections[rows.db].vendor == "postgresql"
    if postgres:
        key = f"co:script-index:{test_id}"
        choices = ComprehensionChoice.objects.filter(
            question_id=OuterRef("pk"), is_active=True,
        ).order_by("letter").values(reply=JSONArray("letter", "text_fr"))
        replies = Case(When(listening__spoken_choices=True, then=ArraySubquery(choices)))
        # Check actual script inputs, including direct edits outside imports.
        # On a miss read the script and its revision in the same statement.
        script = JSONArray(
            "content_key", "passage_fr", "prompt_fr", *(f"listening__{field}" for field in SCRIPT_FIELDS), replies,
        )
        rows = rows.annotate(script_revision=MD5(Cast(script, TextField())))
        cached = cache.get(key)
        if cached is not None:
            questions = list(rows.only("test_id", "number", "is_active"))
            if cached[0] == _script_revision(questions):
                return questions, _recording_state(cached[1], questions)
        rows = rows.annotate(script_replies=replies)

    questions = list(script_rows(rows))
    active = [q for q in questions if q.is_active]
    if not postgres:
        _prefetch_spoken_choices(active)
    expected = {(spec.group, spec.fingerprint) for q in active if (spec := question_spec(q))}
    if postgres:
        cache.set(key, (_script_revision(questions), expected), timeout=3600)
    return questions, _recording_state(expected, questions)


def players(questions, snapshots=None, *, user=None, for_download=False, with_timing=True):
    if not settings.FRENCH_AUDIO_ENABLED:
        return {}
    questions = list(questions)
    _prefetch_spoken_choices(questions)
    groups = [PREFIX + question.content_key for question in questions]
    versions = {}
    with_timing = with_timing and not for_download
    for take in recordings(groups, with_timing=with_timing):
        versions.setdefault(take.group, []).append(take)
    allow_preparation = can_prepare(user)
    current_only = for_download and allow_preparation
    result = {}
    for question in questions:
        pk = question.pk
        snapshot = snapshots[pk] if snapshots else None
        if snapshot is not None and snapshot.get("content_key") != question.content_key:
            continue
        spec = question_spec(question, snapshot)
        takes = versions.get(PREFIX + question.content_key, ())
        saved = _saved_take(question, snapshot, spec, takes, current_only=current_only)
        if saved:
            # Omit mismatched offsets so the player estimates timing from the displayed words.
            recording = saved.recording
            starts = []
            if with_timing and saved.matches_text:
                starts = getattr(recording, "word_starts", None)
                if starts is None:
                    starts = [word[1] for turn in recording.timing for word in turn]
            result[pk] = {
                "ready": True, "fingerprint": recording.pk, "stale": not saved.matches_text,
                "url": reverse("study:co_audio", args=[pk, recording.pk]),
                "word_starts": json.dumps(starts, separators=(",", ":")) if starts else "",
            }
        elif spec and allow_preparation:
            result[pk] = {
                "prepare_url": reverse("study:co_audio_prepare", args=[pk, spec.fingerprint]),
                "characters": len(spec.text),
                **({"stale": True} if takes else {}),
            }
    return result


def snapshot_players(questions, *, user=None, with_timing=True):
    snapshots = {question["id"]: question for question in questions}
    return players(
        script_rows(published_questions().filter(pk__in=snapshots)).order_by(),
        snapshots, user=user, with_timing=with_timing,
    )
