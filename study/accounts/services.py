from __future__ import annotations

import ipaddress
import secrets
from datetime import timedelta

from django.conf import settings as django_settings
from django.contrib.auth import authenticate, get_user_model
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.debug import sensitive_variables

from study.accounts.permissions import ACCOUNT_ADMIN_USERNAME, is_account_admin
from study.forms import PIN_MAX_LENGTH
from study.models import (
    AccountRecoveryCode,
    Card,
    CardType,
    ContentImportState,
    LiveSimulation,
    LoginThrottle,
    PhraseTier,
    Response,
    ReviewLog,
    ReviewSession,
    Settings,
    WrittenResponseCompletion,
)
from study.catalogue.retirement import active_phrases, written_response_ids

LOGIN_WINDOW = timedelta(minutes=15)
LOGIN_LOCK = timedelta(minutes=15)
LOGIN_FAILURE_LIMIT = 5
IP_ATTEMPT_LIMIT = 30
ACCOUNT_FAILURE_LIMIT = 8
ACCOUNT_WINDOW = timedelta(hours=24)
ACCOUNT_LOCK_MAX = timedelta(hours=4)
THROTTLE_RETENTION = timedelta(days=2)
RECOVERY_CODE_COUNT = 8
RECOVERY_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
STUDY_DATA_LOCK_ID = 20341866963359064
STUDY_DATA_BATCH_SIZE = 500


def acquire_study_data_lock() -> None:
    """Serialize content imports with user deck provisioning on PostgreSQL."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                [STUDY_DATA_LOCK_ID],
            )


def provision_user_study_data(user, *, force=False) -> None:
    """Create a private deck, claiming legacy progress for the first account."""
    with transaction.atomic():
        acquire_study_data_lock()
        content_fingerprint = (
            ContentImportState.objects.filter(pk="bundled")
            .values_list("fingerprint", flat=True)
            .first()
            or ""
        )
        study_settings = Settings.objects.filter(user=user).first()
        if (
            not force
            and content_fingerprint
            and study_settings is not None
            and study_settings.provisioned_content_fingerprint
            == content_fingerprint
        ):
            ReviewSession.load(user)
            return

        is_first_user = not get_user_model().objects.exclude(pk=user.pk).exists()
        has_owned_cards = Card.objects.filter(user__isnull=False).exists()
        if is_first_user:
            written = WrittenResponseCompletion.objects.filter(user=user)
            unclaimed = WrittenResponseCompletion.objects.filter(user__isnull=True)
            unclaimed.filter(response_id__in=written.values("response_id")).delete()
            unclaimed.update(user=user)
        if is_first_user or not has_owned_cards:
            Card.objects.filter(user__isnull=True).update(user=user)
            ReviewLog.objects.filter(
                user__isnull=True,
                card__user=user,
            ).update(user=user)

            existing_settings = (
                Settings.objects.select_for_update().filter(user=user).first()
            )
            legacy_settings = (
                Settings.objects.select_for_update()
                .filter(user__isnull=True)
                .order_by("pk")
                .first()
            )
            if legacy_settings:
                if existing_settings:
                    existing_settings.new_cards_per_day = (
                        legacy_settings.new_cards_per_day
                    )
                    existing_settings.max_reviews_per_day = (
                        legacy_settings.max_reviews_per_day
                    )
                    existing_settings.save(
                        update_fields=[
                            "new_cards_per_day",
                            "max_reviews_per_day",
                        ]
                    )
                    legacy_settings.delete()
                else:
                    legacy_settings.user = user
                    legacy_settings.save(update_fields=["user"])

            existing_session = (
                ReviewSession.objects.select_for_update().filter(user=user).first()
            )
            legacy_session = (
                ReviewSession.objects.select_for_update()
                .filter(user__isnull=True)
                .order_by("pk")
                .first()
            )
            if legacy_session:
                if existing_session:
                    existing_session.current_card = legacy_session.current_card
                    existing_session.previous_card = legacy_session.previous_card
                    existing_session.previous_review = (
                        legacy_session.previous_review
                    )
                    existing_session.scope = legacy_session.scope
                    existing_session.revisit_seen_card_ids = (
                        legacy_session.revisit_seen_card_ids
                    )
                    existing_session.presentation_token = (
                        legacy_session.presentation_token
                    )
                    existing_session.save(
                        update_fields=[
                            "current_card",
                            "previous_card",
                            "previous_review",
                            "scope",
                            "revisit_seen_card_ids",
                            "presentation_token",
                            "updated_at",
                        ]
                    )
                    legacy_session.delete()
                else:
                    legacy_session.user = user
                    legacy_session.save(update_fields=["user"])

        study_settings = Settings.load(user)

        existing_responses = set(
            Card.objects.filter(
                user=user,
                card_type=CardType.SPINE,
            ).values_list("response_id", flat=True)
        )
        Card.objects.bulk_create(
            [
                Card(
                    user=user,
                    card_type=CardType.SPINE,
                    response_id=response_id,
                )
                for response_id in (
                    Response.objects.filter(is_active=True)
                    .exclude(pk__in=existing_responses)
                    .exclude(pk__in=written_response_ids())
                    .values_list("pk", flat=True)
                    .iterator(chunk_size=STUDY_DATA_BATCH_SIZE)
                )
            ],
            ignore_conflicts=True,
            batch_size=STUDY_DATA_BATCH_SIZE,
        )

        phrase_card_types = (
            (
                CardType.PHRASE_PRODUCTION,
                active_phrases().filter(is_active=True),
            ),
            (
                CardType.PHRASE_RECOGNITION,
                active_phrases().filter(
                    is_active=True,
                    tier=PhraseTier.SHARED,
                ),
            ),
        )
        for card_type, phrases in phrase_card_types:
            existing_phrases = set(
                Card.objects.filter(
                    user=user,
                    card_type=card_type,
                ).values_list("phrase_id", flat=True)
            )
            Card.objects.bulk_create(
                [
                    Card(
                        user=user,
                        card_type=card_type,
                        phrase_id=phrase_id,
                    )
                    for phrase_id in (
                        phrases.exclude(pk__in=existing_phrases)
                        .values_list("pk", flat=True)
                        .iterator(chunk_size=STUDY_DATA_BATCH_SIZE)
                    )
                ],
                ignore_conflicts=True,
                batch_size=STUDY_DATA_BATCH_SIZE,
            )

        if (
            content_fingerprint
            and study_settings.provisioned_content_fingerprint
            != content_fingerprint
        ):
            study_settings.provisioned_content_fingerprint = (
                content_fingerprint
            )
            study_settings.save(
                update_fields=["provisioned_content_fingerprint"]
            )
        ReviewSession.load(user)


def users_with_study_state():
    """Return interactive learners while leaving unrelated admin users alone."""
    learner_marker = Q(is_staff=False, is_superuser=False) & (
        Q(study_settings__isnull=False) | Q(review_session__isnull=False)
    )
    return (
        get_user_model()
        .objects.filter(
            Q(study_cards__isnull=False)
            | learner_marker
        )
        .distinct()
        .order_by("pk")
    )


def _client_address(request) -> str:
    remote_addr = request.META.get("REMOTE_ADDR", "unknown")
    candidate = None
    if django_settings.TRUST_X_FORWARDED_FOR:
        forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded_for:
            try:
                forwarded = [
                    ipaddress.ip_address(value.strip())
                    for value in forwarded_for.split(",")
                ]
                trusted_networks = [
                    ipaddress.ip_network(value)
                    for value in django_settings.TRUSTED_PROXY_CIDRS
                ]
            except ValueError:
                forwarded = []
                trusted_networks = []
            if forwarded:
                candidate = forwarded[-1]
                if trusted_networks:
                    candidate = next(
                        (
                            address
                            for address in reversed(forwarded)
                            if not any(
                                address in network
                                for network in trusted_networks
                            )
                        ),
                        None,
                    )
    if candidate is not None:
        return candidate.compressed
    try:
        return ipaddress.ip_address(remote_addr).compressed
    except ValueError:
        return "unknown"


def login_throttle_key(request, username: str, *, purpose: str = "login") -> str:
    value = f"{purpose}|{username.lower()}|{_client_address(request)}"
    return salted_hmac(
        "study.login-throttle",
        value,
        secret=django_settings.SECRET_KEY,
        algorithm="sha256",
    ).hexdigest()


def account_throttle_key(username: str, *, purpose: str = "login") -> str:
    return salted_hmac(
        "study.account-throttle",
        f"{purpose}|{username.lower()}",
        secret=django_settings.SECRET_KEY,
        algorithm="sha256",
    ).hexdigest()


def _prune_stale_throttles(now) -> None:
    LoginThrottle.objects.filter(
        updated_at__lt=now - THROTTLE_RETENTION
    ).delete()


def _locked_throttle(key_hash: str, now, *, window=LOGIN_WINDOW):
    throttle, _ = LoginThrottle.objects.select_for_update().get_or_create(
        pk=key_hash,
        defaults={"window_started_at": now},
    )
    if throttle.locked_until and throttle.locked_until > now:
        return throttle, True
    if throttle.window_started_at <= now - window:
        throttle.failures = 0
        throttle.window_started_at = now
        throttle.locked_until = None
    return throttle, False


def _record_throttled_attempt(
    throttle,
    now,
    *,
    limit=LOGIN_FAILURE_LIMIT,
    progressive=False,
) -> None:
    throttle.failures += 1
    if throttle.failures >= limit:
        lock = LOGIN_LOCK
        if progressive:
            multiplier = 2 ** (throttle.failures - limit)
            lock = min(LOGIN_LOCK * multiplier, ACCOUNT_LOCK_MAX)
        throttle.locked_until = now + lock
    throttle.save(
        update_fields=[
            "failures",
            "window_started_at",
            "locked_until",
            "updated_at",
        ]
    )


def _acquire_throttle_tiers(
    request,
    username: str,
    now,
    *,
    ip_purpose: str,
    pair_purpose: str,
    account_purpose: str,
):
    """Lock the IP, username-pair, and account throttle tiers.

    Returns ``(throttles, locked)`` where ``throttles`` is the
    ``(ip, pair, account)`` triple (or ``None`` when a tier is locked).
    """
    ip_key = login_throttle_key(request, "", purpose=ip_purpose)
    pair_key = login_throttle_key(request, username, purpose=pair_purpose)
    account_key = account_throttle_key(username, purpose=account_purpose)
    ip_throttle, ip_locked = _locked_throttle(ip_key, now)
    if ip_locked:
        return None, True
    pair_throttle, pair_locked = _locked_throttle(pair_key, now)
    if pair_locked:
        return None, True
    account_throttle, account_locked = _locked_throttle(
        account_key,
        now,
        window=ACCOUNT_WINDOW,
    )
    if account_locked:
        return None, True
    return (ip_throttle, pair_throttle, account_throttle), False


def _record_throttle_tier_failure(throttles, now) -> None:
    """Record one failed attempt across the IP/pair/account throttle tiers."""
    ip_throttle, pair_throttle, account_throttle = throttles
    _record_throttled_attempt(ip_throttle, now, limit=IP_ATTEMPT_LIMIT)
    _record_throttled_attempt(pair_throttle, now)
    _record_throttled_attempt(
        account_throttle,
        now,
        limit=ACCOUNT_FAILURE_LIMIT,
        progressive=True,
    )


@sensitive_variables("pin")
def activate_account_admin(user, pin):
    """Promote the locked Corn account and invalidate pre-admin credentials."""
    # A fresh salt revokes older sessions even when the login PIN stays the same.
    user.set_password(pin)
    user.is_staff = user.is_superuser = True
    user.save(update_fields=["password", "is_staff", "is_superuser"])
    AccountRecoveryCode.objects.filter(user=user).delete()


@transaction.atomic
def delete_learner_accounts(users):
    from study.simulation.oral_jobs import lock_simulations

    ids = list(
        users.exclude(username=ACCOUNT_ADMIN_USERNAME)
        .order_by("pk").select_for_update(no_key=True).values_list("pk", flat=True)
    )
    lock_simulations(LiveSimulation.objects.filter(user_id__in=ids))
    user_model = get_user_model()
    _, removed = user_model.objects.filter(pk__in=ids).delete()
    return removed.get(user_model._meta.label, 0)


@sensitive_variables("pin")
def authenticate_with_throttle(request, username: str, pin: str):
    """Authenticate under per-address, pair, and account-wide failure caps."""
    now = timezone.now()
    _prune_stale_throttles(now)
    with transaction.atomic():
        throttles, locked = _acquire_throttle_tiers(
            request,
            username,
            now,
            ip_purpose="login-ip",
            pair_purpose="login",
            account_purpose="login",
        )
        if locked:
            return None, True

        user = authenticate(request, username=username, password=pin)
        if user is not None:
            if (
                user.get_username() == ACCOUNT_ADMIN_USERNAME
                and not is_account_admin(user)
                and 0 < len(django_settings.ADMIN_PIN) <= PIN_MAX_LENGTH
                and not constant_time_compare(pin, django_settings.ADMIN_PIN)
            ):
                # A concurrent PIN reset or deactivation must win over promotion.
                if not get_user_model().objects.select_for_update().filter(
                    pk=user.pk, username=ACCOUNT_ADMIN_USERNAME, is_active=True, password=user.password,
                ).exists():
                    return None, False
                activate_account_admin(user, pin)
            _, pair_throttle, account_throttle = throttles
            pair_throttle.delete()
            account_throttle.delete()
            return user, False

        _record_throttle_tier_failure(throttles, now)
        return None, False


def reserve_throttled_action(key_hash: str, now=None, *, limit=LOGIN_FAILURE_LIMIT) -> bool:
    """Atomically reserve one rate-limited action; return whether it was blocked."""
    now = now or timezone.now()
    _prune_stale_throttles(now)
    with transaction.atomic():
        throttle, locked = _locked_throttle(key_hash, now)
        if locked:
            return True
        _record_throttled_attempt(throttle, now, limit=limit)
        return False


@sensitive_variables("pin")
def authorize_audio_generation(request, pin):
    from study.audio.pins import AudioPinError, require_generation_pin

    if is_account_admin(request.user):
        return
    if not django_settings.ADMIN_PIN or pin is None or pin == "":
        require_generation_pin(pin)
    now = timezone.now()
    error = None
    with transaction.atomic():
        throttles, locked = _acquire_throttle_tiers(
            request, str(request.user.pk), now,
            ip_purpose="elevenlabs-pin-ip",
            pair_purpose="elevenlabs-pin",
            account_purpose="elevenlabs-pin",
        )
        if locked:
            error = AudioPinError(
                "pin_locked",
                "Trop d'essais de code. Réessayez plus tard.",
                429,
            )
        else:
            try:
                require_generation_pin(pin)
            except AudioPinError as exc:
                error = exc
                if exc.code == "pin_invalid":
                    _record_throttle_tier_failure(throttles, now)
            else:
                _, pair_throttle, account_throttle = throttles
                pair_throttle.delete()
                account_throttle.delete()
    # Failed-attempt counters must commit before the error leaves this function.
    if error is not None:
        raise error


def _normalize_recovery_code(code: str) -> str:
    return "".join(character for character in code.upper() if character.isalnum())


def _recovery_code_digest(code: str) -> str:
    return salted_hmac(
        "study.account-recovery",
        _normalize_recovery_code(code),
        secret=django_settings.SECRET_KEY,
        algorithm="sha256",
    ).hexdigest()


def _new_recovery_code() -> str:
    raw = "".join(
        secrets.choice(RECOVERY_CODE_ALPHABET) for _ in range(12)
    )
    return "-".join(raw[index : index + 4] for index in range(0, 12, 4))


def generate_recovery_codes(user) -> list[str]:
    """Replace a learner's codes and return the one-time plaintext values."""
    codes = []
    while len(codes) < RECOVERY_CODE_COUNT:
        code = _new_recovery_code()
        if code not in codes:
            codes.append(code)
    with transaction.atomic():
        # Lock the owner even when there are no existing code rows to lock.
        get_user_model().objects.select_for_update().get(pk=user.pk)
        AccountRecoveryCode.objects.filter(user=user).delete()
        AccountRecoveryCode.objects.bulk_create(
            [
                AccountRecoveryCode(
                    user=user,
                    token_digest=_recovery_code_digest(code),
                )
                for code in codes
            ]
        )
    return codes


def reset_pin_with_recovery(
    request,
    username: str,
    recovery_code: str,
    new_pin: str,
):
    """Consume a recovery code and rotate both the PIN and recovery codes."""
    now = timezone.now()
    _prune_stale_throttles(now)
    with transaction.atomic():
        throttles, locked = _acquire_throttle_tiers(
            request,
            username,
            now,
            ip_purpose="recovery-ip",
            pair_purpose="recovery",
            account_purpose="recovery",
        )
        if locked:
            return None, [], True

        user = (
            get_user_model()
            .objects.select_for_update()
            .filter(username__iexact=username, is_active=True)
            .order_by("pk")
            .first()
        )
        recovery = None
        if user is not None:
            recovery = (
                AccountRecoveryCode.objects.select_for_update()
                .filter(
                    user=user,
                    token_digest=_recovery_code_digest(recovery_code),
                    used_at__isnull=True,
                )
                .first()
            )
        if recovery is None:
            _record_throttle_tier_failure(throttles, now)
            return None, [], False

        recovery.used_at = now
        recovery.save(update_fields=["used_at"])
        user.set_password(new_pin)
        user.save(update_fields=["password"])
        _, pair_throttle, account_throttle = throttles
        pair_throttle.delete()
        account_throttle.delete()
        codes = generate_recovery_codes(user)
        return user, codes, False
