"""Source-bound narration with durable, nonrefundable paid-call reservations."""

from datetime import timedelta
import hashlib
import json
import logging
import re
import threading

from django.conf import settings
from django.core import signing
from django.db import DatabaseError, InterfaceError, connection, connections, transaction
from django.db.models import Case, Q, Value, When
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from study.accounts.permissions import is_account_admin
from study.audio import listening
from study.audio.pins import require_generation_pin
from study.expression.eo.tache_3.audio import (
    NarrationError, NarrationSource, NarrationSpec, OUTPUT_FORMAT, PreSynthesisRejection, SAMPLE_GROUP,
    VOICE_SETTINGS, matching_public_narration, narration_spec, on_demand_enabled, sample_rejection_message, synthesize,
    saved_narration, text_narration_spec,
)
from study.models import EO3Narration, FrenchNarration, FrenchNarrationBudget


MAX_TEXT = 10000
MAX_SOURCES = 32
GRANT_AGE = 3600
SALT = "study.french-audio.source.v1"
EE2_NARRATION_PREFIX = "ee/tache-2/"
EE3_NARRATION_PREFIX = "ee/tache-3/"
WRITING_NARRATION_PREFIXES = (EE2_NARRATION_PREFIX, EE3_NARRATION_PREFIX)
RECORDING_LEASE = timedelta(seconds=45)
logger = logging.getLogger(__name__)


class RecordingBusy(NarrationError):
    def __init__(self):
        super().__init__("Cet enregistrement est déjà en cours. Aucune nouvelle demande envoyée.")


def expire_recordings(now):
    # Older workers have no heartbeat; keep their original grace period during a rollout.
    FrenchNarration.objects.filter(
        Q(lease_until__lte=now) | Q(lease_until__isnull=True, created_at__lt=now - timedelta(minutes=10)),
        status="working",
    ).update(status="failed", lease_until=None)


def _renew_recording(claim, finished):
    try:
        while not finished.wait(15):
            now = timezone.now()
            try:
                if not claim.filter(lease_until__gt=now).update(lease_until=now + RECORDING_LEASE):
                    break
            except (DatabaseError, InterfaceError) as exc:
                logger.warning("Audio lease renewal failed error=%s", type(exc).__name__)
                connections.close_all()
    finally:
        connections.close_all()


class SpeechError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.status = status


def normalize_text(value):
    return " ".join(str(value or "").split())


def source_grant(text, user_id, *, private=True):
    text = normalize_text(text)
    if not user_id or not 0 < len(text) <= MAX_TEXT:
        return ""
    return signing.dumps(
        {"version": 1, "user": user_id, "private": bool(private), "text": text},
        salt=SALT, compress=True,
    )


def resolve_sources(sources, user_id, *, consent=False):
    if not isinstance(sources, list) or not 0 < len(sources) <= MAX_SOURCES:
        raise SpeechError("source", "Sélectionnez un texte français autorisé.")
    texts = []
    private = False
    for source in sources:
        if not isinstance(source, dict):
            raise SpeechError("source", "Source de lecture invalide.")
        token = source.get("grant")
        if not isinstance(token, str) or len(token) > 30000:
            raise SpeechError("source", "Source de lecture invalide.")
        try:
            payload = signing.loads(token, salt=SALT, max_age=GRANT_AGE)
        except signing.BadSignature:
            raise SpeechError("expired", "Source expirée ou modifiée. Rechargez la page.", 403) from None
        if payload.get("version") != 1 or payload.get("user") != user_id:
            raise SpeechError("source", "Cette source ne vous est pas autorisée.", 403)
        text = payload["text"]
        if "text" in source:
            if not isinstance(source["text"], str):
                raise SpeechError("source", "Sélection invalide.")
            selected = normalize_text(source["text"])
            if not selected or selected not in text:
                raise SpeechError("source", "La sélection ne correspond plus à sa source.", 403)
            text = selected
        private = private or payload["private"]
        if text not in texts:
            texts.append(text)
    text = "\n\n".join(texts)
    if not 0 < len(text) <= MAX_TEXT:
        raise SpeechError("length", "La lecture naturelle est limitée à 10 000 caractères.")
    if private and consent is not True:
        raise SpeechError(
            "consent",
            "Votre accord explicite est nécessaire avant de transmettre ce texte privé à ElevenLabs.",
            403,
        )
    return text, user_id if private else None


def speech_spec(text, owner_id=None):
    voice = settings.ELEVENLABS_VOICE_ID
    model = settings.ELEVENLABS_MODEL_ID
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) for value in (voice, model)):
        raise SpeechError("configuration", "La voix naturelle n’est pas encore configurée.", 503)
    return NarrationSpec("", text, voice, model, speech_fingerprint(text, owner_id, voice, model))


def speech_fingerprint(text, owner_id, voice_id, model_id):
    identity = {
        "version": 1, "text": text, "owner": owner_id,
        "voice_id": voice_id, "model_id": model_id,
        "output_format": OUTPUT_FORMAT, "voice_settings": VOICE_SETTINGS,
    }
    return hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def media_url(recording):
    return reverse("study:french_audio", args=[recording.fingerprint])


def accessible_recordings(user_id):
    return FrenchNarration.objects.filter(Q(owner_id=user_id) | Q(owner__isnull=True))


def saved_speech(text, user_id, owner_id):
    current = speech_fingerprint(
        text, owner_id, settings.ELEVENLABS_VOICE_ID, settings.ELEVENLABS_MODEL_ID,
    )
    return accessible_recordings(user_id).filter(
        text=text, owner_id=owner_id, target_group="", status="ready",
    ).exclude(audio=b"").defer("audio").order_by(
        Case(When(pk=current, then=Value(0)), default=Value(1)),
        "-created_at", "fingerprint",
    ).first()


def has_saved_recording(recording, *, current_only=False, voice_id=None):
    if recording.target_group.startswith(listening.PREFIX):
        return listening.recordings([recording.target_group]).filter(pk=recording.pk).exists()
    if recording.target_group:
        return saved_narration(NarrationSource(
            recording.target_group, recording.text, recording.owner_id,
        ), current_only=current_only, voice_id=voice_id,
            require_journal=recording.target_group.startswith(WRITING_NARRATION_PREFIXES),
        ) is not None
    return saved_speech(
        recording.text, recording.owner_id or recording.requested_by_id, recording.owner_id,
    ) is not None


@transaction.atomic
def enqueue(spec, user_id, owner_id):
    saved = saved_speech(spec.text, user_id, owner_id)
    if saved is not None:
        return saved
    # The same DB lock serializes queue limits and operator budget reservations.
    FrenchNarrationBudget.objects.get_or_create(pk=1)
    FrenchNarrationBudget.objects.select_for_update().get(pk=1)
    existing = accessible_recordings(user_id).filter(pk=spec.fingerprint).first()
    if existing:
        return existing
    recent = FrenchNarration.objects.filter(
        requested_by_id=user_id, created_at__gte=timezone.now() - timedelta(days=1),
    )
    if recent.count() >= 10 or recent.filter(status="pending").count() >= 3:
        raise SpeechError("quota", "Limite atteinte : 3 demandes en attente et 10 par jour.", 429)
    if FrenchNarration.objects.filter(status__in=["pending", "working"]).count() >= 100:
        raise SpeechError("quota", "La file de préparation est pleine. Réessayez plus tard.", 429)
    return FrenchNarration.objects.create(
        fingerprint=spec.fingerprint, owner_id=owner_id, requested_by_id=user_id,
        text=spec.text, voice_id=spec.voice_id, model_id=spec.model_id,
    )


@sensitive_variables("pin")
def generate_prepared(fingerprint, *, pin=None, actor=None, refresh=False, voice_id=None):
    with transaction.atomic():
        budget, _ = FrenchNarrationBudget.objects.get_or_create(pk=1)
        budget = FrenchNarrationBudget.objects.select_for_update().get(pk=budget.pk)
        recording = FrenchNarration.objects.select_for_update().get(pk=fingerprint)
        if recording.status == "ready":
            return False
        on_demand = bool(recording.target_group) and on_demand_enabled()
        if not on_demand:
            voice_id = None
        if recording.status in ("pending", "superseded") and has_saved_recording(
            recording, current_only=refresh, voice_id=voice_id if refresh else None,
        ):
            if recording.status == "pending":
                recording.status = "superseded"
                recording.save(update_fields=["status"])
            return False
        if actor is None or not is_account_admin(actor):
            require_generation_pin(pin)
        if recording.status == "working":
            raise RecordingBusy()
        if recording.target_group.startswith(listening.PREFIX):
            if not settings.FRENCH_AUDIO_ENABLED or not on_demand or recording.owner_id is not None:
                raise NarrationError("La préparation audio pour la compréhension orale est désactivée.")
            question = listening.published_questions().filter(
                content_key=recording.target_group.removeprefix(listening.PREFIX),
            ).first()
            spec = listening.question_spec(question) if question else None
            if spec is None or spec.text != recording.text:
                raise NarrationError("La question a changé. Rechargez la page.")
        elif recording.target_group.startswith(WRITING_NARRATION_PREFIXES):
            if not settings.FRENCH_AUDIO_ENABLED or not on_demand:
                raise NarrationError("La préparation audio pour l’expression écrite est désactivée.")
            # The preparation view has authorized this exact saved text and owner.
            spec = text_narration_spec(recording.target_group, recording.text, recording.owner_id, voice_id=voice_id)
        elif on_demand:
            if not settings.EO3_AUDIO_ENABLED:
                raise NarrationError("EO3 narration is disabled.")
            from study.catalogue import registry as catalogue
            model = catalogue.tache_three_public_models().get(recording.target_group)
            if model is None:
                raise NarrationError("This response is no longer available.")
            if recording.owner_id is not None:
                spec = text_narration_spec(model.group, recording.text, recording.owner_id, voice_id=voice_id)
            else:
                _, spec = matching_public_narration(model, fingerprint, voice_id=voice_id)
                if spec is None:
                    raise NarrationError("The response or synthesis settings changed. Request a new recording.")
        elif recording.target_group:
            if recording.owner_id is not None:
                raise NarrationError("On-demand narration is disabled for edited responses.")
            if (
                not settings.EO3_AUDIO_ENABLED or not settings.EO3_AUDIO_SAMPLE_ENABLED
                or recording.target_group != SAMPLE_GROUP
            ):
                raise NarrationError("Only the authorized Culture p1 sample may be prepared before audition.")
            from study.catalogue import registry as catalogue
            spec = narration_spec(catalogue.tache_three_public_models()[SAMPLE_GROUP])
            if budget.sample_claimed:
                raise NarrationError(
                    "The single authorized sample was already attempted. Inspect provider usage. "
                    "Sans preuve structurée du refus avant synthèse, l’administrateur doit "
                    "faire vérifier cette requête et sa facturation par ElevenLabs avant "
                    "toute récupération explicite. Un changement de voix ne suffit pas."
                )
            rejection = sample_rejection_message(spec.voice_id)
            if rejection:
                raise NarrationError(rejection)
        else:
            if not settings.FRENCH_AUDIO_GENERATION_ENABLED:
                raise NarrationError("FRENCH_AUDIO_GENERATION_ENABLED must be explicitly enabled after audition.")
            spec = speech_spec(recording.text, recording.owner_id)
        if recording.status != "pending":
            raise NarrationError("This request was already attempted. Inspect provider usage; no automatic retry.")
        if recording.created_at < timezone.now() - timedelta(days=1):
            raise NarrationError("This preparation request expired after 24 hours.")
        if spec.fingerprint != fingerprint:
            raise NarrationError("The voice, model or synthesis settings changed. Request a new recording.")
        if not settings.ELEVENLABS_API_KEY:
            raise NarrationError("Set ELEVENLABS_API_KEY on the server.")
        if (on_demand or not recording.target_group) and (
            budget.reserved_characters + len(spec.text) > settings.FRENCH_AUDIO_CHARACTER_BUDGET
        ):
            raise NarrationError("The lifetime character ceiling is exhausted or zero.")
        if not on_demand:
            expire_recordings(timezone.now())
        budget.reserved_characters += len(spec.text)
        if recording.target_group and not on_demand:
            budget.sample_claimed = True
        budget.save(update_fields=["reserved_characters", "sample_claimed"])
        recording.status = "working"
        recording.lease_until = timezone.now() + RECORDING_LEASE
        recording.save(update_fields=["status", "lease_until"])
    # Commit the spend reservation before networking: a crash must not refund it.
    claim = FrenchNarration.objects.filter(pk=fingerprint, status="working", created_at=recording.created_at)
    finished = threading.Event()
    saved = False
    timing = []
    try:
        threading.Thread(target=_renew_recording, args=(claim, finished), daemon=True).start()
        if recording.target_group:
            audio, timing = synthesize(spec, timing=True)
        else:
            audio = synthesize(spec)
        _save_recording(claim, recording, spec, audio, timing)
        saved = True
        return True
    except PreSynthesisRejection:
        if recording.target_group and not on_demand:
            with transaction.atomic():
                budget = FrenchNarrationBudget.objects.select_for_update().get(pk=1)
                # Persist the proof and release its unbilled slot together, never on generic failures.
                changed = claim.filter(target_group=SAMPLE_GROUP).update(status="plan_denied", lease_until=None)
                if changed:
                    budget.sample_claimed = False
                    budget.save(update_fields=["sample_claimed"])
        raise
    except (DatabaseError, InterfaceError) as exc:
        logger.error("Audio save failed error=%s", type(exc).__name__)
        if not connection.in_atomic_block:
            connection.close()
        raise NarrationError("Sauvegarde de l’audio non confirmée. Vérifiez la consommation ElevenLabs.") from exc
    finally:
        finished.set()
        if not saved:
            # A late failure must never release a newer attempt for the same text.
            claim.update(status="failed", lease_until=None)


def _save_recording(claim, recording, spec, audio, timing):
    if recording.target_group:
        with transaction.atomic():
            if not claim.update(status="ready", lease_until=None):
                raise NarrationError("La demande a expiré ou a été supprimée. Aucun audio enregistré.")
            EO3Narration.objects.update_or_create(
                fingerprint=spec.fingerprint,
                defaults={
                    "group": recording.target_group, "voice_id": spec.voice_id,
                    "model_id": spec.model_id, "audio": audio, "timing": timing,
                },
            )
            if recording.owner_id is not None:
                # Keep earlier owner-bound takes playable instead of wasting their paid generation.
                superseded = FrenchNarration.objects.filter(
                    owner_id=recording.owner_id, target_group=recording.target_group, status="ready",
                ).exclude(pk=recording.pk)
                superseded.update(status="superseded")
        return
    # A deleted account must not resurrect a private recording.
    if not claim.update(audio=audio, status="ready", lease_until=None):
        raise NarrationError("The request was deleted during generation; no recording was saved.")
