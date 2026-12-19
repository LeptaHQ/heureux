import getpass
import sys

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables

from study.accounts.permissions import ACCOUNT_ADMIN_USERNAME
from study.accounts.services import activate_account_admin, delete_learner_accounts
from study.forms import PIN_MAX_LENGTH, PIN_RE


class Command(BaseCommand):
    help = "Activate Corn as the Heureux administrator using ADMIN_PIN."

    def add_arguments(self, parser):
        parser.add_argument(
            "--delete-other-users", action="store_true",
            help="Permanently delete all other users and their account-owned data, preserving Corn.",
        )

    @sensitive_variables()
    def handle(self, *args, **options):
        if not 0 < len(settings.ADMIN_PIN) <= PIN_MAX_LENGTH:
            raise CommandError(f"Set ADMIN_PIN to a code of up to {PIN_MAX_LENGTH} characters.")
        if sys.stdin is None or not sys.stdin.isatty():
            raise CommandError("Run this command in an interactive terminal.")
        if not constant_time_compare(getpass.getpass("ADMIN_PIN: "), settings.ADMIN_PIN):
            raise CommandError("Incorrect ADMIN_PIN.")

        pin = getpass.getpass("New PIN for the admin account: ")
        if len(pin) < 12 or not PIN_RE.fullmatch(pin):
            raise CommandError(f"Use 12 to {PIN_MAX_LENGTH} letters or digits for the account PIN.")
        if constant_time_compare(pin, settings.ADMIN_PIN):
            raise CommandError("The account PIN must differ from ADMIN_PIN.")
        if not constant_time_compare(pin, getpass.getpass("Confirm the new account PIN: ")):
            raise CommandError("The new account PINs do not match.")

        user_model = get_user_model()
        with transaction.atomic():
            user = user_model.objects.select_for_update().filter(
                username=ACCOUNT_ADMIN_USERNAME, is_active=True,
            ).first()
            if user is None:
                raise CommandError(f"No active account named {ACCOUNT_ADMIN_USERNAME}.")
            if user.check_password(pin):
                raise CommandError("The new account PIN must differ from the current account PIN.")
            activate_account_admin(user, pin)
            if options["delete_other_users"]:
                others = user_model.objects.exclude(pk=user.pk)
                count = delete_learner_accounts(others)
                if others.exists():
                    raise CommandError("Other accounts still exist. No changes were made.")

        self.stdout.write(self.style.SUCCESS(f"Admin access activated for @{user.username}."))
        if options["delete_other_users"]:
            self.stdout.write(self.style.SUCCESS(f"Deleted {count} other account(s)."))
