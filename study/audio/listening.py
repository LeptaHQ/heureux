"""One published French question, one cast, one cached recording."""

import hashlib
import json

from django.conf import settings
from django.db.models import Prefetch
from django.urls import reverse

from study.audio.heureux_voices import LISTENING_VOICES
from study.audio.pins import generation_authorization_available
from study.expression.eo.tache_3.audio import (
    MAX_AUDIO_BYTES, MAX_DIALOGUE_CHARACTERS, NarrationSpec, OUTPUT_FORMAT, on_demand_enabled, saved_recordings,
)
from study.models import ComprehensionChoice, ComprehensionMode, ComprehensionQuestion


PREFIX = "co/"
END_PAUSE_FRAMES = round(2 * 44100 / 1152)  # Two seconds of MPEG-1 Layer III audio.


def published_questions():
    return ComprehensionQuestion.objects.filter(
        is_active=True, test__mode=ComprehensionMode.ORALE, test__is_active=True, test__is_published=True,
    ).prefetch_related(Prefetch("choices", queryset=ComprehensionChoice.objects.filter(is_active=True)))


def question_spec(question, snapshot=None):
    listening = question.listening
    turns = listening.get("turns", [])
    if question.passage_fr != "\n\n".join(turn["text"] for turn in turns):
        return None
    parts = [(turn.get("voice_role"), turn["text"]) for turn in turns]
    if question.prompt_fr:
        parts.append((listening.get("prompt_voice_role"), question.prompt_fr))
    replies = []
    if listening.get("spoken_choices"):
        replies = [(choice.letter, choice.text_fr) for choice in question.choices.all()]
        if [letter for letter, _ in replies] != list("ABCD"):
            return None
        parts.extend((listening.get("spoken_choices_voice_role"), f"{letter}. {text}") for letter, text in replies)
    if not parts or any(role not in LISTENING_VOICES for role, _ in parts):
        return None

    # Attempts pinned before casting can borrow today's voices, never today's changed script.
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
    model = "eleven_v3"
    identity = [group, model, "fr", OUTPUT_FORMAT, dialogue]
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    cast = "-".join(dict.fromkeys(voice for voice, _ in dialogue))
    return NarrationSpec(group, text, cast, model, fingerprint, dialogue)


def recordings(groups):
    return saved_recordings(groups).filter(saved_text__isnull=False, saved_owner_id__isnull=True)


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


def _recording_plan(questions, snapshots=None):
    specs = {}
    for question in questions:
        spec = question_spec(question, snapshots[question.pk] if snapshots else None)
        if spec:
            specs[question.pk] = spec
    return specs, recordings([spec.group for spec in specs.values()])


def _can_prepare(user):
    return on_demand_enabled() and generation_authorization_available(user)


def test_needs_preparation(test, user):
    if not settings.FRENCH_AUDIO_ENABLED or not _can_prepare(user):
        return False
    # A short practice attempt can omit questions that still belong to the full playlist.
    questions = published_questions().filter(test=test).only("content_key", "passage_fr", "prompt_fr", "listening")
    specs, saved = _recording_plan(questions)
    ready = set(saved.values_list("group", "pk"))
    return any((spec.group, spec.fingerprint) not in ready for spec in specs.values())


def players(questions, snapshots=None, *, user=None):
    if not settings.FRENCH_AUDIO_ENABLED:
        return {}
    specs, saved = _recording_plan(questions, snapshots)
    ready = {
        (group, fingerprint): timing
        for group, fingerprint, timing in saved.values_list("group", "pk", "timing")
    }
    can_prepare = _can_prepare(user)
    result = {}
    for pk, spec in specs.items():
        if (spec.group, spec.fingerprint) in ready:
            # The same player survives answer reveal. Send offsets, never the transcript, with the MP3.
            starts = [word[1] for turn in ready[spec.group, spec.fingerprint] for word in turn]
            result[pk] = {
                "ready": True, "fingerprint": spec.fingerprint,
                "url": reverse("study:co_audio", args=[pk, spec.fingerprint]),
                "word_starts": json.dumps(starts, separators=(",", ":")) if starts else "",
            }
        elif can_prepare:
            result[pk] = {
                "prepare_url": reverse("study:co_audio_prepare", args=[pk, spec.fingerprint]),
                "characters": len(spec.text),
            }
    return result


def snapshot_players(questions, *, user=None):
    snapshots = {question["id"]: question for question in questions}
    return players(published_questions().filter(pk__in=snapshots), snapshots, user=user)
