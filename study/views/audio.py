import hashlib
import json
import re

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.utils import timezone
from django.http import Http404, HttpResponse, HttpResponseNotModified, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST, require_safe
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from study.catalogue import registry as catalogue, sujets_2026
from study.catalogue.loader import ee_writing_canonical_slug_by_slug
from study.accounts.services import authorize_audio_generation
from study.audio import listening
from study.audio.pins import AudioPinError
from study.audio.voice_previews import voice_preview_metadata
from study.db.querysets import published_writing_sujets
from study.expression.ee import audio as writing_audio
from study.expression.ee.responses import writing_model_versions, writing_subject_navigation
from study.expression.eo.tache_3.audio import (
    ELEVENLABS_ID, NarrationError, NarrationSource, PreSynthesisRejection, SAMPLE_GROUP,
    matching_public_narration, narration_presentation,
    narration_source, on_demand_enabled, personal_narrations, public_narration_sources, saved_narration,
    saved_narrations, saved_recordings, source_matches_recording, text_narration_spec,
)
from ..models import EO3Narration, FrenchNarration, PersonalWritingResponse, Prompt
from study.expression.eo.history import preferred_personals
from study.expression.personalization import effective_response
from study.navigation.routing import prompt_detail_url, subject_representatives, subject_selection_url
from study.expression.eo.tache_3.responses import reviewed_model
from study.audio.french import (
    RecordingBusy, SpeechError, accessible_recordings, enqueue, expire_recordings, generate_prepared,
    has_saved_recording, media_url, resolve_sources, saved_speech, speech_spec,
)
from .comprehension import _active_comprehension_simulation


def _audio_json(data, status=200):
    response = JsonResponse(data, status=status)
    response["Cache-Control"] = "private, no-store"
    return response


TIMED_PLAYER = "study/audio/partials/timed_player.html"


def _ee2_subjects():
    if not settings.FRENCH_AUDIO_ENABLED:
        raise Http404
    return published_writing_sujets().filter(
        task__slug="tache-2", task__is_active=True,
        task__part__slug="ee", task__part__is_active=True,
    )


def _ee3_subjects():
    if not settings.FRENCH_AUDIO_ENABLED:
        raise Http404
    return Prompt.objects.filter(
        is_active=True, response__is_active=True, theme__is_active=True,
        theme__task__slug="tache-3", theme__task__is_active=True,
        theme__task__part__slug="ee", theme__task__part__is_active=True,
    )


def _ee3_audio_sources(prompts, user):
    personal = preferred_personals(
        {prompt.response_id: prompt.response for prompt in prompts}.values(), user,
    )
    result = {}
    for prompt in prompts:
        sources = {}
        own = personal[prompt.response_id]
        if own is not None:
            content = effective_response(prompt.response, user, prompt=prompt, personal=own)
            sources["personal"] = writing_audio.tache_three_source(prompt, content, user.pk)
        model = effective_response(prompt.response, None, prompt=prompt, model_only=True)
        sources["model"] = writing_audio.tache_three_source(prompt, model, user.pk)
        result[prompt.pk] = sources
    return result


def _ee2_audio_sources(sujets, canonical_slugs, user):
    def canonical_slug(sujet):
        return canonical_slugs.get(sujet.slug, sujet.slug)

    canonicals = {
        row.slug: row for row in _ee2_subjects().filter(
            task_id=sujets[0].task_id, slug__in={canonical_slug(sujet) for sujet in sujets},
        )
    }
    ids = [row.pk for row in canonicals.values()]
    personals = {
        personal.sujet_id: personal for personal in PersonalWritingResponse.objects.filter(
            user=user, sujet_id__in=ids,
        ).only("sujet_id", "body")
    }
    result = {}
    for sujet in sujets:
        canonical = canonicals.get(canonical_slug(sujet))
        if canonical is None:
            continue
        personal = personals.get(canonical.pk)
        cards = writing_model_versions(canonical)
        result[sujet.pk] = writing_audio.response_sources(sujet, canonical, cards, personal, user.pk)
    return result


@login_required
@require_GET
def ee2_audio_playlist(request, sujet_id):
    """Use the same order and publication mode as the EE2 detail navigation."""
    sujets = _ee2_subjects()
    selected = get_object_or_404(sujets.defer("versions"), pk=sujet_id)
    canonical = ee_writing_canonical_slug_by_slug(2)
    items, start, _ = writing_subject_navigation(
        selected, canonical, deduplicate=request.GET.get("deduplicate", "1") == "1",
    )
    remaining = items[start - 1:]
    sources = _ee2_audio_sources(remaining, canonical, request.user)
    return _writing_playlist(request, selected.category_label, remaining, start, sources)


@login_required
@require_GET
def ee3_audio_playlist(request, prompt_id):
    subjects = _ee3_subjects()
    selected = get_object_or_404(subjects.only("theme_id"), pk=prompt_id)
    prompts = list(subjects.filter(theme_id=selected.theme_id).select_related(
        "theme__task__part", "response",
    ).prefetch_related("response__arguments").order_by("number", "pk"))
    selected = next((prompt for prompt in prompts if prompt.pk == prompt_id), None)
    if selected is None:
        return _audio_json({"message": "Les sujets ont changé. Rechargez la page."}, 409)
    if request.GET.get("deduplicate", "1") == "1":
        representatives = subject_representatives(prompts, key=lambda prompt: prompt.response_id)
        # Start with the publication on screen, even when it is an alias.
        representatives[selected.response_id] = selected
        prompts = list(representatives.values())
    start = prompts.index(selected) + 1
    remaining = prompts[start - 1:]
    return _writing_playlist(
        request, selected.theme.display_name, remaining, start, _ee3_audio_sources(remaining, request.user),
    )


def _writing_playlist(request, theme, remaining, start, sources):
    ready = saved_narrations(
        [source for group in sources.values() for source in group.values()], require_journal=True,
    )
    # Prefer the learner's take, but don't skip a recorded model for an unrecorded draft.
    candidates = [
        (position, item, next((s for s in sources.get(item.pk, {}).values() if s in ready), None))
        for position, item in enumerate(remaining, start)
    ]
    return _audio_json({
        "theme": theme,
        "start_position": start,
        "total_subjects": start - 1 + len(remaining),
        "tracks": [
            {
                "position": position, "title": item.text if isinstance(item, Prompt) else item.prompt,
                "source_url": subject_selection_url(
                    prompt_detail_url(item) if isinstance(item, Prompt) else
                    reverse("study:writing_sujet_detail", args=["ee", "tache-2", item.pk]), request,
                ),
                "audio_url": writing_audio.recording_url(source, ready[source].recording.pk),
                "previous_version": not ready[source].matches_text,
            }
            for position, item, source in candidates if source is not None
        ],
    })


@login_required
@require_GET
def eo3_audio_playlist(request, prompt_id):
    """Compatible cached recordings only; never enqueue or generate audio."""
    if not settings.EO3_AUDIO_ENABLED:
        raise Http404
    selected = get_object_or_404(
        Prompt.objects.only("pk", "theme_id", "response_id"),
        pk=prompt_id, is_active=True, response__is_active=True,
        theme__is_active=True, theme__task__is_active=True,
        theme__task__part__is_active=True,
        theme__task__part__slug="eo", theme__task__slug="tache-3",
    )
    prompts = list(
        Prompt.objects.filter(
            theme_id=selected.theme_id, is_active=True, response__is_active=True,
        ).select_related("theme__task__part", "response__semantic_owner").only(
            "pk", "content_key", "text", "number", "theme_id", "response_id",
            "theme__display_name", "theme__task__slug", "theme__task__part__slug",
            "response__semantic_group", "response__semantic_owner_id",
            "response__semantic_owner__semantic_group",
        ).order_by("family__order", "family__name", "number", "pk")
    )
    deduplicate = request.GET.get("deduplicate", "1") == "1"
    if deduplicate:
        representatives = {}
        for prompt in prompts:
            representatives.setdefault(prompt.response_id, prompt)
        prompts = list(representatives.values())
    selected_key = selected.response_id if deduplicate else selected.pk
    start = next(
        (index for index, prompt in enumerate(prompts)
         if (prompt.response_id if deduplicate else prompt.pk) == selected_key),
        None,
    )
    if start is None:
        return _audio_json({"message": "Les sujets ont changé. Rechargez la page."}, 409)
    remaining = prompts[start:]
    models = {prompt.pk: reviewed_model(prompt.response, prompt) for prompt in remaining}
    public_sources = {
        model.group: public_narration_sources(catalogue.tache_three_public_models()[model.group])
        for model in models.values() if model is not None
    }
    personal = preferred_personals(
        {prompt.response_id: prompt.response for prompt in remaining}.values(), request.user,
    )
    candidates = []
    for position, prompt in enumerate(remaining, start + 1):
        model = models[prompt.pk]
        if model is None:
            continue
        edited = personal[prompt.response_id]
        if edited is not None:
            content = effective_response(prompt.response, request.user, personal=edited)
            source = narration_source(catalogue.tache_three_public_models()[model.group], content, request.user.pk)
        else:
            source = narration_source(model)
        candidates.append((position, prompt, source))
    ready = saved_narrations(
        [source for _, _, source in candidates], public_sources=public_sources,
    )
    return _audio_json({
        "theme": prompts[0].theme.display_name,
        "start_position": start + 1,
        "total_subjects": len(prompts),
        "tracks": [
            {
                "position": position, "title": prompt.text,
                "source_url": subject_selection_url(prompt_detail_url(prompt), request),
                "audio_url": reverse("study:eo3_audio", args=[
                    source.group.removeprefix("eo/tache-3/"),
                    ready[source].recording.fingerprint,
                ]),
                "previous_version": not ready[source].matches_text,
            }
            for position, prompt, source in candidates if source in ready
        ],
    })


def _eo3_audio_model(group):
    model = catalogue.tache_three_public_models().get(f"eo/tache-3/{group}")
    if model is None:
        raise Http404
    key = model.source_prompts[0][0]
    if key in sujets_2026.opinions() and not Prompt.objects.filter(
        content_key=key, is_active=True, response__is_active=True,
    ).exists():
        raise Http404
    return model


def _requested_narration(model, fingerprint, user):
    """The published spec, or the requester's own edited copy, matching ``fingerprint``."""
    edition, spec = matching_public_narration(model, fingerprint)
    if spec is not None:
        return edition, spec, None
    for personal_spec, personal in personal_narrations(model, user):
        if personal_spec.fingerprint == fingerprint:
            return model, personal_spec, personal
    return model, None, None


@sensitive_variables("pin")
def _prepare_on_demand(spec, user, owner=None, *, pin=None, refresh=False, voice_id=None):
    with transaction.atomic():
        now = timezone.now()
        expire_recordings(now)
        recording, created = FrenchNarration.objects.select_for_update().get_or_create(
            fingerprint=spec.fingerprint,
            defaults={
                "text": spec.text, "voice_id": spec.voice_id, "model_id": spec.model_id,
                "target_group": spec.group, "requested_by": user, "owner": owner,
            },
        )
        if recording.status == "working":
            raise RecordingBusy()
        # A superseded take can still have saved media that depends on this journal.
        if recording.status == "ready" or (
            recording.status == "superseded"
            and has_saved_recording(recording, current_only=True, voice_id=voice_id)
        ):
            return False
        if not created:
            FrenchNarration.objects.filter(pk=recording.pk).update(
                status="pending", created_at=now, requested_by=user,
            )
    return generate_prepared(spec.fingerprint, pin=pin, actor=user, refresh=refresh, voice_id=voice_id)


@sensitive_variables("data")
def _confirmed_preparation(request):
    if len(request.body) > 1000:
        raise ValueError
    data = json.loads(request.body)
    if not isinstance(data, dict) or data.get("confirm_cost") is not True:
        raise ValueError
    return data


def _preparation_voice_id(requested):
    if isinstance(requested, str):
        voice_id = requested.strip()
        if not voice_id or ELEVENLABS_ID.fullmatch(voice_id):
            return voice_id or None
    raise SpeechError("voice_id", "Indiquez un ID de voix ElevenLabs valide.")


@login_required
@require_GET
def french_audio_voices(request):
    try:
        voice_id = _preparation_voice_id(request.GET.get("voice_id", ""))
    except SpeechError as error:
        return _audio_json({"message": str(error)}, 400)
    if on_demand_enabled() and (settings.FRENCH_AUDIO_ENABLED or settings.EO3_AUDIO_ENABLED):
        data = voice_preview_metadata(voice_id)
        if data is not None:
            return _audio_json(data)
    return _audio_json({"message": "Les extraits ElevenLabs sont indisponibles pour le moment."}, 503)


@login_required
@require_GET
def co_audio_playlist(request, test_slug):
    if not settings.FRENCH_AUDIO_ENABLED:
        raise Http404
    questions = list(
        listening.script_rows(listening.published_questions().filter(test__slug=test_slug))
        .select_related("test").order_by("number")
    )
    if not questions or _active_comprehension_simulation(questions[0].test, request.user):
        raise Http404
    players = listening.players(questions, user=request.user, for_download=True)
    tracks, missing = [], []
    for position, question in enumerate(questions, 1):
        player = players.get(question.pk)
        if not player:
            continue
        if player.get("ready"):
            tracks.append({
                "position": position, "title": f"Question {question.number}", "audio_url": player["url"],
                "source_url": reverse("study:comprehension_oral_question_study", args=[test_slug, question.number]),
                **({"previous_version": True} if player["stale"] else {}),
            })
        else:
            missing.append({"number": question.number, **player})
    return _audio_json({
        "theme": questions[0].test.title, "start_position": 1, "total_subjects": len(questions),
        "tracks": tracks, "missing": missing,
    })


def _co_question(user, question_id, *, playback=False):
    if not settings.FRENCH_AUDIO_ENABLED:
        raise Http404
    questions = listening.published_questions().select_related("test")
    if playback:
        questions = questions.only("content_key", "number", "test__mode", "test__number")
    question = get_object_or_404(questions, pk=question_id)
    if _active_comprehension_simulation(question.test, user):
        raise Http404
    return question


@login_required
@require_POST
@sensitive_post_parameters("pin")
@sensitive_variables("data")
def co_audio_prepare(request, question_id, fingerprint):
    question = _co_question(request.user, question_id)
    try:
        data = _confirmed_preparation(request)
    except (ValueError, UnicodeDecodeError):
        return _audio_json({"message": "Confirmez explicitement le coût de préparation de cette question."}, 400)
    spec = listening.question_spec(question)
    if spec is None or spec.fingerprint != fingerprint:
        return _audio_json({"message": "La question ou les voix ont changé. Rechargez la page."}, 409)
    try:
        player = listening.players([question], user=request.user).get(question_id)
        if not player or player.get("fingerprint") != fingerprint:
            if not on_demand_enabled():
                return _audio_json({"message": "La préparation audio n’est pas disponible."}, 503)
            if EO3Narration.objects.filter(pk=fingerprint).exists():
                raise NarrationError("L’enregistrement est incohérent. Faites-le vérifier avant de le recréer.")
            authorize_audio_generation(request, data.get("pin"))
            _prepare_on_demand(spec, request.user, pin=data.get("pin"))
            player = listening.players([question], user=request.user).get(question_id)
            if not player or player.get("fingerprint") != fingerprint:
                raise NarrationError("L’enregistrement n’est pas disponible. Rechargez la page.")
    except AudioPinError as exc:
        return _audio_json({"error": exc.code, "message": str(exc)}, exc.status)
    except RecordingBusy as exc:
        return _audio_json({"error": "recording_busy", "message": str(exc)}, 409)
    except PreSynthesisRejection:
        return _audio_json({
            "message": "Le forfait ElevenLabs ne permet pas d’utiliser les voix de cette question. "
            "La voix de l’appareil reste disponible.",
        }, 409)
    except NarrationError as exc:
        return _audio_json({
            "message": f"Préparation non terminée : {exc} Aucune nouvelle tentative automatique.",
        }, 409)
    return _audio_json({
        "state": "ready", "html": render_to_string(
            TIMED_PLAYER, {"device": question, "audio": player, "lazy": True}, request,
        ),
    })


@login_required
@require_safe
def co_audio(request, question_id, fingerprint):
    question = _co_question(request.user, question_id, playback=True)
    # Saved takes remain bound to this published question, even after its script changes.
    audio = listening.recorded_audio(question.content_key, fingerprint)
    if not audio:
        raise Http404
    response = audio_response(request, audio, hashlib.sha256(audio).hexdigest())
    response["Content-Disposition"] = listening.audio_disposition(question.test.number, question.number)
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
@sensitive_post_parameters("pin")
@sensitive_variables("data")
def writing_audio_prepare(request, sujet_id, track, fingerprint, tache=2):
    subjects = _ee3_subjects().select_related("response") if tache == 3 else _ee2_subjects().defer("versions")
    sujet = get_object_or_404(subjects, pk=sujet_id)
    try:
        data = _confirmed_preparation(request)
    except (ValueError, UnicodeDecodeError):
        return _audio_json({"message": "Confirmez explicitement le coût de préparation de cet unique extrait."}, 400)
    group = writing_audio.narration_group(sujet_id, track, tache=tache)
    if tache == 3:
        sources = _ee3_audio_sources([sujet], request.user)[sujet.pk]
    else:
        sources = _ee2_audio_sources([sujet], ee_writing_canonical_slug_by_slug(2), request.user).get(sujet.pk, {})
    source = next((source for source in sources.values() if source.group == group), None)
    if source is None:
        raise Http404
    refresh = data.get("refresh") is True
    try:
        spec = text_narration_spec(group, source.text, source.owner_id)
        if spec.fingerprint != fingerprint:
            return _audio_json({"message": "La voix ou le texte a changé. Rechargez la page."}, 409)
        voice_id = _preparation_voice_id(data.get("voice_id", ""))
        playback_voice = voice_id if refresh else None
        saved = saved_narration(source, current_only=refresh, require_journal=True, voice_id=playback_voice)
        if saved is None:
            if not on_demand_enabled():
                return _audio_json({"message": "La préparation audio n’est pas disponible."}, 503)
            if source.owner_id is not None and data.get("consent") is not True:
                return _audio_json({
                    "message": "Autorisez l’envoi de cette réponse personnelle à ElevenLabs.",
                }, 403)
            if voice_id is not None:
                spec = text_narration_spec(group, source.text, source.owner_id, voice_id=voice_id)
            if EO3Narration.objects.filter(pk=spec.fingerprint).exists():
                raise NarrationError("L’enregistrement est vide ou incohérent. Faites-le vérifier avant de le recréer.")
            authorize_audio_generation(request, data.get("pin"))
            generated = _prepare_on_demand(
                spec, request.user, owner=request.user if source.owner_id is not None else None,
                pin=data.get("pin"), refresh=refresh, voice_id=voice_id,
            )
            if generated:
                playback_voice = voice_id
        player = writing_audio.response_players({"response": source}, voice_id=playback_voice).get("response")
        if not player or not player["ready"]:
            raise NarrationError("L’enregistrement n’est pas disponible. Rechargez la page.")
    except (AudioPinError, SpeechError) as exc:
        return _audio_json({"error": exc.code, "message": str(exc)}, exc.status)
    except NarrationError as exc:
        return _audio_json({
            "message": f"Préparation non terminée : {exc} Aucune nouvelle tentative automatique.",
        }, 409)
    return _audio_json({
        "state": "ready", "html": render_to_string(TIMED_PLAYER, {"audio": player, "lazy": True}, request),
    })


@login_required
@require_POST
@sensitive_post_parameters("pin")
@sensitive_variables("data")
def eo3_audio_prepare(request, group, fingerprint):
    on_demand = on_demand_enabled()
    model = _eo3_audio_model(group)
    if not settings.EO3_AUDIO_ENABLED or (not on_demand and model.group != SAMPLE_GROUP):
        raise Http404
    if settings.ON_VERCEL:
        return _audio_json({"message": "La préparation est disponible sur le déploiement Render."}, 503)
    try:
        data = _confirmed_preparation(request)
    except (ValueError, UnicodeDecodeError):
        return _audio_json({"message": "Confirmez explicitement le coût de préparation de cet unique extrait."}, 400)
    personal = None
    try:
        model, spec, personal = _requested_narration(model, fingerprint, request.user)
        if personal is not None and not on_demand:
            raise Http404
        if spec is None:
            return _audio_json({"message": "La voix ou le texte a changé. Rechargez la page."}, 409)
        refresh = data.get("refresh") is True
        voice_id = _preparation_voice_id(data.get("voice_id", "")) if on_demand else None
        playback_voice = voice_id if refresh else None
        source = NarrationSource(spec.group, spec.text, request.user.pk if personal is not None else None)
        saved = saved_narration(
            source, public_sources=public_narration_sources(model), current_only=refresh, voice_id=playback_voice,
        )
        if saved is None and voice_id is not None:
            spec = text_narration_spec(source.group, source.text, source.owner_id, voice_id=voice_id)
        if saved is None and EO3Narration.objects.filter(pk=spec.fingerprint).exists():
            raise NarrationError("L’enregistrement est vide ou incohérent. Faites-le vérifier avant de le recréer.")
        if saved is None and on_demand:
            authorize_audio_generation(request, data.get("pin"))
            generated = _prepare_on_demand(
                spec, request.user,
                owner=request.user if personal is not None else None,
                pin=data.get("pin"), refresh=refresh, voice_id=voice_id,
            )
            if generated:
                playback_voice = voice_id
        elif saved is None:
            if not settings.EO3_AUDIO_SAMPLE_ENABLED:
                return _audio_json({"message": "La préparation du premier extrait est désactivée."}, 403)
            authorize_audio_generation(request, data.get("pin"))
            FrenchNarration.objects.get_or_create(
                fingerprint=fingerprint,
                defaults={
                    "text": spec.text, "voice_id": spec.voice_id, "model_id": spec.model_id,
                    "target_group": SAMPLE_GROUP, "requested_by": request.user,
                },
            )
            generate_prepared(fingerprint, pin=data.get("pin"), actor=request.user, refresh=refresh)
    except (AudioPinError, SpeechError) as exc:
        return _audio_json({"error": exc.code, "message": str(exc)}, exc.status)
    except NarrationError as exc:
        return _audio_json({
            "message": f"Préparation non terminée : {exc} Aucune nouvelle tentative automatique.",
        }, 409)
    return _audio_json({
        "state": "ready",
        "html": render_to_string(
            TIMED_PLAYER, {
                "audio": narration_presentation(
                    model, personal, request.user.pk if personal is not None else None,
                    voice_id=playback_voice,
                ),
                "player_id": "eo3-response-player" if data.get("player_id") == "eo3-response-player" else "",
            }, request,
        ),
    })


@login_required
@require_POST
@sensitive_post_parameters("pin")
@sensitive_variables("data")
def french_audio_resolve(request):
    reply = _audio_json

    if not settings.FRENCH_AUDIO_ENABLED:
        return reply({"error": "disabled", "message": "La voix naturelle est désactivée."}, 503)
    if len(request.body) > 150000:
        return reply({"error": "length", "message": "Demande de lecture trop longue."}, 413)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        return reply({"error": "input", "message": "Demande de lecture invalide."}, 400)
    try:
        text, owner = resolve_sources(
            data.get("sources"), request.user.pk, consent=data.get("consent") is True,
        )
        recording = saved_speech(text, request.user.pk, owner)
        if recording is None:
            spec = speech_spec(text, owner)
            recording = accessible_recordings(request.user.pk).filter(pk=spec.fingerprint).first()
            if recording is not None and recording.status == "ready":
                raise SpeechError(
                    "cache", "L’enregistrement est vide. Faites-le vérifier avant de le recréer.", 409,
                )
        can_request = (
            settings.FRENCH_AUDIO_GENERATION_ENABLED
            and settings.FRENCH_AUDIO_CHARACTER_BUDGET > 0
        )
        if data.get("prepare") is True and not (recording and recording.status == "ready"):
            if not can_request:
                raise SpeechError(
                    "disabled", "La préparation est désactivée en attendant l’approbation du premier extrait.", 403,
                )
            if settings.ON_VERCEL:
                raise SpeechError("host", "La préparation est disponible sur le déploiement Render.", 503)
            if data.get("confirm_cost") is not True:
                raise SpeechError("confirmation", "Confirmez explicitement le coût avant la préparation.", 400)
            authorize_audio_generation(request, data.get("pin"))
            recording = enqueue(spec, request.user.pk, owner)
            try:
                generate_prepared(recording.pk, pin=data.get("pin"), actor=request.user)
            except NarrationError as exc:
                raise SpeechError("preparation", f"Préparation non terminée : {exc}", 409) from None
            recording.refresh_from_db()
            if recording.status == "superseded":
                recording = saved_speech(text, request.user.pk, owner)
                if recording is None:
                    raise SpeechError("cache", "L’enregistrement conservé n’est plus disponible. Rechargez la page.", 409)
        if recording:
            if recording.status == "ready":
                return reply({"state": "ready", "url": media_url(recording)})
            messages = {
                "pending": "Cet enregistrement attend votre confirmation explicite de préparation.",
                "working": "Cet enregistrement est en cours de préparation. Aucune nouvelle génération n’a été lancée.",
                "failed": "La préparation a échoué. Un opérateur doit vérifier la consommation avant toute nouvelle tentative.",
                "superseded": "Une version déjà enregistrée avait été conservée. Rechargez la page pour vérifier sa disponibilité.",
            }
            return reply({
                "state": recording.status,
                "message": messages[recording.status],
                "request_id": recording.pk,
                "can_request": can_request and recording.status == "pending",
            })
        return reply({
            "state": "missing", "can_request": can_request, "characters": len(text),
            "message": "Enregistrement non préparé. La voix de l’appareil reste disponible.",
        })
    except (SpeechError, AudioPinError) as exc:
        return reply({"error": exc.code, "message": str(exc)}, exc.status)


@login_required
@require_safe
def french_audio(request, fingerprint):
    if not settings.FRENCH_AUDIO_ENABLED:
        raise Http404
    recording = get_object_or_404(
        accessible_recordings(request.user.pk).exclude(audio=b""), pk=fingerprint, status="ready", target_group="",
    )
    response = audio_response(request, bytes(recording.audio), fingerprint)
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_safe
def writing_recording(request, sujet_id, track, fingerprint, tache=2):
    subjects = _ee3_subjects() if tache == 3 else _ee2_subjects()
    get_object_or_404(subjects.only("pk"), pk=sujet_id)
    group = writing_audio.narration_group(sujet_id, track, tache=tache)
    recording = get_object_or_404(
        saved_recordings([group], [request.user.pk]).filter(
            saved_text__isnull=False, saved_owner_id__isnull=not writing_audio.private_track(track),
        ), pk=fingerprint,
    )
    response = audio_response(request, bytes(recording.audio), fingerprint)
    if recording.saved_owner_id is not None:
        response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_safe
def eo3_audio(request, group, fingerprint):
    if not settings.EO3_AUDIO_ENABLED:
        raise Http404
    model = _eo3_audio_model(group)
    recording = saved_recordings([model.group], [request.user.pk]).filter(pk=fingerprint).first()
    if recording is None:
        raise Http404
    private = recording.saved_owner_id is not None
    if recording.saved_text is None:
        if any(source_matches_recording(source, recording) for source in public_narration_sources(model)):
            private = False
        else:
            try:
                personal = personal_narrations(model, request.user)
            except NarrationError:
                raise Http404 from None
            if not any(source_matches_recording(
                NarrationSource(spec.group, spec.text, request.user.pk), recording,
            ) for spec, _ in personal):
                raise Http404
            private = True
    response = audio_response(request, bytes(recording.audio), fingerprint)
    if private:
        response["Cache-Control"] = "private, no-store"
    return response


def audio_response(request, audio, fingerprint):
    size = len(audio)
    etag = f'"{fingerprint}"'
    start, end, status = 0, size - 1, 200
    requested_range = request.headers.get("Range")
    if request.method == "HEAD":
        requested_range = None
    if request.headers.get("If-Range", etag) != etag:
        requested_range = None
    if requested_range:
        match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", requested_range)
        if match and any(match.groups()):
            first, last = match.groups()
            if first:
                start = int(first)
                end = min(int(last), size - 1) if last else size - 1
            elif int(last):
                start = max(0, size - int(last))
            else:
                start = size
        else:
            start = size
        if not 0 <= start <= end < size:
            response = HttpResponse(status=416)
            response["Content-Range"] = f"bytes */{size}"
            response["Cache-Control"] = "private, no-store"
            return response
        status = 206
    if status == 200 and request.headers.get("If-None-Match") == etag:
        response = HttpResponseNotModified()
    else:
        response = HttpResponse(
            b"" if request.method == "HEAD" else audio[start:end + 1],
            content_type="audio/mpeg", status=status,
        )
        response["Content-Length"] = str(end - start + 1)
        # Ranges use MP3 byte offsets; middleware must not add another encoding.
        response["Content-Encoding"] = "identity"
        if status == 206:
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
    response["ETag"] = etag
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, no-cache"
    response["Content-Encoding"] = "identity"
    return response
