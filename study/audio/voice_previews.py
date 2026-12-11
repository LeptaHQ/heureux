"""Read-only ElevenLabs metadata for the timed audio voice picker."""

import hashlib
import json
import re
from http.client import HTTPException

import httpx
from elevenlabs.types import Voice

from django.conf import settings
from django.core.cache import cache
from django.views.decorators.debug import sensitive_variables

from study.expression.eo.tache_3.audio import ELEVENLABS_ID

from .heureux_voices import HEUREUX_COLLECTION_ID_SHA256, HEUREUX_VOICES


MAX_METADATA_BYTES = 1024 * 1024
MAX_CATALOGUE_PAGES = 3
PREVIEW_PATH = re.compile(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.mp3")
PROVIDER_ERRORS = (httpx.HTTPError, OSError, HTTPException, ValueError)


def _is_french(language):
    return language.lower().split("-", 1)[0] in ("fr", "french")


def _clip_url(value):
    base = settings.ELEVENLABS_PREVIEW_BASE_URL
    if value and len(value) <= 512 and value.startswith(base) and PREVIEW_PATH.fullmatch(value[len(base):]):
        return value
    return None


def _public_preview(voice):
    if voice is None or not ELEVENLABS_ID.fullmatch(voice.voice_id):
        return None
    sharing = voice.sharing
    if voice.category != "premade" and not (
        sharing and sharing.status in ("enabled", "copied") and sharing.enabled_in_library
        and not sharing.whitelisted_emails
    ):
        return None
    french_url = next((
        url for language in voice.verified_languages or []
        if _is_french(language.language) and (url := _clip_url(language.preview_url))
    ), None)
    url = french_url or _clip_url(voice.preview_url)
    if not url:
        return None
    return {
        "id": voice.voice_id, "name": (voice.name or "").strip()[:100] or voice.voice_id,
        "preview_url": url, "preview_in_french": bool(french_url),
    }


def _read_metadata(client, path, **params):
    with client.stream("GET", path, params=params) as response:
        response.raise_for_status()
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError
        body = bytearray()
        for chunk in response.iter_raw(chunk_size=8192):
            body.extend(chunk)
            if len(body) > MAX_METADATA_BYTES:
                raise ValueError
        return json.loads(body)


def _get_voice(client, voice_id):
    try:
        voice = Voice.model_validate(_read_metadata(client, f"/v1/voices/{voice_id}", with_settings="false"))
    except httpx.HTTPStatusError as error:
        if error.response.status_code != 404:
            raise
        return None
    return voice if voice.voice_id == voice_id else None


def _heureux_catalogue(default_id):
    default, voices = None, []
    for voice_id, name, path in HEUREUX_VOICES:
        clip = _clip_url(settings.ELEVENLABS_PREVIEW_BASE_URL + path) if path else None
        item = {"id": voice_id, "name": name, "preview_url": clip, "preview_in_french": bool(clip)}
        voices.append(item)
        if voice_id == default_id:
            default = item
    return {"default": default, "voices": voices}


def _catalogue(client, default_id, collection_id):
    filters = {"collection_id": collection_id}
    default, options = None, {}
    for _ in range(MAX_CATALOGUE_PAGES):
        data = _read_metadata(
            client, "/v2/voices", **filters, page_size=100, sort="name", sort_direction="asc",
            include_total_count="false",
        )
        entries = data.get("voices") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError
        for entry in entries[:100]:
            voice = Voice.model_validate(entry)
            if voice.voice_id == default_id:
                default = voice
            elif (voice.collection_ids is None or collection_id in voice.collection_ids) and (
                item := _public_preview(voice)
            ):
                options.setdefault(item["id"], item)
        token = data.get("next_page_token")
        if not data.get("has_more") or not isinstance(token, str) or not token or token == filters.get("next_page_token"):
            break
        filters["next_page_token"] = token
    if default is None and ELEVENLABS_ID.fullmatch(default_id):
        try:
            default = _get_voice(client, default_id)
        except PROVIDER_ERRORS:
            pass
    return {"default": _public_preview(default), "voices": list(options.values())}


def _reserve_request(lookup):
    # Keep manual lookups from using the catalogue's budget in this worker.
    kind, limit = ("lookup", 30) if lookup else ("catalogue", 10)
    key = f"elevenlabs:preview-requests:{kind}"
    cache.add(key, 0, timeout=60)
    try:
        return cache.incr(key) <= limit
    except ValueError:
        return False


@sensitive_variables()
def voice_preview_metadata(voice_id=None):
    default_id = settings.ELEVENLABS_VOICE_ID
    collection_id = settings.ELEVENLABS_VOICE_COLLECTION_ID
    if voice_id is None:
        if collection_id and not ELEVENLABS_ID.fullmatch(collection_id):
            return None
        if not collection_id or hashlib.sha256(collection_id.encode()).hexdigest() == HEUREUX_COLLECTION_ID_SHA256:
            return _heureux_catalogue(default_id)
    scope = hashlib.sha256(f"{settings.ELEVENLABS_API_KEY}\n{default_id}\n{collection_id}".encode()).hexdigest()
    key = f"elevenlabs:voice-previews:{scope}:{voice_id or ''}"
    cached = cache.get(key)
    if cached is not None:
        return cached or None
    if not _reserve_request(voice_id is not None):
        return None
    try:
        with httpx.Client(
            base_url="https://api.elevenlabs.io", timeout=3, follow_redirects=False, trust_env=False,
            transport=httpx.HTTPTransport(retries=0, trust_env=False),
            headers={
                "xi-api-key": settings.ELEVENLABS_API_KEY, "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
        ) as client:
            data = _catalogue(client, default_id, collection_id) if voice_id is None else {
                "voice": _public_preview(_get_voice(client, voice_id)),
            }
    except PROVIDER_ERRORS:
        data = {}
    cache.set(key, data, timeout=300 if data and (voice_id is None or data["voice"]) else 30)
    return data or None
