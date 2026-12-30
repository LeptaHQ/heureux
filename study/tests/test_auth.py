from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from study.review import queue
from study.review import scheduling as srs
from study.accounts.services import (
    ACCOUNT_FAILURE_LIMIT,
    IP_ATTEMPT_LIMIT,
    STUDY_DATA_LOCK_ID,
    acquire_study_data_lock,
    generate_recovery_codes,
    login_throttle_key,
    provision_user_study_data,
    reserve_throttled_action,
    users_with_study_state,
)
from study.forms import (
    PIN_MAX_LENGTH,
    PIN_MIN_LENGTH,
    PIN_PATTERN,
    ChangePinForm,
    CurrentPinForm,
    LearnerCreationForm,
    RecoveryForm,
    UsernamePinForm,
)
from study.models import (
    AccountAccess,
    AccountRecoveryCode,
    Annotation,
    AnnotationKind,
    Card,
    CardState,
    ComprehensionAnswer,
    ComprehensionAttempt,
    ComprehensionAttemptStatus,
    CourseAttempt,
    CourseProduction,
    EO2PracticeAttempt,
    LearningLessonProgress,
    LiveSimulation,
    LoginThrottle,
    PhraseTier,
    Rating,
    ReviewLog,
    ReviewSession,
    Settings,
    StudyPageUsage,
    WrittenResponseCompletion,
    WritingSimulationAttempt,
)

from . import factories


class PinFieldTests(SimpleTestCase):
    def test_all_pin_fields_accept_letters_digits_and_longer_values(self):
        forms = (
            (UsernamePinForm(), ("pin",)),
            (LearnerCreationForm(), ("pin", "pin_confirm")),
            (ChangePinForm(None), ("current_pin", "new_pin", "new_pin_confirm")),
            (RecoveryForm(), ("new_pin", "new_pin_confirm")),
            (CurrentPinForm(None), ("current_pin",)),
        )
        for form, names in forms:
            for name in names:
                field = form.fields[name]
                for pin in ("123456", "123456789", "AbCdEf", "LongerPin123", "a" * 128):
                    with self.subTest(form=type(form).__name__, field=name, pin=pin):
                        self.assertEqual(field.clean(pin), pin)
                self.assertEqual(field.min_length, PIN_MIN_LENGTH)
                self.assertEqual(field.max_length, PIN_MAX_LENGTH)
                self.assertEqual(field.widget.attrs["inputmode"], "text")
                self.assertEqual(field.widget.attrs["pattern"], PIN_PATTERN)
                self.assertEqual(field.widget.attrs["autocapitalize"], "none")
                html = str(form[name])
                self.assertIn('minlength="6"', html)
                self.assertIn('maxlength="128"', html)
                self.assertNotIn('maxlength="6"', html)

    def test_pin_fields_reject_short_long_or_non_alphanumeric_values(self):
        field = UsernamePinForm().fields["pin"]
        for pin in ("", "12345", "abcde", "a" * 129, "12 ab6", "12ab!6", "AbCdEf\n"):
            with self.subTest(pin=pin), self.assertRaises(ValidationError):
                field.clean(pin)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AdminAccountCreationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(
            username="corn",
            password="AdminPin482731",
        )

    def test_designated_admin_can_create_a_learner_who_can_sign_in(self):
        card = factories.make_spine_card(user=None)
        self.client.force_login(self.admin)
        url = reverse("admin:auth_user_add")
        dashboard = self.client.get(reverse("study:dashboard"))
        self.assertContains(dashboard, '<span class="chip chip--sm">Admin</span>', html=True)
        self.assertContains(dashboard, f'href="{reverse("study:administration")}"')
        management = self.client.get(reverse("study:administration"))
        self.assertContains(management, f'href="{reverse("admin:auth_user_changelist")}"')
        response = self.client.post(url, {
            "username": "  Alice.Smith  ",
            "pin": "482731",
            "pin_confirm": "482731",
            "is_staff": "on",
            "is_superuser": "on",
        })

        self.assertEqual(response.status_code, 302)
        user = get_user_model().objects.get(username="alice.smith")
        self.assertNotEqual(user.password, "482731")
        self.assertTrue(user.check_password("482731"))
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.admin.pk)

        learner = Client()
        response = learner.post(reverse("study:login"), {
            "username": "ALICE.SMITH",
            "pin": "482731",
        })

        self.assertRedirects(response, reverse("study:dashboard"))
        self.assertEqual(int(learner.session["_auth_user_id"]), user.pk)
        card.refresh_from_db()
        self.assertEqual(card.user, user)

    def test_admin_creation_rejects_invalid_usernames_and_pins(self):
        factories.make_user("Alice")
        self.client.force_login(self.admin)
        for username, pin, confirmation, field in (
            ("ALICE", "482731", "482731", "username"),
            ("invalid name", "482731", "482731", "username"),
            ("new-learner", "12ab!6", "12ab!6", "pin"),
            ("new-learner", "AbCdEf", "abcdef", "pin_confirm"),
        ):
            with self.subTest(username=username, field=field):
                response = self.client.post(reverse("admin:auth_user_add"), {
                    "username": username,
                    "pin": pin,
                    "pin_confirm": confirmation,
                })
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context["adminform"].form.errors)
        self.assertEqual(get_user_model().objects.count(), 2)

    def test_select_all_previews_only_other_accounts_and_deletes_the_confirmed_set(self):
        users = get_user_model().objects
        learner = factories.make_user("old-learner")
        inactive = users.create_user(username="inactive-test", is_active=False)
        staff = users.create_superuser(username="former-admin")
        admin_card = factories.make_spine_card(user=self.admin)
        learner_card = factories.make_spine_card(user=learner)
        shared_card = factories.make_spine_card(user=None)
        self.client.force_login(self.admin)
        url = reverse("admin:auth_user_changelist")
        page = self.client.get(url)
        for user in (self.admin, learner, inactive, staff):
            self.assertContains(page, user.username)

        preview = self.client.post(url, {
            "action": "delete_selected", "index": "0", "select_across": "1",
            "_selected_action": [learner.pk],
        })
        self.assertCountEqual(preview.context["queryset"], [learner, inactive, staff])
        self.assertNotContains(preview, str(learner_card))
        self.assertEqual(users.count(), 4)

        new_learner = factories.make_user("new-learner")
        response = self.client.post(url, {
            "action": "delete_selected", "post": "yes",
            "_selected_action": [self.admin.pk, learner.pk, inactive.pk, staff.pk],
        })
        self.assertRedirects(response, url)
        self.assertCountEqual(users.all(), [self.admin, new_learner])
        self.assertTrue(Card.objects.filter(pk=admin_card.pk, user=self.admin).exists())
        self.assertTrue(Card.objects.filter(pk=shared_card.pk, user__isnull=True).exists())
        self.assertFalse(Card.objects.filter(pk=learner_card.pk).exists())

    def test_admin_can_delete_one_learner_but_cannot_remove_or_disable_corn(self):
        learner = factories.make_user("old-learner")
        self.client.force_login(self.admin)
        settings = self.client.get(reverse("study:settings", query={"section": "actions"}))
        self.assertNotContains(settings, 'id="settings-delete"')
        for url, data in (
            (reverse("admin:auth_user_delete", args=[self.admin.pk]), {"post": "yes"}),
            (reverse("admin:auth_user_change", args=[self.admin.pk]), {"username": "renamed"}),
            (reverse("study:delete_account"), {
                "current_pin": "AdminPin482731", "username_confirmation": "corn",
            }),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, data).status_code, 403)

        url = reverse("admin:auth_user_delete", args=[learner.pk])
        self.assertContains(self.client.get(url), learner.username)
        self.assertRedirects(self.client.post(url, {"post": "yes"}), reverse("admin:auth_user_changelist"))
        self.assertEqual(list(get_user_model().objects.all()), [self.admin])

    def test_managing_a_learner_changes_access_but_not_identity_or_privileges(self):
        learner = factories.make_user("learner", pin="PersonalPin123")
        self.client.force_login(self.admin)
        url = reverse("admin:auth_user_change", args=[learner.pk])
        for active in (False, True):
            data = {"username": "renamed", "is_staff": "on", "is_superuser": "on"}
            if active:
                data["is_active"] = "on"
            self.assertRedirects(self.client.post(url, data), reverse("admin:auth_user_changelist"))
            learner.refresh_from_db()
            self.assertFalse(learner.is_staff or learner.is_superuser)
            self.assertEqual(Client().login(username="learner", password="PersonalPin123"), active)

    def test_only_designated_admin_can_access_account_creation(self):
        learner = factories.make_user("existing-learner")
        staff = get_user_model().objects.create_user(username="staff", is_staff=True)
        staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="auth", codename__in=("add_user", "change_user"),
        ))
        other_admin = get_user_model().objects.create_superuser(
            username="other-admin", password="OtherAdminPin482731",
        )
        url = reverse("admin:auth_user_add")
        data = {"username": "new-learner", "pin": "482731", "pin_confirm": "482731"}
        self.assertRedirects(
            self.client.get(url), f"{reverse('study:login')}?next={url}",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.client.post(url, data).status_code, 302)

        for user in (learner, staff, other_admin):
            with self.subTest(user=user):
                client = Client()
                client.force_login(user)
                self.assertEqual(client.get(url).status_code, 403)
                self.assertEqual(client.post(url, data).status_code, 403)
                accounts = reverse("admin:auth_user_changelist")
                self.assertEqual(client.get(accounts).status_code, 403)
                self.assertEqual(client.post(accounts, {
                    "action": "delete_selected", "post": "yes", "_selected_action": [learner.pk],
                }).status_code, 403)
                dashboard = client.get(reverse("study:dashboard"))
                self.assertNotContains(dashboard, '<span class="chip chip--sm">Admin</span>', html=True)
                self.assertNotContains(dashboard, f'href="{url}"')
                self.assertNotContains(dashboard, f'href="{accounts}"')
                access = reverse("study:account_access", args=[learner.pk])
                manager = reverse("study:administration")
                self.assertNotContains(dashboard, manager)
                for path in (manager, access):
                    self.assertEqual(client.get(path).status_code, 403)
                    self.assertEqual(client.post(path, {"action": "save"}).status_code, 403)
        self.assertFalse(AccountAccess.objects.exists())
        self.assertFalse(get_user_model().objects.filter(username="new-learner").exists())

        self.client.force_login(staff)
        self.assertEqual(self.client.post(
            reverse("admin:auth_user_change", args=[staff.pk]), {"is_superuser": "on"},
        ).status_code, 403)
        self.assertEqual(self.client.post(
            reverse("admin:auth_user_password_change", args=[self.admin.pk]),
            {"password1": "DifferentAdminPin123", "password2": "DifferentAdminPin123"},
        ).status_code, 403)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AccountAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(username="corn")
        cls.user = factories.make_user("learner")
        cls.other = factories.make_user("second")
        for part in ("ee", "eo"):
            for number in (1, 2, 3):
                factories.make_task(factories.make_part(part), f"tache-{number}")

    def setUp(self):
        self.client.force_login(self.user)
        self.manager = Client()
        self.manager.force_login(self.admin)
        self.access = reverse("study:account_access", args=[self.user.pk])

    def test_usage_distinguishes_daily_learners_from_activities_and_logins(self):
        now = timezone.now()
        today = timezone.localdate(now)
        url = reverse("study:administration")
        login_only = factories.make_user("login-only")
        Client().force_login(login_only)
        factories.make_user("never")
        get_user_model().objects.filter(pk=self.other.pk).update(last_login=now - timedelta(days=40))
        for owner in (self.user, self.other, self.admin):
            Annotation.objects.create(user=owner, kind=AnnotationKind.NOTE, body="Private note", created_at=now)
        factories.make_spine_card(user=None, subject_completed_at=now)
        factories.make_spine_card(user=self.user, subject_completed_at=now)
        for days in (6, 7):
            completed = now - timedelta(days=days)
            LearningLessonProgress.objects.create(
                user=self.user, lesson_id=str(days), started_at=completed, completed_at=completed,
            )

        page = self.manager.get(url, {"days": 7, "group": "active"})
        self.assertNotContains(page, "Private note")
        self.assertNotContains(page, "Comment l’activité est-elle comptée")
        self.assertEqual(list(page.context["accounts"]), [self.user, self.other])
        self.assertEqual(
            {key: value for key, _, value, _ in page.context["metrics"]},
            {"all": 4, "active": 2, "quiet": 2, "never": 1},
        )
        usage = page.context["usage"]
        self.assertEqual(usage["today"], 2)
        self.assertEqual(usage["daily"][today - timedelta(days=6)], 1)
        self.assertEqual(usage["completed"], 2)
        self.assertEqual(usage["users"][self.user.pk].latest, Annotation.objects.get(user=self.user).updated_at)
        self.assertEqual(self.manager.get(url).context["usage"]["completed"], 3)

        profile = self.manager.get(self.access, {"days": 7})
        self.assertNotContains(profile, "Private note")
        self.assertEqual(profile.context["usage"]["today"], 2)
        self.assertEqual(profile.context["usage"]["completed"], 2)
        self.assertEqual(profile.context["learner"].usage.days, {today, today - timedelta(days=6)})
        self.assertEqual(list(self.manager.get(url, {"group": "quiet", "q": "login"}).context["accounts"]), [login_only])
        self.assertContains(self.manager.get(url, {"group": "never"}), "@never")

    def test_partial_answers_and_drafts_show_recent_use_but_no_completed_work(self):
        now = timezone.now()
        earlier = now - timedelta(hours=3)
        test = factories.make_comprehension_test()
        attempt = factories.make_comprehension_attempt(user=self.user, test=test, answered_questions=2)
        ComprehensionAttempt.objects.filter(pk=attempt.pk).update(started_at=now - timedelta(days=8))
        ComprehensionAnswer.objects.filter(attempt=attempt).update(submitted_at=earlier)
        WritingSimulationAttempt.objects.create(
            user=self.other, started_at=earlier, last_saved_at=now, deadline_at=now + timedelta(minutes=10),
            body="Private draft",
        )
        overview = self.manager.get(reverse("study:administration"), {"days": 7, "group": "active"})
        self.assertNotContains(overview, "Private draft")
        self.assertCountEqual(overview.context["accounts"], [self.user, self.other])
        usage = overview.context["usage"]
        self.assertEqual(usage["users"][self.user.pk].latest, earlier)
        self.assertEqual(usage["users"][self.other.pk].latest, now)
        self.assertEqual(usage["completed"], 0)
        self.assertEqual(usage["views"], 0)
        profile = self.manager.get(self.access, {"days": 7}).context["usage"]
        self.assertEqual(profile["daily"][timezone.localdate(earlier)], 1)
        self.assertEqual(sum(profile["daily"].values()), 1)
        self.assertEqual([area["key"] for area in profile["areas"] if area["active"]], ["comprehension"])

    def test_usage_counts_document_visits_once_per_page_and_excludes_background_requests(self):
        document = {"HTTP_SEC_FETCH_DEST": "document"}
        page = reverse("study:expression")
        self.client.get(page, **document)
        self.client.get(page, **document)
        self.client.get(reverse("study:dashboard"), **document)
        self.client.get(page, HTTP_SEC_FETCH_DEST="empty")
        self.client.get(page, HTTP_X_REQUESTED_WITH="fetch", **document)
        self.client.get(page, HTTP_SEC_PURPOSE="prefetch", **document)
        self.manager.get(page, **document)
        self.assertEqual(self.client.get(reverse("study:administration"), **document).status_code, 403)
        self.assertEqual(StudyPageUsage.objects.count(), 2)
        self.assertEqual(self.user.study_page_usage.get(area="expression").views, 2)
        report = self.manager.get(reverse("study:administration")).context["usage"]
        self.assertEqual(report["views"], 3)
        self.assertEqual(report["today"], 1)
        self.assertEqual(report["completed"], 0)
        self.assertEqual(
            {area["key"]: area["views"] for area in report["areas"] if area["views"]},
            {"general": 1, "expression": 2},
        )
        self.assertEqual(report["users"][self.user.pk].latest, self.user.study_page_usage.get(area="general").last_seen_at)
        profile = self.manager.get(self.access).context["usage"]
        self.assertEqual(profile["today"], 2)
        self.assertEqual(len(profile["users"][self.user.pk].days), 1)
        export = self.client.get(reverse("study:export_account")).json()
        self.assertEqual(sum(row["views"] for row in export["study_page_usage"]), 3)

    def test_usage_groups_simulation_pages_even_when_they_share_practice_urls(self):
        test = factories.make_comprehension_test()
        attempt = factories.make_comprehension_attempt(user=self.user, test=test)
        attempt.is_simulation = True
        attempt.save(update_fields=["is_simulation"])
        for url in (
            reverse("study:eo_tache_two_live"),
            reverse("study:comprehension_question", args=[test.slug, attempt.pk, 1]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url, HTTP_SEC_FETCH_DEST="document").status_code, 200)
        report = self.manager.get(self.access).context["usage"]
        self.assertEqual(
            {area["key"]: area["views"] for area in report["areas"] if area["views"]},
            {"simulation": 2},
        )

    def test_usage_counts_completed_work_without_duplicate_transcripts_or_legacy_cards(self):
        now = timezone.now()
        LearningLessonProgress.objects.create(user=self.user, lesson_id="started")
        for status in ("completed", "abandoned"):
            CourseAttempt.objects.create(
                user=self.user, mode="practice", lesson_id="exercise", snapshot={}, status=status, submitted_at=now,
            )
        CourseProduction.objects.create(user=self.user, lesson_id="essay", task_snapshot={}, body="Private essay")
        written = factories.make_theme("written", task=factories.make_task(factories.make_part("ee")))
        card = factories.make_spine_card(user=self.user, theme=written, subject_completed_at=now)
        WrittenResponseCompletion.objects.create(user=self.user, response=card.response, completed_at=now)
        test = factories.make_comprehension_test()
        factories.make_comprehension_attempt(user=self.user, test=test, answered_questions=1)
        for simulation in (False, True):
            ComprehensionAttempt.objects.create(
                user=self.user, test=test, status=ComprehensionAttemptStatus.COMPLETED,
                completed_at=now, is_simulation=simulation,
            )
        saved = LiveSimulation.objects.create(user=self.user, rows=[])
        EO2PracticeAttempt.objects.create(user=self.user, attempt=saved.pk, vocal=True, live_simulation=saved)
        LiveSimulation.objects.create(user=self.user, rows=[])

        page = self.manager.get(self.access)
        self.assertNotContains(page, "Private essay")
        self.assertEqual(
            {area["key"]: area["completed"] for area in page.context["usage"]["areas"] if area["completed"]},
            {"learning": 2, "expression": 1, "comprehension": 1, "simulation": 3},
        )
        saved.delete()
        self.assertEqual(self.manager.get(self.access).context["usage"]["completed"], 7)

    def test_create_with_selected_grants_and_reject_invalid_pin(self):
        url = reverse("study:administration")
        data = {
            "username": "NewLearner", "pin": "482731", "pin_confirm": "482732", "action": "save",
            "comprehension": "on", "expression": "on", "sim_expression": "on",
            "ce": "on", "ee": "on", "ee2": "on", "sim_eo": "on", "sim_eo3": "on", "is_staff": "on",
        }
        invalid = self.manager.post(url, data)
        self.assertIn("pin_confirm", invalid.context["creation"].errors)
        self.assertFalse(AccountAccess.objects.exists())
        data["pin_confirm"] = data["pin"]
        response = self.manager.post(url, data)
        learner = get_user_model().objects.get(username="newlearner")
        self.assertRedirects(response, reverse("study:account_access", args=[learner.pk]))
        self.assertFalse(learner.is_staff)
        self.assertTrue(learner.check_password(data["pin"]))
        self.assertFalse(learner.feature_access.learn)
        self.assertEqual(learner.feature_access.modes, ["ecrite"])
        self.assertEqual(learner.feature_access.task_slugs("ee"), ["tache-2"])
        self.assertEqual(learner.feature_access.task_slugs("eo", simulation=True), ["tache-3"])
        self.assertEqual(int(self.manager.session["_auth_user_id"]), self.admin.pk)

    def test_changes_apply_to_existing_sessions_without_affecting_peers_or_admin(self):
        session = self.client.session
        session["_auth_user_backend"] = "django.contrib.auth.backends.ModelBackend"
        session.save()
        home = reverse("study:dashboard")
        hubs = [reverse(f"study:{name}") for name in ("learn", "expression", "comprehension_hub", "simulation")]
        initial = self.client.get(home)
        for url in hubs:
            self.assertContains(initial, f'href="{url}"')
        self.assertFalse(AccountAccess.objects.exists())
        self.assertEqual(self.manager.post(self.access, {}).status_code, 400)
        self.assertEqual(self.manager.post(
            reverse("study:account_access", args=[self.admin.pk]), {"action": "save"},
        ).status_code, 404)
        self.assertRedirects(self.manager.post(self.access, {"action": "save"}), self.access)
        restricted = self.client.get(home)
        other = Client()
        other.force_login(self.other)
        for url in hubs:
            self.assertNotContains(restricted, f'href="{url}"')
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(other.get(url).status_code, 200)
        self.assertEqual(self.client.get(reverse("study:stats")).context["total_activity"], 0)
        self.assertEqual(self.client.get(reverse("study:search"), {"q": "test"}).context["result_count"], 0)
        self.assertTrue(self.client.get(reverse("study:review_next")).json()["done"])
        self.assertEqual(self.client.get(reverse("study:settings")).status_code, 200)
        self.assertEqual(AccountAccess.objects.get().user, self.user)

    def test_pausing_learn_hides_lessons_notes_and_activity_without_erasing_them(self):
        lesson = reverse("study:course_lesson", args=["a1-foundations"])
        LearningLessonProgress.objects.create(user=self.user, lesson_id="a1-foundations", completed_at=timezone.now())
        Annotation.objects.create(
            user=self.user, kind=AnnotationKind.NOTE, source_path=lesson, body="Une note de cours",
        )
        access = AccountAccess.objects.create(user=self.user, learn=False)
        home = self.client.get(reverse("study:dashboard"))
        self.assertNotContains(home, reverse("study:learn"))
        self.assertContains(home, reverse("study:expression"))
        self.assertContains(home, reverse("study:comprehension_hub"))
        self.assertEqual(self.client.get(lesson).status_code, 403)
        self.assertEqual(self.client.get(reverse("study:learn_lesson", args=["grammar-articles-gender"])).status_code, 403)
        for name in ("course_lesson_progress", "course_practice", "course_production_create"):
            with self.subTest(route=name):
                self.assertEqual(self.client.post(reverse(f"study:{name}", args=["a1-foundations"])).status_code, 403)
        self.assertEqual(self.client.get(reverse("study:annotations_for_source"), {"source_path": lesson}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("study:notes_overview")), "Une note de cours")
        self.assertEqual(self.client.get(reverse("study:stats")).context["total_activity"], 0)
        access.learn = True
        access.save()
        self.assertContains(self.client.get(reverse("study:notes_overview")), "Une note de cours")
        self.assertEqual(self.client.get(reverse("study:stats")).context["total_activity"], 2)

    def test_section_switches_gate_checked_children_independently_for_each_column(self):
        access = AccountAccess.objects.create(user=self.user, expression=False, sim_comprehension=False)
        home = self.client.get(reverse("study:dashboard"))
        self.assertNotContains(home, 'data-home-destination="expression"')
        self.assertContains(home, 'data-home-destination="comprehension"')
        simulation = self.client.get(reverse("study:simulation"))
        for part in ("ee", "eo"):
            self.assertContains(simulation, reverse("study:simulation_track", args=[part]))
            self.assertEqual(self.client.get(reverse("study:task_detail", args=[part, "tache-2"])).status_code, 403)
        for name in ("reading_simulation", "listening_simulation"):
            url = reverse(f"study:{name}")
            self.assertNotContains(simulation, url)
            self.assertEqual(self.client.get(url).status_code, 403)

        access.expression, access.comprehension = True, False
        access.sim_expression, access.sim_comprehension = False, True
        access.save()
        simulation = self.client.get(reverse("study:simulation"))
        self.assertContains(simulation, reverse("study:reading_simulation"))
        self.assertContains(simulation, reverse("study:listening_simulation"))
        self.assertNotContains(simulation, reverse("study:simulation_track", args=["ee"]))
        for name in ("comprehension_overview", "comprehension_oral_overview", "ee3_subject_picker", "eo2_topic_picker"):
            with self.subTest(route=name):
                self.assertEqual(self.client.get(reverse(f"study:{name}")).status_code, 403)
        self.assertContains(self.client.get(reverse("study:expression")), reverse("study:part_detail", args=["ee"]))
        access.sim_comprehension = False
        access.save()
        self.assertEqual(self.client.get(reverse("study:simulation")).status_code, 403)
        self.assertNotContains(self.client.get(reverse("study:notes_overview")), reverse("study:comprehension_notes", args=["ecrite"]))

    def test_practice_and_simulation_tasks_have_separate_links_and_route_checks(self):
        self.manager.post(self.access, {
            "comprehension": "on", "expression": "on", "sim_comprehension": "on", "sim_expression": "on",
            "action": "save", "ee": "on", "ee1": "on", "eo3": "on", "co": "on",
            "sim_ee": "on", "sim_ee3": "on", "sim_eo": "on", "sim_eo2": "on", "sim_ce": "on",
        })
        written = self.client.get(reverse("study:part_detail", args=["ee"]))
        self.assertContains(written, reverse("study:task_detail", args=["ee", "tache-1"]))
        self.assertNotContains(written, reverse("study:task_detail", args=["ee", "tache-3"]))
        track = self.client.get(reverse("study:simulation_track", args=["ee"]))
        self.assertContains(track, reverse("study:ee3_subject_picker"))
        self.assertNotContains(track, reverse("study:ee1_subject_picker"))
        self.assertNotContains(self.client.get(reverse("study:expression")), reverse("study:part_detail", args=["eo"]))
        self.assertNotContains(self.client.get(reverse("study:simulation")), reverse("study:listening_simulation"))
        for name, args in (
            ("task_detail", ["ee", "tache-3"]), ("task_browse", ["eo", "tache-3"]),
            ("ee3_audio_playlist", [1]), ("offline_theme", ["ee", "tache-2", "theme"]),
            ("ee1_subject_picker", []), ("eo3_topic_picker", []), ("listening_simulation", []),
        ):
            with self.subTest(route=name):
                self.assertEqual(self.client.get(reverse(f"study:{name}", args=args)).status_code, 403)
        for name, args in (
            ("ee1_simulation_start", []), ("eo_tache_three_live_token", []),
            ("edit_response", ["ee", "tache-3", 1]), ("subject_completion", ["eo", "tache-3", 1]),
        ):
            with self.subTest(route=name):
                self.assertEqual(self.client.post(reverse(f"study:{name}", args=args)).status_code, 403)

    def test_saved_review_switches_to_an_allowed_task_after_access_changes(self):
        part = factories.make_part("eo")
        task = factories.make_task(part, "tache-3")
        theme = factories.make_theme("session-3", task=task)
        card = factories.make_spine_card(theme=theme, user=self.user)
        self.client.get(reverse("study:task_review", args=["eo", "tache-2"]))
        self.assertEqual(ReviewSession.load(self.user).scope["task"], "tache-2")
        AccountAccess.objects.create(user=self.user, eo2=False)
        reopened = self.client.get(reverse("study:review"))
        self.assertEqual(reopened.context["scope"], {"kind": "spine"})
        self.assertEqual(self.client.get(reverse("study:review_next")).json()["card_id"], card.pk)

    def test_shared_vocabulary_only_links_back_to_allowed_tests(self):
        reading = factories.make_comprehension_test(question_count=1)
        listening = factories.make_comprehension_test(mode="orale", question_count=1)
        phrase = factories.make_phrase(tier=PhraseTier.COMPREHENSION)
        phrase.source_questions.add(reading.questions.get(), listening.questions.get())
        factories.make_phrase_card(phrase=phrase, user=self.user, needs_revisit=True)
        AccountAccess.objects.create(user=self.user, ce=False)
        revisit = self.client.get(reverse("study:revisit_list"))
        self.assertContains(revisit, reverse("study:comprehension_oral_test_vocabulary", args=[listening.slug]))
        next_url = reverse("study:review_next")
        self.assertTrue(self.client.get(next_url, {"kind": "vocab", "test": reading.slug}).json()["done"])
        back = self.client.get(next_url, {"kind": "vocab"}).json()["back_html"]
        self.assertIn(reverse("study:comprehension_oral_question_study", args=[listening.slug, 1]), back)
        self.assertNotIn(reverse("study:comprehension_question_study", args=[reading.slug, 1]), back)

    def test_disabled_task_is_absent_from_search_review_notes_and_downloads(self):
        task = factories.make_task(factories.make_part("eo"), "tache-3")
        theme = factories.make_theme("hidden", task=task)
        card = factories.make_spine_card(theme=theme, user=self.user)
        prompt = card.response.prompts.first()
        Annotation.objects.create(user=self.user, task=task, kind=AnnotationKind.NOTE, body="Mon ancienne note")
        AccountAccess.objects.create(user=self.user, eo3=False)
        search = self.client.get(reverse("study:search"), {"q": prompt.text})
        self.assertEqual(search.context["prompt_result_count"], 0)
        self.assertTrue(self.client.get(reverse("study:review_next"), {"kind": "spine"}).json()["done"])
        self.assertNotContains(self.client.get(reverse("study:notes_overview")), "Mon ancienne note")
        stats = self.client.get(reverse("study:stats"))
        self.assertEqual(stats.context["total_activity"], 0)
        self.assertNotContains(stats, reverse("study:task_stats", args=["eo", "tache-3"]))
        self.assertNotContains(self.client.get(reverse("study:offline_library")), "/hors-ligne/orale/tache-3/")
        AccountAccess.objects.update(eo3=True)
        self.assertContains(self.client.get(reverse("study:notes_overview")), "Mon ancienne note")
        self.assertEqual(self.client.get(reverse("study:review_next")).json()["card_id"], card.pk)


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    ADMIN_PIN="FixtureGenerationPin123",
)
class AccountAdminActivationTests(TestCase):
    def activate(self, code="FixtureGenerationPin123", pin="FreshAdminPin482731", confirmation=None, **options):
        command = "study.management.commands.activate_account_admin"
        with (
            patch(f"{command}.sys.stdin.isatty", return_value=True),
            patch(f"{command}.getpass.getpass", side_effect=[code, pin, pin if confirmation is None else confirmation]),
        ):
            call_command("activate_account_admin", **options)

    def test_configured_pin_activates_corn_on_first_successful_account_login_only(self):
        user = factories.make_user("corn", pin="PersonalPin123")
        learner = factories.make_user("learner")
        generate_recovery_codes(user)
        previous_session = Client()
        previous_session.force_login(user)
        login = reverse("study:login")
        accounts = reverse("admin:auth_user_changelist")
        self.assertEqual(previous_session.get(accounts).status_code, 403)
        self.client.post(login, {"username": "Corn", "pin": "FixtureGenerationPin123"})
        user.refresh_from_db()
        self.assertFalse(user.is_staff)
        self.assertNotIn("_auth_user_id", self.client.session)

        response = self.client.post(login, {"username": "Corn", "pin": "PersonalPin123", "next": accounts})
        self.assertRedirects(response, accounts)
        user.refresh_from_db()
        self.assertTrue(user.is_staff and user.is_superuser)
        self.assertTrue(user.check_password("PersonalPin123"))
        self.assertFalse(AccountRecoveryCode.objects.filter(user=user).exists())
        self.assertRedirects(previous_session.get(accounts), f"{login}?next={accounts}", fetch_redirect_response=False)
        learner.refresh_from_db()
        self.assertFalse(learner.is_staff or learner.is_superuser)

        generate_recovery_codes(user)
        second = Client()
        second.post(login, {"username": "corn", "pin": "PersonalPin123"})
        self.assertEqual(self.client.get(accounts).status_code, 200)
        self.assertTrue(AccountRecoveryCode.objects.filter(user=user).exists())

    def test_automatic_activation_requires_a_configured_pin_and_the_active_designated_account(self):
        user = factories.make_user("corn", pin="PersonalPin123")
        learner = factories.make_user("learner", pin="PersonalPin123")
        for account, code in (
            (user, ""), (user, "x" * 129), (user, "PersonalPin123"), (learner, "FixtureGenerationPin123"),
        ):
            with self.subTest(username=account.username, configured=bool(code)), self.settings(ADMIN_PIN=code):
                client = Client()
                response = client.post(reverse("study:login"), {"username": account.username, "pin": "PersonalPin123"})
                self.assertRedirects(response, reverse("study:dashboard"))
                self.assertEqual(client.get(reverse("admin:index")).status_code, 403)
        user.is_active = False
        user.save(update_fields=["is_active"])
        self.client.post(reverse("study:login"), {"username": "corn", "pin": "PersonalPin123"})
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(get_user_model().objects.filter(is_staff=True).exists())

    def test_activation_rotates_credentials_for_the_existing_designated_account(self):
        user = factories.make_user("corn", pin="LearnerPin123")
        learner = factories.make_user("learner")
        generate_recovery_codes(user)
        self.client.force_login(user)
        url = reverse("admin:index")
        self.assertEqual(self.client.get(url).status_code, 403)

        output = StringIO()
        self.activate(stdout=output)

        user.refresh_from_db()
        self.assertNotIn("FreshAdminPin482731", output.getvalue())
        self.assertNotIn("FixtureGenerationPin123", output.getvalue())
        self.assertFalse(user.check_password("LearnerPin123"))
        self.assertFalse(user.check_password("FixtureGenerationPin123"))
        self.assertFalse(AccountRecoveryCode.objects.filter(user=user).exists())
        self.assertTrue(get_user_model().objects.filter(pk=learner.pk).exists())
        self.assertRedirects(
            self.client.get(url), f"{reverse('study:login')}?next={url}",
            fetch_redirect_response=False,
        )
        response = self.client.post(reverse("study:login"), {
            "username": "Corn", "pin": "FreshAdminPin482731", "next": url,
        })
        self.assertRedirects(response, url)
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def test_activation_requires_an_existing_user_and_distinct_confirmed_credentials(self):
        learner = factories.make_user("learner")
        with self.assertRaisesMessage(CommandError, "No active account"):
            self.activate(delete_other_users=True)
        self.assertTrue(get_user_model().objects.filter(pk=learner.pk).exists())

        user = factories.make_user("corn", pin="ExistingLearnerPin123")
        with self.settings(ADMIN_PIN=""), self.assertRaisesMessage(CommandError, "Set ADMIN_PIN"):
            self.activate()
        for entered, error in (
            ({"code": "IncorrectCode"}, "Incorrect ADMIN_PIN"),
            ({"pin": "FixtureGenerationPin123"}, "must differ from ADMIN_PIN"),
            ({"pin": "ExistingLearnerPin123"}, "must differ from the current account PIN"),
            ({"confirmation": "DifferentPin123"}, "PINs do not match"),
        ):
            with self.subTest(error=error):
                with self.assertRaisesMessage(CommandError, error):
                    self.activate(**entered)
        user.refresh_from_db()
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.check_password("ExistingLearnerPin123"))

    def test_initial_cleanup_keeps_corn_and_shared_content_and_deletes_all_other_accounts(self):
        user_model = get_user_model()
        admin = factories.make_user("corn")
        learner = factories.make_user("old-learner")
        user_model.objects.create_superuser(username="other-admin")
        user_model.objects.create_user(username="inactive-test", is_active=False)
        admin_card = factories.make_spine_card(user=admin)
        learner_card = factories.make_spine_card(user=learner)
        shared_card = factories.make_spine_card(user=None)
        output = StringIO()

        self.activate(delete_other_users=True, stdout=output)

        self.assertEqual(list(user_model.objects.values_list("pk", flat=True)), [admin.pk])
        admin.refresh_from_db()
        self.assertTrue(admin.is_superuser)
        self.assertTrue(Card.objects.filter(pk=admin_card.pk, user=admin).exists())
        self.assertTrue(Card.objects.filter(pk=shared_card.pk, user__isnull=True).exists())
        self.assertFalse(Card.objects.filter(pk=learner_card.pk).exists())
        self.assertIn("Deleted 3 other account(s).", output.getvalue())

    @patch("study.management.commands.activate_account_admin.sys.stdin.isatty", return_value=False)
    @patch("study.management.commands.activate_account_admin.getpass.getpass")
    def test_activation_cannot_use_an_unmasked_terminal(self, prompt, isatty):
        with self.assertRaisesMessage(CommandError, "interactive terminal"):
            call_command("activate_account_admin")
        prompt.assert_not_called()


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"]
)
class AuthenticationTests(TestCase):
    def test_postgres_study_data_lock_serializes_import_and_provisioning(self):
        cursor = MagicMock()
        mocked_connection = MagicMock(vendor="postgresql")
        mocked_connection.cursor.return_value.__enter__.return_value = cursor

        with patch("study.accounts.services.connection", mocked_connection):
            acquire_study_data_lock()

        cursor.execute.assert_called_once_with(
            "SELECT pg_advisory_xact_lock(%s)",
            [STUDY_DATA_LOCK_ID],
        )

    def test_private_pages_redirect_to_login(self):
        response = self.client.get(reverse("study:dashboard"))
        self.assertRedirects(
            response,
            f"{reverse('study:login')}?next=/",
            fetch_redirect_response=False,
        )
        self.assertIn("no-store", response["Cache-Control"])
        login = self.client.get(reverse("study:login"))
        self.assertEqual(login.status_code, 200)
        self.assertNotContains(login, "recovery-codes.js")
        self.assertNotContains(login, "/compte/inscription/")

    def test_public_registration_routes_no_longer_create_accounts(self):
        for path in ("/compte/inscription/", "/register/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
                response = self.client.post(path, {
                    "username": "public-learner",
                    "pin": "482731",
                    "pin_confirm": "482731",
                })
                self.assertEqual(response.status_code, 404)
        self.assertFalse(get_user_model().objects.exists())

    def test_removed_routes_are_404_for_anonymous_visitors(self):
        for path in (
            "/login/",
            "/review/",
            "/response/1/",
            "/eo/",
            "/ee/",
            "/ce/",
            "/co/",
            "/expression/eo/",
            "/expression/ee/",
            "/comprehension/ce/",
            "/comprehension/co/",
            "/comprehension/ecrite/groupes/1/",
            "/comprehension/orale/groupes/1/",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("Location", response)

    @override_settings(DEBUG=False)
    def test_unknown_route_uses_custom_not_found_page(self):
        response = self.client.get("/chemin-introuvable/")

        self.assertEqual(response.status_code, 404)
        self.assertTemplateUsed(response, "404.html")
        self.assertContains(
            response,
            "Cette page n’existe pas",
            status_code=404,
        )
        self.assertContains(
            response,
            reverse("study:login"),
            status_code=404,
        )
        self.assertIn("no-store", response["Cache-Control"])

        self.client.force_login(factories.make_user("lost-visitor"))
        response = self.client.get("/toujours-introuvable/")

        self.assertEqual(response.status_code, 404)
        self.assertTemplateUsed(response, "404.html")
        self.assertContains(
            response,
            reverse("study:dashboard"),
            status_code=404,
        )
        self.assertContains(
            response,
            reverse("study:search"),
            status_code=404,
        )

    def test_alphanumeric_pin_login_is_case_sensitive(self):
        factories.make_user("case-sensitive-pin", pin="LongerPin123")
        response = self.client.post(
            reverse("study:login"),
            {"username": "case-sensitive-pin", "pin": "longerpin123"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertContains(response, "Connexion impossible")

    def test_login_logout_and_safe_next_redirect(self):
        user = factories.make_user("alice", pin="482731")
        response = self.client.post(
            reverse("study:login") + "?next=/progression/",
            {
                "username": "ALICE",
                "pin": "482731",
                "next": "/progression/",
            },
        )
        self.assertRedirects(
            response,
            "/progression/",
            fetch_redirect_response=False,
        )
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

        response = self.client.post(reverse("study:logout"))
        self.assertRedirects(response, reverse("study:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

        response = self.client.post(
            reverse("study:login"),
            {
                "username": "alice",
                "pin": "482731",
                "next": "https://attacker.example/",
            },
        )
        self.assertRedirects(response, reverse("study:dashboard"))

    def test_login_is_locked_after_five_failed_attempts(self):
        factories.make_user("alice", pin="482731")
        for _ in range(5):
            response = self.client.post(
                reverse("study:login"),
                {"username": "alice", "pin": "000000"},
            )
            self.assertEqual(response.status_code, 200)

        response = self.client.post(
            reverse("study:login"),
            {"username": "alice", "pin": "482731"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertContains(response, "réessayez plus tard")

    def test_login_admission_is_bounded_per_client_address(self):
        for number in range(IP_ATTEMPT_LIMIT):
            self.client.post(
                reverse("study:login"),
                {"username": f"missing{number}", "pin": "482731"},
            )
        row_count = LoginThrottle.objects.count()

        self.client.post(
            reverse("study:login"),
            {"username": "oneattempttoomany", "pin": "482731"},
        )

        self.assertEqual(LoginThrottle.objects.count(), row_count)

    def test_account_lock_cannot_be_bypassed_with_multiple_addresses(self):
        factories.make_user("global-lock", pin="482731")
        for number in range(ACCOUNT_FAILURE_LIMIT):
            self.client.post(
                reverse("study:login"),
                {"username": "global-lock", "pin": "000000"},
                REMOTE_ADDR=f"198.51.100.{number + 1}",
            )

        response = self.client.post(
            reverse("study:login"),
            {"username": "global-lock", "pin": "482731"},
            REMOTE_ADDR="203.0.113.99",
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertContains(response, "réessayez plus tard")

    def test_successful_logins_do_not_consume_shared_address_limit(self):
        factories.make_user("successful", pin="482731")
        for _ in range(IP_ATTEMPT_LIMIT + 1):
            response = self.client.post(
                reverse("study:login"),
                {"username": "successful", "pin": "482731"},
                REMOTE_ADDR="198.51.100.40",
            )
            self.assertEqual(response.status_code, 302)
            self.client.post(reverse("study:logout"))

        request = RequestFactory().get(
            reverse("study:login"),
            REMOTE_ADDR="198.51.100.40",
        )
        throttle = LoginThrottle.objects.get(
            pk=login_throttle_key(request, "", purpose="login-ip")
        )
        self.assertEqual(throttle.failures, 0)
        self.assertIsNone(throttle.locked_until)

    def test_recovery_codes_are_displayed_once(self):
        self.client.force_login(factories.make_user("codes-user", pin="482731"))
        response = self.client.post(
            reverse("study:regenerate_recovery_codes"), {"current_pin": "482731"},
        )
        self.assertRedirects(response, reverse("study:recovery_codes"), fetch_redirect_response=False)
        codes = self.client.session["new_recovery_codes"]

        first = self.client.get(reverse("study:recovery_codes"))
        second = self.client.get(reverse("study:recovery_codes"))

        self.assertEqual(len(codes), 8)
        self.assertContains(first, codes[0])
        self.assertContains(first, "recovery-codes.js")
        self.assertNotContains(second, codes[0])

    def test_recovery_code_rotates_pin_and_all_codes(self):
        user = factories.make_user("recover-me", pin="482731")
        original_codes = generate_recovery_codes(user)
        original_digests = set(
            AccountRecoveryCode.objects.filter(user=user).values_list(
                "token_digest",
                flat=True,
            )
        )

        response = self.client.post(
            reverse("study:recover_account"),
            {
                "username": "RECOVER-ME",
                "recovery_code": original_codes[0].lower(),
                "new_pin": "Recovered731284",
                "new_pin_confirm": "Recovered731284",
            },
        )

        self.assertRedirects(
            response,
            reverse("study:recovery_codes"),
            fetch_redirect_response=False,
        )
        user.refresh_from_db()
        self.assertTrue(user.check_password("Recovered731284"))
        self.assertFalse(user.check_password("482731"))
        replacement_digests = set(
            AccountRecoveryCode.objects.filter(user=user).values_list(
                "token_digest",
                flat=True,
            )
        )
        self.assertEqual(len(replacement_digests), 8)
        self.assertFalse(original_digests & replacement_digests)

        self.client.post(reverse("study:logout"))
        reused = self.client.post(
            reverse("study:recover_account"),
            {
                "username": "recover-me",
                "recovery_code": original_codes[0],
                "new_pin": "111222",
                "new_pin_confirm": "111222",
            },
        )
        self.assertContains(reused, "Récupération impossible")

    def test_pin_change_keeps_current_session_and_invalidates_another(self):
        user = factories.make_user("pin-change", pin="482731")
        other_client = Client()
        self.client.force_login(user)
        other_client.force_login(user)

        response = self.client.post(
            reverse("study:change_pin"),
            {
                "current_pin": "482731",
                "new_pin": "ChangedPin731284",
                "new_pin_confirm": "ChangedPin731284",
            },
        )

        self.assertRedirects(
            response,
            reverse("study:settings") + "?pin_changed=1",
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.client.get(reverse("study:dashboard")).status_code,
            200,
        )
        self.assertRedirects(
            other_client.get(reverse("study:dashboard")),
            reverse("study:login") + "?next=/",
            fetch_redirect_response=False,
        )
        user.refresh_from_db()
        self.assertTrue(user.check_password("ChangedPin731284"))
        confirmation = self.client.post(
            reverse("study:regenerate_recovery_codes"),
            {"current_pin": "ChangedPin731284"},
        )
        self.assertRedirects(confirmation, reverse("study:recovery_codes"))

    def test_account_export_contains_private_data_but_no_credentials(self):
        user = factories.make_user("export-user", pin="482731")
        provision_user_study_data(user)
        task = factories.make_task()
        Annotation.objects.create(
            user=user,
            task=task,
            kind=AnnotationKind.NOTE,
            body="A private note",
            study_later=True,
        )
        self.client.force_login(user)

        response = self.client.get(reverse("study:export_account"))
        payload = response.json()

        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertEqual(payload["account"]["username"], "export-user")
        self.assertEqual(payload["annotations"][0]["body"], "A private note")
        self.assertTrue(payload["annotations"][0]["study_later"])
        body = response.content.decode()
        self.assertNotIn("password", body)
        self.assertNotIn("token_digest", body)
        self.assertNotIn(user.password, body)

    def test_account_deletion_requires_pin_and_typed_username(self):
        user = factories.make_user("delete-user", pin="482731")
        provision_user_study_data(user)
        self.client.force_login(user)

        rejected = self.client.post(
            reverse("study:delete_account"),
            {
                "current_pin": "000000",
                "username_confirmation": "delete-user",
            },
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertTrue(get_user_model().objects.filter(pk=user.pk).exists())

        deleted = self.client.post(
            reverse("study:delete_account"),
            {
                "current_pin": "482731",
                "username_confirmation": "delete-user",
            },
        )
        self.assertRedirects(
            deleted,
            reverse("study:login") + "?deleted=1",
            fetch_redirect_response=False,
        )
        self.assertFalse(get_user_model().objects.filter(pk=user.pk).exists())

    @override_settings(TRUST_X_FORWARDED_FOR=True)
    def test_throttle_uses_rightmost_address_from_trusted_proxy(self):
        factory = RequestFactory()
        first = factory.get(
            reverse("study:login"),
            REMOTE_ADDR="10.0.0.8",
            HTTP_X_FORWARDED_FOR="198.51.100.2, 203.0.113.7",
        )
        spoofed_left = factory.get(
            reverse("study:login"),
            REMOTE_ADDR="10.0.0.8",
            HTTP_X_FORWARDED_FOR="192.0.2.99, 203.0.113.7",
        )
        other_client = factory.get(
            reverse("study:login"),
            REMOTE_ADDR="10.0.0.8",
            HTTP_X_FORWARDED_FOR="198.51.100.2, 203.0.113.8",
        )

        self.assertEqual(
            login_throttle_key(first, "alice"),
            login_throttle_key(spoofed_left, "alice"),
        )
        self.assertNotEqual(
            login_throttle_key(first, "alice"),
            login_throttle_key(other_client, "alice"),
        )

    @override_settings(
        TRUST_X_FORWARDED_FOR=True,
        TRUSTED_PROXY_CIDRS=[
            "10.0.0.0/8",
            "173.245.48.0/20",
        ],
    )
    def test_throttle_skips_only_configured_proxy_hops(self):
        factory = RequestFactory()
        cloudflare_request = factory.get(
            reverse("study:login"),
            REMOTE_ADDR="10.0.0.8",
            HTTP_X_FORWARDED_FOR=(
                "192.0.2.99, 198.51.100.2, 173.245.48.4, 10.0.0.9"
            ),
        )
        direct_request = factory.get(
            reverse("study:login"),
            REMOTE_ADDR="10.0.0.8",
            HTTP_X_FORWARDED_FOR=(
                "192.0.2.99, 203.0.113.7, 10.0.0.9"
            ),
        )
        cloudflare_client = factory.get(
            reverse("study:login"),
            REMOTE_ADDR="198.51.100.2",
        )
        direct_client = factory.get(
            reverse("study:login"),
            REMOTE_ADDR="203.0.113.7",
        )

        self.assertEqual(
            login_throttle_key(cloudflare_request, "alice"),
            login_throttle_key(cloudflare_client, "alice"),
        )
        self.assertEqual(
            login_throttle_key(direct_request, "alice"),
            login_throttle_key(direct_client, "alice"),
        )

    @override_settings(TRUST_X_FORWARDED_FOR=False)
    def test_untrusted_forwarded_address_is_ignored(self):
        factory = RequestFactory()
        first = factory.get(
            reverse("study:login"),
            REMOTE_ADDR="203.0.113.7",
            HTTP_X_FORWARDED_FOR="192.0.2.1",
        )
        second = factory.get(
            reverse("study:login"),
            REMOTE_ADDR="203.0.113.7",
            HTTP_X_FORWARDED_FOR="192.0.2.2",
        )

        self.assertEqual(
            login_throttle_key(first, "alice"),
            login_throttle_key(second, "alice"),
        )

    def test_stale_throttle_rows_are_pruned(self):
        old = LoginThrottle.objects.create(key_hash="a" * 64)
        LoginThrottle.objects.filter(pk=old.pk).update(
            updated_at=timezone.now() - timedelta(days=3)
        )

        reserve_throttled_action("b" * 64)

        self.assertFalse(LoginThrottle.objects.filter(pk=old.pk).exists())

    def test_import_does_not_give_legacy_progress_to_an_admin(self):
        admin = get_user_model().objects.create_superuser(
            username="corn",
            password="482731",
        )
        self.client.force_login(admin)
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Settings.objects.filter(user=admin).exists())
        self.assertFalse(ReviewSession.objects.filter(user=admin).exists())

        Settings.objects.create(user=admin)

        call_command("import_content", stdout=StringIO())

        imported_card_count = Card.objects.count()
        self.assertGreater(imported_card_count, 0)
        self.assertFalse(users_with_study_state().filter(pk=admin.pk).exists())
        self.assertEqual(Card.objects.filter(user=admin).count(), 0)
        self.assertEqual(
            Card.objects.filter(user__isnull=True).count(),
            imported_card_count,
        )

        learner = get_user_model().objects.create_user(
            username="learner",
            password="482731",
        )
        provision_user_study_data(learner)

        self.assertEqual(
            Card.objects.filter(user=learner).count(),
            imported_card_count,
        )
        self.assertFalse(
            Card.objects.filter(
                user=learner,
                card_type="phrase_recog",
                phrase__tier__in=["response", "subject", "comprehension"],
            ).exists()
        )
        self.assertFalse(Card.objects.filter(user__isnull=True).exists())

    def test_legacy_claim_merges_preexisting_user_rows(self):
        part = factories.make_part("eo")
        task = factories.make_task(part, "tache-3")
        theme = factories.make_theme(task=task)
        family = factories.make_family()
        response = factories.make_response(theme=theme, family=family)
        card = Card.objects.create(card_type="spine", response=response)
        learner = get_user_model().objects.create_user(
            username="learner",
            password="482731",
        )
        Settings.objects.create(
            user=learner,
            new_cards_per_day=1,
            max_reviews_per_day=2,
        )
        Settings.objects.create(
            new_cards_per_day=33,
            max_reviews_per_day=444,
        )
        ReviewSession.objects.create(user=learner)
        ReviewSession.objects.create(
            current_card=card,
            scope={"kind": "spine"},
            presentation_token="legacy-token",
        )

        provision_user_study_data(learner)

        settings = Settings.load(learner)
        session = ReviewSession.load(learner)
        self.assertEqual(settings.new_cards_per_day, 33)
        self.assertEqual(settings.max_reviews_per_day, 444)
        self.assertEqual(session.current_card_id, card.pk)
        self.assertEqual(session.scope, {"kind": "spine"})
        self.assertEqual(session.presentation_token, "legacy-token")
        self.assertFalse(Settings.objects.filter(user__isnull=True).exists())
        self.assertFalse(ReviewSession.objects.filter(user__isnull=True).exists())

    def test_expired_ajax_session_returns_json_401(self):
        requests = (
            ("get", "study:review_next"),
            ("post", "study:review_answer"),
        )
        for method, route in requests:
            with self.subTest(route=route):
                response = getattr(self.client, method)(
                    reverse(route),
                    HTTP_X_REQUESTED_WITH="fetch",
                )
                self.assertEqual(response.status_code, 401)
                self.assertIn("session", response.json()["error"].lower())
                self.assertIn("no-store", response["Cache-Control"])
                self.assertEqual(
                    response.json()["login_url"],
                    "/compte/connexion/?next=/revision/",
                )

    def test_offline_page_never_exposes_account_details(self):
        public_shell = self.client.get(reverse("offline"))
        user = get_user_model().objects.create_user(
            username="privateuser",
            password="482731",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("offline"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, public_shell.content)
        self.assertContains(response, 'data-home-destination="expression"')
        self.assertContains(response, 'aria-label="Navigation principale"')
        for private in (user.username, "Se déconnecter", "csrfmiddlewaretoken", "data-reader-account",
                        "offline-catalogue", "offline-device", "data-audio-pin-dialog"):
            self.assertNotContains(response, private)

    def test_authenticated_pages_are_not_browser_cacheable(self):
        user = get_user_model().objects.create_user(
            username="privateuser",
            password="482731",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("study:dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"]
)
class UserProgressIsolationTests(TestCase):
    def setUp(self):
        self.part = factories.make_part("eo")
        self.task = factories.make_task(self.part, "tache-2")
        self.theme = factories.make_theme("culture", task=self.task)
        self.response = factories.make_response(theme=self.theme)
        self.phrase = factories.make_phrase()
        self.phrase.source_prompts.add(self.response.prompts.first())
        self.first = factories.make_user("first")
        self.second = factories.make_user("second")
        provision_user_study_data(self.first)
        provision_user_study_data(self.second)

    def test_each_user_gets_distinct_cards_and_queue(self):
        first_ids = set(
            Card.objects.filter(user=self.first).values_list("pk", flat=True)
        )
        second_ids = set(
            Card.objects.filter(user=self.second).values_list("pk", flat=True)
        )
        self.assertEqual(len(first_ids), 3)
        self.assertEqual(len(second_ids), 3)
        self.assertFalse(first_ids & second_ids)
        self.assertEqual(queue.queue_counts(user=self.first)["new_total"], 3)
        self.assertEqual(queue.queue_counts(user=self.second)["new_total"], 3)

    def test_review_revisit_stats_settings_session_and_undo_are_isolated(self):
        first_card = Card.objects.get(
            user=self.first,
            card_type="spine",
        )
        second_card = Card.objects.get(
            user=self.second,
            card_type="spine",
        )
        srs.review(first_card, Rating.GOOD)
        first_card.needs_revisit = True
        first_card.revisit_added_at = timezone.now()
        first_card.save(update_fields=["needs_revisit", "revisit_added_at"])
        first_settings = Settings.load(self.first)
        second_settings = Settings.load(self.second)
        first_settings.new_cards_per_day = 2
        first_settings.save(update_fields=["new_cards_per_day"])
        first_session = ReviewSession.load(self.first)
        first_session.current_card = first_card
        first_session.save(update_fields=["current_card"])

        self.assertEqual(ReviewLog.objects.filter(user=self.first).count(), 1)
        self.assertEqual(ReviewLog.objects.filter(user=self.second).count(), 0)
        self.assertEqual(
            queue.queue_counts(
                {"kind": "revisit"},
                user=self.first,
            )["revisit_total"],
            1,
        )
        self.assertEqual(
            queue.queue_counts(
                {"kind": "revisit"},
                user=self.second,
            )["revisit_total"],
            0,
        )
        self.assertEqual(first_settings.new_cards_per_day, 2)
        self.assertEqual(second_settings.new_cards_per_day, 15)
        self.assertIsNone(ReviewSession.load(self.second).current_card)
        self.assertIsNone(srs.undo_last(self.second))
        self.assertEqual(srs.undo_last(self.first), first_card)
        second_card.refresh_from_db()
        self.assertEqual(second_card.state, CardState.NEW)

    def test_reset_only_clears_logged_in_users_progress(self):
        for user in (self.first, self.second):
            StudyPageUsage.objects.create(user=user, day=timezone.localdate(), area="learning", last_seen_at=timezone.now())
        first_card = Card.objects.get(
            user=self.first,
            card_type="spine",
        )
        second_card = Card.objects.get(
            user=self.second,
            card_type="spine",
        )
        srs.review(first_card, Rating.GOOD)
        srs.review(second_card, Rating.GOOD)
        started_at = timezone.now()
        Card.objects.filter(pk__in=[first_card.pk, second_card.pk]).update(
            started_at=started_at,
            response_practice_started_at=started_at,
            subject_completed_at=started_at,
        )
        self.client.force_login(self.first)

        self.client.post(
            reverse("study:reset_progress"),
            {
                "current_pin": "123456",
                "confirmation": "REINITIALISER",
            },
        )

        first_card.refresh_from_db()
        second_card.refresh_from_db()
        self.assertEqual(first_card.state, CardState.NEW)
        self.assertNotEqual(second_card.state, CardState.NEW)
        self.assertIsNone(first_card.started_at)
        self.assertIsNone(first_card.response_practice_started_at)
        self.assertIsNone(first_card.subject_completed_at)
        self.assertEqual(second_card.started_at, started_at)
        self.assertEqual(
            second_card.response_practice_started_at,
            started_at,
        )
        self.assertEqual(second_card.subject_completed_at, started_at)
        self.assertFalse(ReviewLog.objects.filter(user=self.first).exists())
        self.assertTrue(ReviewLog.objects.filter(user=self.second).exists())
        self.assertFalse(self.first.study_page_usage.exists())
        self.assertTrue(self.second.study_page_usage.exists())

    def test_user_cannot_grade_another_users_card(self):
        other_card = Card.objects.get(
            user=self.first,
            card_type="spine",
        )
        self.client.force_login(self.second)
        session = ReviewSession.load(self.second)
        session.current_card = other_card
        session.scope = {}
        session.presentation_token = "known-token"
        session.save(
            update_fields=[
                "current_card",
                "scope",
                "presentation_token",
            ]
        )

        response = self.client.post(
            reverse("study:review_answer"),
            {
                "card_id": other_card.pk,
                "action": "correct",
                "presentation_token": "known-token",
            },
        )
        self.assertEqual(response.status_code, 404)
        other_card.refresh_from_db()
        self.assertEqual(other_card.state, CardState.NEW)
