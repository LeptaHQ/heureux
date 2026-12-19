from __future__ import annotations

from threading import Event, Thread
from unittest.mock import patch

from django.db import IntegrityError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature, tag
from django.urls import reverse
from django.utils import timezone

from study.accounts.services import _recovery_code_digest, generate_recovery_codes
from study.models import AccountRecoveryCode, Annotation, AnnotationKind, PersonalWritingResponse
from study.views.account import ACCOUNT_EXPORT_VERSION

from . import factories


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AccountReliabilityTests(TestCase):
    def test_export_preserves_owned_writing_answers_and_annotation_state(self):
        owner = factories.make_user("export-owner")
        other = factories.make_user("export-other")
        sujet = factories.make_writing_sujet(is_active=False)
        answer = PersonalWritingResponse.objects.create(user=owner, sujet=sujet, body="My revised model")
        PersonalWritingResponse.objects.create(
            user=other, sujet=sujet, body="Another learner's edit",
        )
        prompt = factories.make_response().prompts.get()
        note = Annotation.objects.create(
            user=owner, kind=AnnotationKind.NOTE, body="My note",
            source_prompt=prompt, completed_at=timezone.now(), study_later=True,
        )
        Annotation.objects.create(
            user=other, kind=AnnotationKind.NOTE, body="Another learner's note",
        )
        before_answers = list(PersonalWritingResponse.objects.order_by("pk").values())
        before_annotations = list(Annotation.objects.order_by("pk").values())
        self.client.force_login(owner)

        response = self.client.get(reverse("study:export_account"))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["version"], ACCOUNT_EXPORT_VERSION)
        self.assertNotIn("writing_response_overrides", payload)
        self.assertEqual(payload["personal_writing_responses"], [
            {
                "part": sujet.task.part.slug,
                "task": sujet.task.slug,
                "sujet": sujet.slug,
                "body": answer.body,
                "created_at": answer.created_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "updated_at": answer.updated_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            }
        ])
        self.assertEqual(len(payload["annotations"]), 1)
        exported_note = payload["annotations"][0]
        self.assertEqual(exported_note["source_prompt_id"], prompt.pk)
        self.assertIsNotNone(exported_note["completed_at"])
        self.assertTrue(exported_note["study_later"])
        self.assertEqual(exported_note["id"], note.pk)
        self.assertEqual(
            list(PersonalWritingResponse.objects.order_by("pk").values()), before_answers,
        )
        self.assertEqual(
            list(Annotation.objects.order_by("pk").values()), before_annotations,
        )

    def test_inactive_account_recovery_does_not_rotate_pin_or_codes(self):
        user = factories.make_user("inactive-account")
        codes = generate_recovery_codes(user)
        user.is_active = False
        user.save(update_fields=["is_active"])
        original_password = user.password
        original_codes = list(AccountRecoveryCode.objects.filter(user=user).values())

        response = self.client.post(reverse("study:recover_account"), {
            "username": user.username,
            "recovery_code": codes[0],
            "new_pin": "654321",
            "new_pin_confirm": "654321",
        })

        self.assertContains(response, "Récupération impossible")
        self.assertNotIn("_auth_user_id", self.client.session)
        user.refresh_from_db()
        self.assertEqual(user.password, original_password)
        self.assertEqual(
            list(AccountRecoveryCode.objects.filter(user=user).values()), original_codes,
        )

    def test_failed_code_rotation_preserves_previous_codes(self):
        user = factories.make_user()
        generate_recovery_codes(user)
        previous = list(AccountRecoveryCode.objects.filter(user=user).values())
        with patch(
            "study.accounts.services.AccountRecoveryCode.objects.bulk_create",
            side_effect=IntegrityError("Recovery code collision"),
        ):
            with self.assertRaisesMessage(IntegrityError, "Recovery code collision"):
                generate_recovery_codes(user)
        self.assertEqual(
            list(AccountRecoveryCode.objects.filter(user=user).values()), previous,
        )


@skipUnlessDBFeature("has_select_for_update")
@tag("database-locking")
@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class RecoveryRotationLockTests(TransactionTestCase):
    def test_concurrent_rotations_leave_only_the_latest_code_set(self):
        user = factories.make_user()
        generate_recovery_codes(user)
        attempted, finished = Event(), Event()
        results, errors = [], []

        def observe_write(execute, sql, params, many, context):
            if "FOR UPDATE" in sql or sql.startswith("DELETE"):
                attempted.set()
            return execute(sql, params, many, context)

        def rotate():
            try:
                with connection.execute_wrapper(observe_write):
                    results.extend(generate_recovery_codes(user))
            except BaseException as exc:  # Propagate worker failures to the test runner.
                errors.append(exc)
            finally:
                connections.close_all()
                finished.set()

        worker = Thread(target=rotate)
        try:
            with transaction.atomic():
                first_codes = generate_recovery_codes(user)
                worker.start()
                self.assertTrue(attempted.wait(10), errors)
                self.assertFalse(finished.wait(0.2), errors)
        finally:
            if worker.ident is not None:
                worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertFalse(set(results) & set(first_codes))
        self.assertEqual(
            set(AccountRecoveryCode.objects.filter(user=user).values_list("token_digest", flat=True)),
            {_recovery_code_digest(code) for code in results},
        )
