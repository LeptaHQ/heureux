"""Recover paid writing recordings by trimming only verified extraction labels."""

import hashlib
import math
import re
import subprocess

import imageio_ffmpeg
from django.db import transaction

from study.audio.french import normalize_text
from study.expression.ee.audio import narration_group, private_track, response_sources
from study.expression.ee.prompts import display_writing_prompt
from study.expression.ee.responses import overrides_by_sujet, writing_model_versions
from study.expression.eo.tache_3.audio import (
    MAX_AUDIO_BYTES, WORD, NarrationError, NarrationSource, narration_fingerprint,
    saved_recordings, source_matches_recording,
)
from study.models import EO3Narration, FrenchNarration, PersonalWritingResponse


def corrected_timing(timing, original_prompt, prompt):
    original_words, words = WORD.findall(original_prompt), WORD.findall(prompt)
    removed = len(original_words) - len(words)
    if (
        removed <= 0 or not words or original_words[removed:] != words
        or not isinstance(timing, list) or not timing
    ):
        raise NarrationError("The introduction cannot be located safely.")
    previous_end = 0
    for paragraph in timing:
        if not isinstance(paragraph, list):
            raise NarrationError("The saved word timing is invalid.")
        for item in paragraph:
            if (
                not isinstance(item, list) or len(item) != 3 or not isinstance(item[0], str)
                or any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in item[1:])
                or not previous_end <= item[1] <= item[2]
            ):
                raise NarrationError("The saved word timing is invalid.")
            previous_end = item[2]
    if [item[0] for item in timing[0]] != original_words:
        raise NarrationError("The saved timing does not match the original instruction.")
    cut = (timing[0][removed - 1][2] + timing[0][removed][1]) / 2
    if cut <= 0:
        raise NarrationError("The introduction has no usable end time.")
    retained = [timing[0][removed:], *timing[1:]]
    shifted = [
        [[word, round(start - cut), round(end - cut)] for word, start, end in paragraph]
        for paragraph in retained
    ]
    return cut, shifted


def validate_audio(audio, end_ms=0):
    try:
        result = subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
                "-f", "mp3", "-i", "pipe:0", "-progress", "pipe:1", "-f", "null", "-",
            ],
            input=bytes(audio), capture_output=True, check=True, timeout=60,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise NarrationError("The restored audio cannot be decoded locally.") from exc
    duration = max(
        (int(value) for value in re.findall(rb"^out_time_us=(\d+)$", result.stdout, re.MULTILINE)),
        default=0,
    ) / 1000
    if duration <= 0 or end_ms > duration + 150:
        raise NarrationError("The restored audio does not cover its saved word timing.")


def trim_recording(audio, start_ms, timing):
    if not audio or len(audio) > MAX_AUDIO_BYTES:
        raise NarrationError("The saved audio is empty or too large to restore.")
    try:
        result = subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
                "-f", "mp3", "-i", "pipe:0",
                "-af", f"atrim=start={start_ms / 1000:.6f},asetpts=PTS-STARTPTS,afade=t=in:d=0.005",
                "-map_metadata", "-1",
                "-ar", "44100", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k",
                "-f", "mp3", "pipe:1",
            ],
            input=bytes(audio), capture_output=True, check=True, timeout=60,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise NarrationError("The original audio could not be trimmed locally.") from exc
    if not result.stdout or len(result.stdout) > MAX_AUDIO_BYTES:
        raise NarrationError("The restored audio is empty or too large.")
    validate_audio(result.stdout, max(end for paragraph in timing for _, _, end in paragraph))
    return result.stdout


def recovery_source(journal, sujet, canonical):
    original_prompt, separator, body = journal.text.partition("\n\n")
    prompt = normalize_text(display_writing_prompt(original_prompt))
    if not separator or prompt == original_prompt or prompt != normalize_text(sujet.prompt):
        raise NarrationError("This is not a prefix-only correction of the current instruction.")
    track = journal.target_group.rsplit("/", 1)[-1]
    old_key = hashlib.sha256(normalize_text(original_prompt).encode()).hexdigest()[:16]
    match = re.fullmatch(rf"prompt-{old_key}-(personal|(?:copy-)?[0-9a-f]{{64}}-[1-9]\d*)", track)
    if match is None or private_track(track) != (journal.owner_id is not None):
        raise NarrationError("The original recording's track or ownership is invalid.")
    if journal.pk != narration_fingerprint(
        journal.target_group, journal.text, journal.owner_id, journal.voice_id, journal.model_id,
    ):
        raise NarrationError("The original recording's identity cannot be verified.")
    sujet_id = canonical.pk if prompt == normalize_text(canonical.prompt) else sujet.pk
    key = hashlib.sha256(prompt.encode()).hexdigest()[:16]
    group = narration_group(sujet_id, f"prompt-{key}-{match[1]}")
    text = f"{prompt}\n\n{body}"
    overrides = (
        overrides_by_sujet(journal.owner_id, [canonical.pk]).get(canonical.pk, {})
        if journal.owner_id is not None else {}
    )
    personal = PersonalWritingResponse.objects.filter(
        sujet=canonical, user_id=journal.owner_id,
    ).first() if journal.owner_id is not None else None
    sources = response_sources(
        sujet, canonical, writing_model_versions(canonical, overrides), personal, journal.owner_id,
    )
    if not any(
        source.group == group and source.text == text and source.owner_id == journal.owner_id
        for source in sources.values()
    ):
        raise NarrationError("The saved response is no longer the current response for this owner.")
    return NarrationSource(group, text, journal.owner_id)


def has_playable_recovery(source):
    recordings = saved_recordings(
        [source.group], [source.owner_id] if source.owner_id is not None else [],
    ).filter(saved_text=source.text, saved_owner_id=source.owner_id)
    for recording in recordings:
        if not source_matches_recording(source, recording):
            continue
        try:
            validate_audio(recording.audio)
        except NarrationError:
            continue
        return True
    return False


def restore_prefix_recording(journal, source):
    group, text = source.group, source.text
    recording = EO3Narration.objects.filter(
        pk=journal.pk, group=journal.target_group,
        voice_id=journal.voice_id, model_id=journal.model_id,
    ).exclude(audio=b"").first()
    if recording is None:
        raise NarrationError("The original audio cannot be verified.")
    fingerprint = narration_fingerprint(group, text, source.owner_id, journal.voice_id, journal.model_id)
    destination = EO3Narration.objects.filter(
        pk=fingerprint, group=group, voice_id=journal.voice_id, model_id=journal.model_id,
    ).exclude(audio=b"").first() if FrenchNarration.objects.filter(
        pk=fingerprint, target_group=group, text=text, owner_id=source.owner_id,
        voice_id=journal.voice_id, model_id=journal.model_id, status__in=("ready", "superseded"),
    ).exists() else None
    if destination is not None:
        validate_audio(destination.audio)
        return False
    original_prompt = journal.text.partition("\n\n")[0]
    prompt = text.partition("\n\n")[0]
    cut, timing = corrected_timing(recording.timing, original_prompt, prompt)
    audio = trim_recording(recording.audio, cut, timing)
    with transaction.atomic():
        if not FrenchNarration.objects.select_for_update().filter(
            pk=journal.pk, target_group=journal.target_group, text=journal.text,
            owner_id=journal.owner_id, status__in=("ready", "superseded"),
        ).exists():
            raise NarrationError("The original recording was removed or changed during restoration.")
        if (
            EO3Narration.objects.filter(pk=fingerprint).exists()
            or FrenchNarration.objects.filter(pk=fingerprint).exists()
        ):
            raise NarrationError("A corrected recording already exists; no files were overwritten.")
        EO3Narration.objects.create(
            pk=fingerprint, group=group, voice_id=journal.voice_id, model_id=journal.model_id,
            audio=audio, timing=timing, created_at=recording.created_at,
        )
        FrenchNarration.objects.create(
            pk=fingerprint, target_group=group, text=text, owner_id=journal.owner_id,
            requested_by_id=journal.requested_by_id,
            voice_id=journal.voice_id, model_id=journal.model_id,
            status="ready", created_at=journal.created_at,
        )
    return True
