"""Per-recording authorization for paid ElevenLabs generation."""

import getpass
import re
import sys

from django.conf import settings
from django.utils.crypto import constant_time_compare
from django.views.debug import SafeExceptionReporterFilter
from django.views.decorators.debug import sensitive_variables

from study.accounts.permissions import is_account_admin


class AudioPinError(Exception):
    def __init__(self, code, message, status=403):
        super().__init__(message)
        self.code = code
        self.status = status


class PinExceptionReporterFilter(SafeExceptionReporterFilter):
    hidden_settings = re.compile(
        SafeExceptionReporterFilter.hidden_settings.pattern + r"|(?:^|_)PIN(?:$|_)",
        re.IGNORECASE,
    )


def generation_authorization_available(user=None):
    return (user is not None and is_account_admin(user)) or 0 < len(settings.ADMIN_PIN) <= 128


@sensitive_variables()
def require_generation_pin(pin):
    expected = settings.ADMIN_PIN
    if not expected or len(expected) > 128:
        raise AudioPinError(
            "pin_unconfigured",
            "La génération est bloquée : configurez ADMIN_PIN sur le serveur "
            "(128 caractères maximum). Les enregistrements existants restent disponibles.",
            503,
        )
    if pin is None or pin == "":
        raise AudioPinError(
            "pin_required",
            "Saisissez le code pour autoriser ce nouvel enregistrement.",
        )
    if not isinstance(pin, str) or len(pin) > 128 or not constant_time_compare(pin, expected):
        raise AudioPinError("pin_invalid", "Code incorrect.")


@sensitive_variables()
def command_generation_pin():
    if not settings.ADMIN_PIN or len(settings.ADMIN_PIN) > 128:
        require_generation_pin(None)
    if sys.stdin is None or not sys.stdin.isatty():
        raise AudioPinError(
            "pin_required",
            "Utilisez un terminal interactif pour saisir le code. "
            "Aucune nouvelle génération n'a été lancée.",
        )
    return getpass.getpass("Code : ")
