import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.conf import settings
from django.db import OperationalError, connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature, tag
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from study.catalogue.loader import _ee_word_count
from study.models import (
    AccountAccess,
    SubjectRetry,
    WritingSimulationAttempt,
    WritingSimulationAttemptStatus,
    WritingSimulationEvaluationStatus,
    WritingSujetCompletion,
)
from study.simulation import copilot_runtime, evaluation, writing_evaluation
from study.simulation.evidence import number_passages
from study.views import writing_simulation

from . import factories


class EE1SimulationTests(TestCase):
    spec = writing_simulation.SPECS[1]
    workers_account_id = "0123456789abcdef" * 2

    def setUp(self):
        self.part = factories.make_part("ee")
        self.task = factories.make_task(self.part, "tache-1")
        self.sujet = factories.make_writing_sujet(
            self.task,
            slug="invitation",
            prompt="Invitez votre amie à une fête et donnez-lui les informations utiles.",
            order=1,
        )
        self.other_sujet = factories.make_writing_sujet(
            self.task,
            slug="sortie",
            category="sorties",
            category_label="Sorties",
            prompt="Proposez une sortie à votre collègue.",
            order=2,
        )
        self.owner = factories.make_user("ee1-simulation-owner")
        self.other = factories.make_user("ee1-simulation-other")
        self.client.force_login(self.owner)

    def _setup_url(self):
        return reverse("study:ee1_simulation")

    def _start_url(self):
        return reverse("study:ee1_simulation_start")

    def _attempt_url(self, attempt):
        return reverse("study:ee1_simulation_attempt", args=[attempt.pk])

    def _retry_url(self, sujet):
        return reverse("study:subject_retry", args=["ee", self.task.slug, "writing-sujet", sujet.pk])

    def _revision(self, attempt):
        return self.client.get(self._attempt_url(attempt)).context["draft_revision"]

    def _completion_states(self, response):
        return re.findall(r'data-writing-sujet-label="[^"]*"[^>]*aria-checked="(\w+)"', response.content.decode())

    def test_subject_picker_reuses_directory_controls_and_filters_private_sessions(self):
        response = self.client.get(reverse("study:ee1_subject_picker"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["active_nav_area"], "simulation")
        self.assertContains(response, f'<a href="{reverse("study:simulation")}">Simulation</a>', html=True)
        self.assertContains(
            response, f'<a href="{reverse("study:simulation_track", args=["ee"])}">Expression écrite</a>', html=True, count=1,
        )
        self.assertContains(response, f'<strong aria-current="page">{self.task.name}</strong>', html=True)
        self.assertContains(response, "Choisir un sujet")
        self.assertContains(response, "Rechercher un sujet ou un thème")
        self.assertContains(response, "Sans séance")
        self.assertContains(response, self.sujet.prompt)
        self.assertContains(
            response,
            f'href="{reverse("study:ee1_simulation")}?sujet_id={self.sujet.pk}"',
        )
        self.assertContains(response, 'aria-label="Pratiquer :')
        self.assertContains(response, 'data-writing-sujet-completion-form')
        self.assertContains(response, "subject-progress.js")
        self.assertContains(response, 'name="theme" data-custom-select data-auto-submit')
        self.assertContains(response, 'name="etat" data-custom-select data-auto-submit')
        self.assertContains(response, 'name="tri" data-custom-select data-auto-submit')
        self.assertNotContains(response, ">Choisir</a>")
        self.assertNotContains(response, ">Choisir</button>")
        self.assertNotContains(response, ">Action<")
        fragment = self.client.get(
            reverse("study:ee1_subject_picker"),
            headers={"x-requested-with": "fetch"},
        )
        self.assertContains(fragment, 'id="ee1-topic-results"')
        self.assertNotContains(fragment, "<html")

        self.client.post(self._start_url(), {"sujet_id": str(self.sujet.pk)})
        response = self.client.get(
            reverse("study:ee1_subject_picker") + "?etat=new"
        )
        self.assertNotContains(response, self.sujet.prompt)
        self.assertContains(response, self.other_sujet.prompt)

        response = self.client.get(
            reverse("study:ee1_subject_picker") + "?q=SORTIES&tri=az"
        )
        self.assertContains(response, self.other_sujet.prompt)
        self.assertNotContains(response, self.sujet.prompt)
        self.assertEqual(response.context["directory_selection"]["order"], "az")

        self.client.force_login(self.other)
        response = self.client.get(reverse("study:ee1_subject_picker"))
        self.assertTrue(all(row["count"] == 0 for row in response.context["page"]))

    def test_subject_picker_deduplicates_equivalent_subjects_and_keeps_canonical_completion(self):
        WritingSujetCompletion.objects.create(user=self.owner, sujet=self.sujet)
        with patch(
            "study.views.writing_simulation.content_module.ee_writing_canonical_slug_by_slug",
            return_value={
                self.sujet.slug: self.sujet.slug,
                self.other_sujet.slug: self.sujet.slug,
            },
        ):
            url = reverse("study:ee1_subject_picker")
            self.client.post(self._retry_url(self.other_sujet), {"retry": "1"})
            response = self.client.get(url)
            publications = self.client.get(url, {"deduplicate": "0"})
            filtered = self.client.get(
                url, {"q": self.other_sujet.prompt, "etat": "retry"}, headers={"x-requested-with": "fetch"},
            )
            self.client.post(self._retry_url(self.sujet), {"retry": "0"})
            cleared = self.client.get(url, {"etat": "retry"})

        self.assertEqual(response.context["total"], 1)
        self.assertEqual(response.context["retry_total"], 1)
        self.assertTemplateUsed(response, "study/shared/partials/subject_deduplication_toggle.html")
        self.assertEqual(self._completion_states(response), ["true"])
        self.assertNotContains(response, self.other_sujet.prompt)
        self.assertEqual(self._completion_states(publications), ["true", "true"])
        self.assertContains(publications, f"sujet_id={self.other_sujet.pk}&amp;deduplicate=0")
        self.assertContains(
            publications,
            f'data-writing-sujet-id="{self.sujet.pk}"',
            count=2,
        )
        self.assertContains(filtered, self.other_sujet.prompt)
        self.assertNotContains(filtered, self.sujet.prompt)
        self.assertContains(publications, 'name="retry" value="0"', count=2)
        self.assertContains(cleared, "Aucun sujet")
        self.assertTrue(WritingSujetCompletion.objects.filter(user=self.owner, sujet=self.sujet).exists())

    def test_bilan_uses_private_markers_for_the_attempts_equivalent_subject(self):
        subject = dict(
            task=self.task, sujet=self.other_sujet, deadline_at=timezone.now(),
            snapshot={"prompt": self.other_sujet.prompt},
        )
        attempt = WritingSimulationAttempt.objects.create(user=self.owner, **subject)
        url = self._attempt_url(attempt)
        self.assertNotContains(self.client.get(url), 'aria-label="Progression du sujet"')
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            status=WritingSimulationAttemptStatus.SUBMITTED,
        )
        WritingSujetCompletion.objects.create(user=self.owner, sujet=self.sujet)
        SubjectRetry.objects.create(user=self.owner, sujet=self.sujet)
        with patch(
            "study.views.writing_simulation.content_module.ee_writing_canonical_slug_by_slug",
            return_value={self.other_sujet.slug: self.sujet.slug},
        ):
            bilan = self.client.get(url)
            self.assertContains(bilan, self._retry_url(self.sujet))
            self.assertContains(bilan, f'data-writing-sujet-id="{self.sujet.pk}"')
            self.assertEqual(self._completion_states(bilan), ["true"])
            self.assertContains(bilan, 'name="retry" value="0"', count=1)
            self.client.force_login(self.other)
            self.assertEqual(self.client.get(url).status_code, 404)
            other_attempt = WritingSimulationAttempt.objects.create(
                user=self.other, status=WritingSimulationAttemptStatus.SUBMITTED, **subject,
            )
            other_url = self._attempt_url(other_attempt)
            other_bilan = self.client.get(other_url)
            self.assertEqual(self._completion_states(other_bilan), ["false"])
            self.assertNotContains(other_bilan, 'name="retry" value="0"')
            self.other_sujet.is_active = False
            self.other_sujet.save(update_fields=["is_active"])
            self.assertNotContains(self.client.get(other_url), 'aria-label="Progression du sujet"')

    def test_simulation_only_keeps_history_without_practice_controls(self):
        access = AccountAccess.objects.create(user=self.owner, ee1=False)
        attempt = WritingSimulationAttempt.objects.create(
            task=self.task, sujet=self.sujet, deadline_at=timezone.now(), user=self.owner,
            snapshot={"prompt": self.sujet.prompt}, status=WritingSimulationAttemptStatus.SUBMITTED,
        )
        for url in (reverse("study:ee1_subject_picker"), self._attempt_url(attempt)):
            page = self.client.get(url)
            self.assertContains(page, self.sujet.prompt)
            self.assertNotContains(page, self._retry_url(self.sujet))
            self.assertNotContains(page, "data-writing-sujet-completion-form")
            self.assertNotContains(page, "Étudier ce sujet")
        access.sim_ee1 = False
        access.save()
        self.assertEqual(self.client.get(self._attempt_url(attempt)).status_code, 403)

    def test_subject_retry_is_private_and_independent_of_attempts(self):
        picker = reverse("study:ee1_subject_picker")
        endpoint = self._retry_url(self.sujet)
        filters = {"etat": "retry"}
        change = {"retry": "1"}
        headers = {"x-requested-with": "fetch"}
        self.assertEqual(self.client.get(endpoint).status_code, 405)
        secured = Client(enforce_csrf_checks=True)
        secured.force_login(self.owner)
        self.assertEqual(secured.post(endpoint, change).status_code, 403)
        for _ in range(2):
            self.assertEqual(
                self.client.post(endpoint, change, headers=headers).json(),
                {"key": f"writing-sujet:{self.sujet.pk}", "retry": True},
            )

        flagged = self.client.get(picker, filters, headers=headers)
        row, = flagged.context["page"]
        self.assertEqual((row["subject_id"], row["count"]), (self.sujet.pk, 0))
        self.assertContains(flagged, 'name="retry" value="0"', count=1)
        self.assertIn("private", flagged["Cache-Control"])
        self.assertNotContains(flagged, self.other_sujet.prompt)
        export = reverse("study:export_account")
        self.assertEqual([row["sujet"] for row in self.client.get(export).json()["subject_retries"]], [self.sujet.slug])

        self.client.force_login(self.other)
        self.assertContains(self.client.get(picker, filters), "Aucun sujet")
        self.client.post(endpoint, {"retry": "0"}, headers=headers)
        self.assertEqual(self.client.get(export).json()["subject_retries"], [])
        self.assertTrue(SubjectRetry.objects.filter(user=self.owner, sujet=self.sujet).exists())

    def test_filtered_picker_keeps_each_theme_together_before_pagination(self):
        for index in range(16):
            factories.make_writing_sujet(
                self.task, slug=f"message-{index}", prompt=f"Message {index:02}",
                category="sorties" if index % 2 else "invitations",
                category_label="Sorties" if index % 2 else "Invitations",
            )
        url = reverse("study:ee1_subject_picker")
        filters = {"q": "message", "etat": "new", "tri": "az"}
        first = self.client.get(url, filters)
        second = self.client.get(url, {**filters, "page": 2}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertContains(first, "data-t1-table-theme open", count=2)
        self.assertContains(second, "data-t1-table-theme open", count=1)
        self.assertContains(second, 'id="theme-sorties"')
        self.assertNotContains(second, 'id="theme-invitations"')
        self.assertEqual(
            [row["title"] for page in (first, second) for row in page.context["page"]],
            [f"Message {i:02}" for i in (*range(0, 16, 2), *range(1, 16, 2))],
        )

    def test_subject_picker_loads_progress_for_the_visible_page(self):
        for index in range(16):
            factories.make_writing_sujet(self.task, slug=f"invit-{index}", prompt=f"Événement {index:02}", order=index + 3)
        with patch.object(
            writing_simulation, "writing_sujet_progress_by_id", wraps=writing_simulation.writing_sujet_progress_by_id,
        ) as progress:
            page = self.client.get(reverse("study:ee1_subject_picker"), {"q": "evenement", "tri": "za", "page": 2})
        row, = page.context["page"]
        self.assertEqual(row["title"], "Événement 00")
        self.assertEqual(progress.call_args.args[1], {row["subject_id"]})

    @override_settings(EE1_SIMULATION_MINUTES=12)
    def test_setup_reuses_the_shared_session_page(self):
        response = self.client.get(self._setup_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["active_nav_area"], "simulation")
        self.assertContains(response, 'class="lv-studio ee1-session"')
        self.assertContains(response, "Studio écrit · EE Tâche 1")
        self.assertContains(response, 'data-step="reading" aria-current="step"')
        self.assertContains(response, "Rédaction")
        self.assertContains(response, "60–120 mots")
        self.assertContains(response, "12 min")
        self.assertContains(response, 'name="sujet_id"')

    def test_selected_subject_uses_the_study_navigation_with_simulation_destinations(self):
        next_sujet = factories.make_writing_sujet(
            self.task, slug="anniversaire", category=self.sujet.category, order=self.sujet.order + 1,
        )
        alias = factories.make_writing_sujet(
            self.task, slug="invitation-variante", category=self.sujet.category, order=self.sujet.order + 2,
        )
        with patch.object(
            writing_simulation.content_module, "ee_writing_canonical_slug_by_slug", return_value={alias.slug: self.sujet.slug},
        ):
            setup = self.client.get(self._setup_url(), {"sujet_id": self.sujet.pk})
            equivalent = self.client.get(self._setup_url(), {"sujet_id": alias.pk})
        self.assertEqual(equivalent.context["session_subject_nav"]["total"], 2)
        self.assertEqual(equivalent.context["session_subject_nav"]["choices"][0]["label"], alias.prompt)
        for component in ("task_breadcrumb", "subject_back", "subject_navigation"):
            self.assertTemplateUsed(setup, f"study/expression/partials/{component}.html")
        nav = setup.context["session_subject_nav"]
        self.assertEqual((nav["position"], nav["total"]), (1, 2))
        self.assertIsNone(nav["previous"])
        self.assertEqual(nav["next"]["url"], reverse("study:ee1_simulation", query={"sujet_id": next_sujet.pk}))
        self.assertContains(setup, 'data-short-label="Sujet 1 sur 2"')
        self.assertNotContains(setup, self.other_sujet.prompt)
        self.assertEqual(
            setup.context["session_back_url"], reverse("study:ee1_subject_picker", query={"theme": self.sujet.category}),
        )
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        legacy = {key: value for key, value in attempt.snapshot.items() if key != "category"}
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(snapshot=legacy)
        with patch.object(
            writing_simulation.content_module, "ee_writing_canonical_slug_by_slug", return_value={alias.slug: self.sujet.slug},
        ):
            self.assertEqual(self.client.get(self._attempt_url(attempt)).context["session_subject_nav"], nav)

    def test_theme_arrows_keep_the_simulator_and_publication_setting_on_setup_and_attempt(self):
        start = self.client.get(self._setup_url(), {"sujet_id": self.sujet.pk, "deduplicate": "0"})
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        saved = self.client.get(self._attempt_url(attempt), {"deduplicate": "0"})
        target = reverse("study:ee1_simulation", query={"sujet_id": self.other_sujet.pk, "deduplicate": "0"})
        for page in (start, saved):
            self.assertEqual(page.context["session_subject_nav"]["total"], 1)
            self.assertNotIn("previous", page.context["theme_navigation"])
            self.assertEqual(page.context["theme_navigation"]["next"]["url"], target)
            self.assertContains(page, "prompt-nav__link--theme", count=1)
        following = self.client.get(target)
        self.assertNotIn("next", following.context["theme_navigation"])
        self.assertEqual(following.context["theme_navigation"]["previous"]["url"], start.wsgi_request.get_full_path())

    def test_saved_sessions_match_the_selected_subject_and_can_only_be_deleted_by_the_owner(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        mine = WritingSimulationAttempt.objects.get(user=self.owner)
        sibling = factories.make_writing_sujet(self.task, slug="another-invitation", category=self.sujet.category)
        unrelated = WritingSimulationAttempt.objects.create(
            user=self.owner, task=self.task, sujet=sibling, deadline_at=mine.deadline_at,
        )
        other = WritingSimulationAttempt.objects.create(
            user=self.other, task=self.task, sujet=self.sujet, deadline_at=mine.deadline_at,
        )
        self.client.post(self._attempt_url(mine), {
            "action": "submit", "body": " ".join(["Bonjour"] * 60), "draft_revision": self._revision(mine),
        })
        completion = WritingSujetCompletion.objects.create(user=self.owner, sujet=self.sujet)
        query = {"sujet_id": self.sujet.pk}
        setup = reverse("study:ee1_simulation", query=query)
        delete = reverse("study:ee1_simulation_delete", query=query)
        guarded = Client(enforce_csrf_checks=True)
        guarded.force_login(self.owner)
        page = guarded.get(setup)
        self.assertTemplateUsed(page, "study/simulation/partials/saved_sessions.html")
        self.assertContains(page, f'action="{delete}"')
        self.assertContains(page, 'data-icon="trash"', count=1)
        self.assertContains(page, "Sans bilan")
        self.assertNotContains(page, "Remise")
        self.assertNotContains(page, self._attempt_url(other))
        self.assertNotContains(page, self._attempt_url(unrelated))
        self.assertContains(guarded.get(self._setup_url()), self._attempt_url(unrelated))

        WritingSimulationAttempt.objects.filter(pk=mine.pk).update(
            evaluation_status=WritingSimulationEvaluationStatus.UNAVAILABLE,
            evaluation={"provider": "gemini", "reports": {"groq": {"score": 12}}},
        )
        self.assertContains(guarded.get(setup), "Bilan disponible")
        self.assertEqual(guarded.get(delete).status_code, 405)
        self.assertEqual(guarded.post(delete, {"simulation": mine.pk}).status_code, 403)
        csrf = guarded.cookies["csrftoken"].value
        self.assertEqual(guarded.post(delete, {"simulation": other.pk, "csrfmiddlewaretoken": csrf}).status_code, 404)
        self.assertEqual(self.client.post(reverse("study:ee2_simulation_delete"), {"simulation": mine.pk}).status_code, 404)
        self.assertRedirects(guarded.post(delete, {"simulation": mine.pk, "csrfmiddlewaretoken": csrf}), setup)
        self.assertFalse(WritingSimulationAttempt.objects.filter(pk=mine.pk).exists())
        self.assertTrue(WritingSimulationAttempt.objects.filter(pk=unrelated.pk).exists())
        self.assertTrue(WritingSimulationAttempt.objects.filter(pk=other.pk).exists())
        self.assertTrue(WritingSujetCompletion.objects.filter(pk=completion.pk).exists())

    @override_settings(EE1_SIMULATION_MINUTES=7)
    def test_duration_is_configurable_for_new_sessions(self):
        response = self.client.get(self._setup_url())
        self.assertContains(response, "7 min")

        self.client.post(self._start_url(), {"sujet_id": str(self.sujet.pk)})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        self.assertEqual(attempt.snapshot["simulation_minutes"], 7)
        self.assertEqual(
            attempt.deadline_at - attempt.started_at,
            timedelta(minutes=7),
        )

    def test_subject_page_links_to_the_same_subject_in_simulation(self):
        response = self.client.get(
            reverse("study:writing_sujet_detail", args=["ee", "tache-1", self.sujet.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"?sujet_id={self.sujet.pk}")
        self.assertContains(response, "Lancer la simulation écrite")

    def test_start_freezes_selected_prompt_and_keeps_attempt_private(self):
        response = self.client.post(
            self._start_url(),
            {"sujet_id": str(self.sujet.pk)},
        )

        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        self.assertRedirects(response, self._attempt_url(attempt))
        self.assertEqual(attempt.snapshot["prompt"], self.sujet.prompt)
        self.assertEqual(attempt.snapshot["word_min"], 60)
        self.assertEqual(
            attempt.snapshot["simulation_minutes"],
            settings.EE1_SIMULATION_MINUTES,
        )
        self.assertEqual(attempt.status, WritingSimulationAttemptStatus.ACTIVE)

        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self._attempt_url(attempt)).status_code, 404)

    def test_attempt_editor_disables_correction_and_exposes_french_character_tools(self):
        self.client.post(self._start_url(), {"sujet_id": str(self.sujet.pk)})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        response = self.client.get(self._attempt_url(attempt))

        self.assertContains(response, 'class="lv-studio ee1-session ee1-simulation ee1-simulation--attempt"')
        self.assertContains(response, "Studio écrit · EE Tâche 1")
        self.assertContains(response, 'data-step="live"')
        self.assertContains(response, 'spellcheck="false"')
        self.assertContains(response, 'autocorrect="off"')
        self.assertContains(response, 'data-gramm="false"')
        self.assertContains(response, 'class="ee1-writing-textarea"')
        self.assertContains(response, 'maxlength="20000"')
        self.assertContains(response, "Caractères français")
        self.assertContains(response, 'data-ee1-character="é"')
        self.assertContains(response, 'data-writing-word-count-display')

    def test_submission_requires_word_limit_then_shows_private_bilan(self):
        self.client.post(self._start_url(), {"sujet_id": str(self.sujet.pk)})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        revision = self._revision(attempt)
        response = self.client.post(
            self._attempt_url(attempt),
            {"action": "submit", "body": "Trop court.", "draft_revision": revision},
        )

        self.assertEqual(response.status_code, 400)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WritingSimulationAttemptStatus.ACTIVE)
        self.assertContains(response, "entre 60 et 120 mots", status_code=400)

        body = " ".join(["Bonjour"] * 60)
        response = self.client.post(
            self._attempt_url(attempt),
            {"action": "submit", "body": body, "draft_revision": revision},
        )

        self.assertRedirects(response, self._attempt_url(attempt))
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WritingSimulationAttemptStatus.SUBMITTED)
        self.assertEqual(attempt.word_count, 60)
        result = self.client.get(self._attempt_url(attempt))
        self.assertTemplateUsed(result, "study/simulation/partials/session_header.html")
        self.assertTemplateUsed(result, "study/simulation/partials/session_status.html")
        self.assertContains(result, 'tabindex="-1">Simulation</h1>')
        self.assertContains(result, ">Bilan</p>")
        self.assertContains(result, ">Séance enregistrée.</p>")
        self.assertContains(result, self.sujet.prompt)
        self.assertNotContains(result, "Une lecture concise")
        self.assertContains(result, "60 / 60–120")
        self.assertContains(result, 'class="lv-studio ee1-session"')
        self.assertContains(result, 'class="lv-track"')
        self.assertContains(result, 'data-icon="target"')
        self.assertContains(result, 'data-icon="reset"')
        self.assertContains(result, 'data-icon="book-open"')
        exported = self.client.get(reverse("study:export_account")).json()
        self.assertEqual(len(exported["ee1_simulation_attempts"]), 1)
        self.assertEqual(
            exported["ee1_simulation_attempts"][0]["id"],
            str(attempt.pk),
        )

    @override_settings(GROQ_API_KEY="fixture-groq-key")
    def test_overtime_keeps_the_editor_and_requires_manual_submission(self):
        self.client.post(self._start_url(), {"sujet_id": ""})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        draft = "Un brouillon encore incomplet."
        response = self.client.post(
            self._attempt_url(attempt),
            {"action": "save", "body": draft, "evaluation_consent": "groq", "draft_revision": self._revision(attempt)},
        )
        self.assertRedirects(response, self._attempt_url(attempt))

        attempt.refresh_from_db()
        attempt.deadline_at = timezone.now() - timedelta(seconds=12)
        attempt.save(update_fields=["deadline_at"])
        url = self._attempt_url(attempt)
        editor = self.client.get(url)
        self.assertTemplateUsed(editor, "study/simulation/writing_simulation_attempt.html")
        self.assertLess(editor.context["remaining_seconds"], 0)
        self.assertEqual((editor.context["remaining_minutes"], editor.context["remaining_second_remainder"]), (0, 0))
        self.assertEqual(self.client.get(reverse("study:ee1_simulation_evaluate", args=[attempt.pk])).status_code, 400)
        revision = editor.context["draft_revision"]

        with patch.object(writing_simulation.evaluations, "wake") as wake, self.captureOnCommitCallbacks(execute=True):
            rejected = self.client.post(url, {
                "action": "submit", "body": draft, "evaluation_consent": "groq", "draft_revision": revision,
            })
            self.assertContains(rejected, "entre 60 et 120 mots", status_code=400)
            wake.assert_not_called()
            attempt.refresh_from_db()
            self.assertEqual(attempt.status, WritingSimulationAttemptStatus.ACTIVE)
            self.assertIsNone(attempt.submitted_at)
            self.assertEqual(attempt.body, draft)

            body = " ".join(["Bonjour"] * 60)
            response = self.client.post(url, {
                "action": "submit", "body": body, "evaluation_consent": "groq", "draft_revision": revision,
            })
            self.assertRedirects(response, url, fetch_redirect_response=False)
        wake.assert_called_once_with("groq")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WritingSimulationAttemptStatus.SUBMITTED)
        self.assertEqual(attempt.evaluation_status, WritingSimulationEvaluationStatus.PROCESSING)
        self.assertGreater(attempt.submitted_at, attempt.deadline_at)
        self.assertEqual(attempt.body, body)

    def test_legacy_expire_saves_a_draft_without_overwriting_a_newer_one(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        url = self._attempt_url(attempt) + "?deduplicate=0"
        draft = "Mon brouillon enregistré."
        response = self.client.post(url, {"action": "expire", "body": draft})
        self.assertRedirects(response, url)
        stale = self.client.post(url, {"action": "expire", "body": "Le brouillon de l’ancien onglet."})
        self.assertContains(stale, f'href="{url}">Recharger le brouillon enregistré', status_code=409)
        attempt.refresh_from_db()
        self.assertEqual(attempt.body, draft)
        self.assertEqual(attempt.status, WritingSimulationAttemptStatus.ACTIVE)
        self.assertIsNone(attempt.evaluation_started_at)

    @override_settings(
        EE1_EVALUATION_PROVIDER="cloudflare", GROQ_API_KEY="fixture-groq-key",
        CLOUDFLARE_WORKERS_API_KEY="fixture-workers-token", CLOUDFLARE_ACCOUNT_ID=workers_account_id,
    )
    def test_submitting_the_disclosed_form_starts_workers_once_and_saves_the_bilan(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        url = self._attempt_url(attempt)
        page = self.client.get(url)
        self.assertContains(page, "Envoi à Workers : réponse, consigne.")
        self.assertContains(page, 'name="evaluation_consent" value="cloudflare"')
        revision = page.context["draft_revision"]

        with patch.object(writing_simulation.evaluations, "wake") as wake, self.captureOnCommitCallbacks(execute=True):
            rejected = self.client.post(url, {
                "action": "submit", "body": "Trop court.", "evaluation_consent": "cloudflare", "draft_revision": revision,
            })
            self.assertEqual(rejected.status_code, 400)
            data = {
                "action": "submit", "body": "  " + " ".join(["Bonjour"] * 60) + "\n",
                "evaluation_consent": "cloudflare", "draft_revision": revision,
            }
            self.assertRedirects(self.client.post(url, data), url, fetch_redirect_response=False)
            self.assertRedirects(self.client.post(url, data), url, fetch_redirect_response=False)

        attempt.refresh_from_db()
        self.assertEqual(attempt.evaluation_status, WritingSimulationEvaluationStatus.PROCESSING)
        self.assertEqual(attempt.evaluation, {"provider": "cloudflare", "reports": {}})
        wake.assert_called_once_with("cloudflare")
        self.assertIsNotNone(attempt.evaluation_queued_at)
        self.assertIsNone(attempt.evaluation_lease_until)
        self.assertContains(self.client.get(url), 'data-evaluation-provider="cloudflare"')
        bilan = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        with CaptureQueriesContext(connection) as reads:
            status = self.client.get(bilan)
        self.assertEqual(status.json()["status"], "processing")
        self.assertTrue(status.json()["queued"])
        attempt_query, = [query["sql"] for query in reads if WritingSimulationAttempt._meta.db_table in query["sql"]]
        for field in ("body", "position_body", "snapshot"):
            self.assertNotIn(f'"{field}"', attempt_query)
        busy = self.client.post(bilan, data={"consent": True, "provider": "groq"}, content_type="application/json")
        self.assertEqual(busy.status_code, 409)

        report = {**self._provider_report(), "gradeEvidenceIds": [], "improvedResponse": data["body"]}
        reply = json.dumps(self._workers_reply(json.dumps(report))).encode()
        job, _ = writing_simulation._claim_evaluation(copilot=False)
        self.assertEqual((job.attempt_id, job.spec, job.provider), (attempt.pk, self.spec, "cloudflare"))
        self.assertIsNone(writing_simulation._claim_evaluation(copilot=False)[0])
        with (
            patch.object(evaluation, "_post", return_value=(reply, 86)) as call,
            patch.object(writing_simulation.connections, "close_all"),
        ):
            job.run()
        call.assert_called_once()
        request = json.loads(call.call_args.args[0])
        packet = json.loads(request["messages"][1]["content"])
        self.assertEqual(packet["response"], data["body"])
        grounded = self.client.get(bilan).json()
        self.assertEqual(grounded["status"], "ready")
        self.assertEqual(grounded["report"]["score"], 12)
        self.assertTrue(data["body"].lstrip().startswith(grounded["report"]["gradeEvidence"][0]))

    @override_settings(
        EE1_EVALUATION_PROVIDER="groq", GROQ_API_KEY="fixture-groq-key", GEMINI_API_KEY="",
        CLOUDFLARE_WORKERS_API_KEY="fixture-workers-token", CLOUDFLARE_ACCOUNT_ID=workers_account_id,
    )
    def test_workers_fallback_is_disclosed_and_does_not_reuse_qwen_consent(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        url = self._attempt_url(attempt)
        qwen_page = self.client.get(url)
        self.assertContains(qwen_page, "Envoi à Groq (Qwen 3.8 27B) : réponse, consigne.")

        with self.settings(GROQ_API_KEY=""), patch.object(writing_simulation.evaluations, "wake") as wake:
            page = self.client.get(url)
            self.assertContains(page, "Envoi à Workers : réponse, consigne.")
            self.assertContains(page, 'name="evaluation_consent" value="cloudflare"')
            with self.captureOnCommitCallbacks(execute=True):
                submitted = self.client.post(url, {
                    "action": "submit", "body": " ".join(["Bonjour"] * 60),
                    "evaluation_consent": "groq", "draft_revision": qwen_page.context["draft_revision"],
                })
            self.assertRedirects(submitted, url)
            wake.assert_not_called()

        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WritingSimulationAttemptStatus.SUBMITTED)
        self.assertEqual(attempt.evaluation_status, WritingSimulationEvaluationStatus.NOT_REQUESTED)

    @override_settings(EE1_EVALUATION_PROVIDER="gemini", GEMINI_API_KEY="fixture-gemini-key", GROQ_API_KEY="")
    def test_evaluation_requires_consent_for_the_disclosed_provider_and_claims_once(self):
        self.client.post(self._start_url(), {"sujet_id": str(self.sujet.pk)})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        body = " ".join(["Bonjour"] * 60)
        page = self.client.get(self._attempt_url(attempt))
        self.assertContains(page, 'name="evaluation_consent" value="gemini"')
        self.client.post(self._attempt_url(attempt), {
            "action": "submit", "body": body, "evaluation_consent": "groq", "draft_revision": page.context["draft_revision"],
        })

        evaluation_url = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        self.assertContains(self.client.get(self._attempt_url(attempt)), "Envoi à Gemini : réponse, consigne.")
        self.assertEqual(self.client.post(evaluation_url, content_type="application/json", data="{}").status_code, 400)
        with patch.object(writing_simulation.evaluations, "wake") as wake:
            for consent in ({"consent": True}, {"consent": True, "provider": "groq"}):
                rejected = self.client.post(evaluation_url, data=consent, content_type="application/json")
                self.assertEqual(rejected.status_code, 409)
            attempt.refresh_from_db()
            self.assertEqual(attempt.evaluation_status, WritingSimulationEvaluationStatus.NOT_REQUESTED)
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    evaluation_url,
                    data={"consent": True, "provider": "gemini"},
                    content_type="application/json",
                )
        self.assertEqual(response.status_code, 202)
        attempt.refresh_from_db()
        self.assertEqual(attempt.evaluation_status, "processing")
        wake.assert_called_once_with("gemini")

    @override_settings(
        EE1_EVALUATION_PROVIDER="gemini", GEMINI_API_KEY="fixture-gemini-key", GROQ_API_KEY="fixture-groq-key",
    )
    def test_selecting_a_second_model_preserves_the_original_report(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        attempt.body = " ".join(["Bonjour"] * 60)
        attempt.status = WritingSimulationAttemptStatus.SUBMITTED
        attempt.evaluation_status = WritingSimulationEvaluationStatus.READY
        attempt.evaluation = {"score": 9}
        attempt.save(update_fields=["body", "status", "evaluation_status", "evaluation"])
        url = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        with self.settings(CLOUDFLARE_WORKERS_API_KEY="fixture-workers-token", CLOUDFLARE_ACCOUNT_ID=""):
            self.assertNotContains(self.client.get(self._attempt_url(attempt)), "Évaluer avec Workers")
            unavailable = self.client.post(
                url, data={"consent": True, "provider": "cloudflare"}, content_type="application/json",
            )
            self.assertEqual(unavailable.status_code, 409)
        with self.settings(CLOUDFLARE_WORKERS_API_KEY="fixture-workers-token", CLOUDFLARE_ACCOUNT_ID=self.workers_account_id):
            page = self.client.get(self._attempt_url(attempt))
            self.assertContains(page, "Évaluer avec Workers")
            self.assertNotContains(page, settings.CLOUDFLARE_WORKERS_API_KEY)
        self.assertEqual(self.client.get(url, {"provider": "groq"}).json()["report"], {"score": 9})
        self.assertEqual(self.client.get(url, {"provider": "gemini"}).json()["status"], "not_requested")

        with patch.object(writing_simulation.evaluations, "wake") as wake, self.captureOnCommitCallbacks(execute=True):
            claim = self.client.post(url, data={"consent": True, "provider": "gemini"}, content_type="application/json")
        self.assertEqual(claim.status_code, 202)
        attempt.refresh_from_db()
        wake.assert_called_once_with("gemini")
        job, _ = writing_simulation._claim_evaluation(copilot=False)
        self.assertEqual(job.provider, "gemini")
        self.assertEqual(self.client.get(url, {"provider": "groq"}).json()["report"], {"score": 9})

        with (
            patch.object(writing_evaluation, "score", return_value={"score": 11}) as score,
            patch.object(writing_simulation.connections, "close_all"),
        ):
            writing_simulation.run_evaluation(attempt.pk, job.started_at, self.spec, "groq")
            score.assert_not_called()
            job.run()
        self.assertEqual(score.call_args.kwargs["provider"], "gemini")
        self.assertContains(self.client.get(self._attempt_url(attempt)), 'data-evaluation-provider="groq"')
        self.assertEqual(self.client.get(url).json()["report"], {"score": 9})

        with self.settings(GEMINI_API_KEY=""), patch.object(writing_simulation.evaluations, "wake") as wake:
            with self.captureOnCommitCallbacks(execute=True):
                for provider, expected in (("gemini", 11), ("groq", 9)):
                    cached = self.client.post(url, data={"consent": True, "provider": provider}, content_type="application/json")
                    self.assertEqual(cached.json()["report"], {"score": expected})
            wake.assert_not_called()

        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            evaluation={"provider": "gemini", "reports": {"gemini": {"score": 11}}},
        )
        with self.settings(CLOUDFLARE_WORKERS_API_KEY="", GEMINI_API_KEY=""):
            page = self.client.get(self._attempt_url(attempt))
            self.assertContains(page, 'data-evaluation-provider="gemini"')
            self.assertContains(page, "Évaluer avec Groq")
            self.assertNotContains(page, "Évaluer avec Gemini")
            self.assertEqual(self.client.get(url).json()["report"], {"score": 11})

    @override_settings(EE1_EVALUATION_PROVIDER="groq")
    def test_evaluation_worker_persists_ready_report_only_for_its_claim(self):
        self.client.post(self._start_url(), {"sujet_id": str(self.sujet.pk)})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        attempt.body = " ".join(["Bonjour"] * 60)
        attempt.status = WritingSimulationAttemptStatus.SUBMITTED
        attempt.word_count = 60
        started_at = timezone.now()
        attempt.evaluation_status = WritingSimulationEvaluationStatus.PROCESSING
        attempt.evaluation_started_at = started_at
        attempt.save(
            update_fields=[
                "body",
                "status",
                "word_count",
                "evaluation_status",
                "evaluation_started_at",
            ]
        )

        with (
            patch.object(writing_evaluation, "score", return_value={"cefr": "B2", "score": 12}),
            patch.object(writing_simulation.connections, "close_all"),
            self.assertLogs(writing_simulation.logger, "INFO") as logs,
        ):
            writing_simulation.run_evaluation(attempt.pk, started_at, self.spec)

        self.assertRegex(
            logs.output[-1],
            rf"writing evaluation ready task=ee1 provider=groq attempt={attempt.pk} elapsed_ms=\d+ queue_ms=\d+ ",
        )
        self.assertEqual(set(logs.records[-1].args[-1]), {"load", "grading", "save"})
        attempt.refresh_from_db()
        self.assertEqual(attempt.evaluation_status, WritingSimulationEvaluationStatus.READY)
        self.assertEqual(attempt.evaluation, {"cefr": "B2", "score": 12})
        self.assertEqual(attempt.evaluation_error, "")
        self.assertIsNotNone(attempt.evaluated_at)

        newer_started_at = started_at + timedelta(seconds=1)
        attempt.evaluation_status = WritingSimulationEvaluationStatus.PROCESSING
        attempt.evaluation_started_at = newer_started_at
        attempt.evaluation = {"new": True}
        attempt.save(update_fields=["evaluation_status", "evaluation_started_at", "evaluation"])
        with (
            patch.object(writing_evaluation, "score", return_value={"old": True}),
            patch.object(writing_simulation.connections, "close_all"),
        ):
            writing_simulation.run_evaluation(attempt.pk, started_at, self.spec)
        attempt.refresh_from_db()
        self.assertEqual(attempt.evaluation_status, WritingSimulationEvaluationStatus.PROCESSING)
        self.assertEqual(attempt.evaluation, {"new": True})

    @override_settings(GROQ_API_KEY="fixture-groq-key")
    def test_lost_save_connection_retries_only_persistence_and_does_not_reload_the_answer(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(status="submitted", body="Bonjour !")
        url = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        response = self.client.post(url, {"consent": True, "provider": "groq"}, content_type="application/json")
        self.assertEqual(response.status_code, 202)
        job, _ = writing_simulation._claim_evaluation(copilot=False)
        save = writing_simulation._save_evaluation
        failures = [OperationalError()]

        def save_after_reconnect(*args):
            if failures:
                raise failures.pop()
            with CaptureQueriesContext(connection) as reads:
                status = save(*args)
            for query in reads:
                self.assertNotIn('"body"', query["sql"])
                self.assertNotIn('"snapshot"', query["sql"])
            return status

        with (
            patch.object(writing_evaluation, "score", return_value={"score": 12}) as score,
            patch.object(writing_simulation, "_save_evaluation", side_effect=save_after_reconnect),
            patch.object(writing_simulation.connections, "close_all"),
            patch("study.simulation.job_queue.time.sleep"),
            self.assertLogs("study.simulation.job_queue", "WARNING"),
        ):
            job.run()
        score.assert_called_once()
        self.assertEqual(self.client.get(url).json()["report"], {"score": 12})

    @override_settings(CLOUDFLARE_WORKERS_API_KEY="fixture-workers-token", CLOUDFLARE_ACCOUNT_ID=workers_account_id)
    def test_evaluation_worker_logs_validation_failure_without_private_text(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        body = "réponseprivée " + " ".join(["à"] * 59)
        self.client.post(self._attempt_url(attempt), {
            "action": "submit", "body": body, "draft_revision": self._revision(attempt),
        })
        url = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        claim = self.client.post(url, data={"consent": True, "provider": "cloudflare"}, content_type="application/json")
        self.assertEqual(claim.status_code, 202)
        job, _ = writing_simulation._claim_evaluation(copilot=False)

        private_citation = "private-model-output"
        report = {**self._provider_report(), "gradeEvidenceIds": [private_citation]}
        reply = json.dumps(self._workers_reply(json.dumps(report))).encode()
        with (
            patch.object(evaluation, "_post", return_value=(reply, 1)),
            patch.object(writing_simulation.connections, "close_all"),
            self.assertLogs(writing_simulation.logger, "INFO") as logs,
        ):
            job.run()

        context = f"task=ee1 provider=cloudflare attempt={attempt.pk}"
        self.assertTrue(logs.output[0].endswith(f"writing evaluation started {context}"))
        self.assertRegex(
            logs.output[1],
            rf"writing evaluation rejected {context} field=gradeEvidence\.evidence "
            r"reason=no_matching_passages passages=1 elapsed_ms=\d+$",
        )
        self.assertEqual(set(logs.records[-1].args[-1]), {"load", "request", "grading", "save"})
        for private in ("réponseprivée", self.sujet.prompt, private_citation, settings.CLOUDFLARE_WORKERS_API_KEY):
            self.assertNotIn(private, "\n".join(logs.output))
        payload = self.client.get(url, {"provider": "cloudflare"}).json()
        self.assertEqual(payload["status"], WritingSimulationEvaluationStatus.UNAVAILABLE)
        self.assertIsNone(payload["report"])
        self.assertIn("n’a pas pu être vérifié", payload["error"])
        attempt.refresh_from_db()
        self.assertEqual(attempt.body, body)

    def _provider_report(self):
        return {
            "verdict": "Réponse claire.",
            "score": 12,
            "scoreRange": {"min": 10, "max": 13},
            "confidence": "Medium",
            "uncertainty": "Une seule tâche ne suffit pas.",
            "taskCompliance": [{
                "item": "But", "status": "Met", "evidenceId": "E1",
                "evidence": "Le message est adressé.", "proposalQuote": "",
            }],
            "criteria": {
                key: {"rating": "Adequate", "evidenceIds": ["E1"], "evidence": "Le passage est exploitable."}
                for key in ("linguistic", "pragmatic", "sociolinguistic")
            },
            "gradeRationale": "Le texte montre un contrôle fonctionnel.",
            "gradeEvidenceIds": ["E99", "E1"],
            "strengths": [{"evidenceId": "E1", "text": "Ouverture claire."}],
            "verbFeedback": [],
            "corrections": [],
            "relevance": [],
            "improvedResponse": "",
            "priorities": ["Préciser le but.", "Relier les idées.", "Relire les accords."],
        }

    @staticmethod
    def _workers_reply(content, *, finish="stop", **message):
        return {
            "success": True,
            "result": {"choices": [{"finish_reason": finish, "message": {"content": content, **message}}]},
        }

    def test_evaluation_grounding_requires_evidence_and_a_valid_score_range(self):
        self.assertIsNotNone(
            writing_evaluation._locate(
                "J’ai déjà visité Montréal.\u00a0",
                "J'ai déjà visité Montréal.",
            )
        )
        evidence = {}
        number_passages("Bonjour", evidence)
        packet = dict(subject=self.sujet.prompt, response="Bonjour", evidence=evidence, word_count=1, word_min=60, word_max=120)
        report = self._provider_report()
        grounded = writing_evaluation.ground(report, **packet)

        self.assertEqual(grounded["cefr"], "B2")
        self.assertEqual(grounded["nclc"], "NCLC 8")
        self.assertEqual(grounded["gradeEvidence"], ["Bonjour"])
        self.assertIn("gradeEvidence", grounded["omittedSections"])
        report["gradeEvidenceIds"] = ["E99"]
        with self.assertRaisesRegex(writing_evaluation.ReportError, r"gradeEvidence\.evidence"):
            writing_evaluation.ground(report, **packet)
        report["gradeEvidenceIds"] = ["E1"]
        report["criteria"]["linguistic"]["evidenceIds"] = [None, "E99"]
        with self.assertRaisesRegex(writing_evaluation.ReportError, r"criteria\.linguistic\.evidence"):
            writing_evaluation.ground(report, **packet)
        report["criteria"]["linguistic"]["evidenceIds"] = ["E1"]
        report["score"] = 14
        with self.assertRaisesRegex(writing_evaluation.ReportError, "scoreRange"):
            writing_evaluation.ground(report, **packet)

    def test_blank_or_contradictory_rubric_cannot_support_a_writing_grade(self):
        answer = "Bonjour, je t’invite samedi."
        evidence = {}
        number_passages(answer, evidence)
        inputs = dict(subject=self.sujet.prompt, response=answer, evidence=evidence, word_count=4, word_min=60, word_max=120)
        for score, rating, observation, field, reason in (
            (19, "Limited", "La langue n’est pas maîtrisée.", "score", "contradictory_criteria"),
            (4, "Excellent", "La réponse est pleinement maîtrisée.", "score", "contradictory_criteria"),
            (12, "Adequate", "   ", "criteria.linguistic.observation", "empty"),
        ):
            with self.subTest(score=score, rating=rating):
                report = self._provider_report()
                report.update(score=score, scoreRange={"min": score - 1, "max": score + 1})
                for criterion in report["criteria"].values():
                    criterion.update(rating=rating, evidence=observation)
                with self.assertRaises(writing_evaluation.ReportError) as error:
                    writing_evaluation.ground(report, **inputs)
                self.assertEqual((error.exception.field, error.exception.reason), (field, reason))

    def test_unusable_optional_feedback_does_not_discard_a_supported_score(self):
        report = self._provider_report()
        report["criteria"]["linguistic"].update(
            evidence="Observation détaillée. " * 40,
            evidenceIds=[42, "E1"],
        )
        report.update(
            verdict="Avis détaillé. " * 80,
            confidence="Moyenne",
            uncertainty=None,
            gradeRationale="Justification détaillée. " * 100,
            strengths=[{"evidenceId": "E1"}],
            corrections=[
                {"before": "Bonjour", "after": None, "type": "Registre", "why": "Salutation."},
                {"before": "salu!", "after": "salut !", "type": "Orthographe", "why": "Il manque le t."},
            ],
            improvedResponse=None,
            upgrades={"unexpected": True},
            priorities=[None, "Relire les accords."],
        )
        response = "Bonjour, salu!"
        evidence = {}
        number_passages(response, evidence)
        result = writing_evaluation.ground(
            report, subject=self.sujet.prompt, response=response, evidence=evidence,
            word_count=2, word_min=60, word_max=120,
        )
        self.assertEqual(result["score"], 12)
        self.assertEqual(result["confidence"], "")
        self.assertEqual(result["uncertainty"], "")
        self.assertEqual(result["strengths"], [])
        self.assertEqual(result["upgrades"], [])
        self.assertEqual([item["after"] for item in result["corrections"]], ["salut !"])
        self.assertEqual(result["priorities"], ["Relire les accords."])
        self.assertEqual(result["improvedResponse"], "")
        self.assertEqual(result["criteria"][0]["quotes"], [response])
        for prose, phrase, limit in (
            (result["verdict"], "Avis détaillé.", 900),
            (result["gradeRationale"], "Justification détaillée.", 1800),
            (result["criteria"][0]["evidence"], "Observation détaillée.", 700),
        ):
            self.assertTrue(prose.startswith(phrase))
            self.assertTrue(prose.endswith("…"))
            self.assertLessEqual(len(prose), limit)
        self.assertTrue({"strengths", "corrections", "improvedResponse"} <= set(result["omittedSections"]))

    def test_corrections_preserve_the_source_line_breaks(self):
        response = "Salut!\r\nJe passerai bientot.\r\n\r\nN."
        evidence = {}
        number_passages(response, evidence)
        invented = {
            "before": "Salut! Je", "after": "Salut ! Je",
            "type": "Ponctuation", "why": "This quote replaces the actual line break with a space.",
        }
        valid = [
            {"before": "Salut!\nJe", "after": "Salut !\nJe",
             "type": "Typographie", "why": "Add the French space before the exclamation mark."},
            {"before": "bientot", "after": "bientôt",
             "type": "Orthographe", "why": "Add the circumflex to « bientôt »."},
        ]
        report = {**self._provider_report(), "gradeEvidenceIds": ["E1"], "corrections": [invented, *valid]}

        result = writing_evaluation.ground(
            report, subject=self.sujet.prompt, response=response, evidence=evidence,
            word_count=5, word_min=60, word_max=120,
        )

        self.assertEqual(result["corrections"], valid)
        self.assertEqual(result["omittedSections"], ["corrections"])

    def test_all_grounded_corrections_are_kept_in_the_order_of_the_original(self):
        lines = [
            ("Je vien samedi.", "vien", "viens"),
            ("J'ai réserver une salle.", "réserver", "réservé"),
            ("Elle est tres grande.", "tres", "très"),
            ("Les fenêtre donnent sur la rue.", "fenêtre", "fenêtres"),
            ("Nous somme près du métro.", "somme", "sommes"),
            ("Le trajet et facile.", "et facile", "est facile"),
            ("Tu peux venir a pied.", "a pied", "à pied"),
            ("Il fait tres frais le soir.", "tres", "très"),
            ("Apporte un menteau.", "menteau", "manteau"),
            ("Vous pouver aussi venir en bus.", "pouver", "pouvez"),
            ("Le terminus se trouve derière la gare.", "derière", "derrière"),
            ("Des amis serons là.", "serons", "seront"),
            ("On mangera ensenble.", "ensenble", "ensemble"),
            ("Appèle-moi en arrivant.", "Appèle-moi", "Appelle-moi"),
        ]
        response = "\n".join(line for line, _, _ in lines)
        corrections = [
            {"before": before, "after": after, "type": "Langue", "why": "Correction de la forme."}
            for _, before, after in lines
        ]
        report = {
            **self._provider_report(), "gradeEvidenceIds": ["E1"],
            "corrections": list(reversed(corrections)),
        }
        with patch.object(evaluation, "request_provider_report", return_value=report) as request:
            result = writing_evaluation.score(
                task_number=1, subject=self.sujet.prompt, response=response,
                word_count=_ee_word_count(response), word_min=60, word_max=120, provider="groq",
            )
        request.assert_called_once()
        instruction = request.call_args.args[1]
        self.assertIn("learner's ORIGINAL line by line", instruction)
        self.assertIn("including repeated occurrences", instruction)
        self.assertEqual(result["corrections"], corrections)
        self.assertNotIn("corrections", result["omittedSections"])
        self.assertIn("Appelle-moi en arrivant.", result["improvedResponse"])

    @override_settings(GROQ_API_KEY="")
    def test_saved_report_without_a_rewrite_shows_only_unambiguous_corrections_in_a_full_copy(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        sentence = "Les pièces ne sont pas conforme, pouvez-vous les vérifier."
        fixed_sentence = "Les pièces ne sont pas conformes. Pouvez-vous les vérifier ?"
        body = (
            "Bonjour,\n\nJe vous écris au sujet du numero 123. Je souhaite que vous m’envoyer un remplacement. "
            "Le produit est defecteux. Le colis est resté à couvert. Le carton est lui aussi defecteux. "
            f"{sentence} "
            "Merci de me dire comment faire pour le retour et de me communiquer les documents nécessaires. "
            "Je peux déposer le colis en magasin si vous le préférez.\n\nCordialement,\nCamille"
        )
        self.assertRedirects(self.client.post(self._attempt_url(attempt), {
            "action": "submit", "body": body, "draft_revision": self._revision(attempt),
        }), self._attempt_url(attempt))
        report = {"score": 12, "improvedResponse": "", "corrections": [
            {"before": before, "after": after, "type": "Fixture", "why": "Exemple de correction."}
            for before, after in (
                ("numero", "numéro"), ("defecteux", "défectueux"), ("123", "456"),
                ("vert", "bleu"), ("m’envoyer", "m’envoyiez"), ("envoyer", "envoyez"),
                (sentence, fixed_sentence), ("pas conforme", "pas conformes"),
            )
        ]}
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            evaluation_status=WritingSimulationEvaluationStatus.READY, evaluation=report,
        )
        with patch.object(evaluation, "request_provider_report") as provider:
            result = self.client.get(reverse("study:ee1_simulation_evaluate", args=[attempt.pk]), {"provider": "groq"})
        provider.assert_not_called()
        corrected = body.replace("numero", "numéro").replace(sentence, fixed_sentence)
        self.assertEqual(result.json()["report"], {
            **report, "improvedResponse": corrected, "improvedWordCount": _ee_word_count(corrected),
            "proposalFromCorrections": True,
        })
        attempt.refresh_from_db()
        self.assertEqual((attempt.body, attempt.evaluation), (body, report))

    def test_proposal_edits_stay_with_their_model_without_regrading(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        endpoint = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        body = "Bonjour,\n\nJe vous invite chez moi samedi."
        reports = {
            "groq": {"score": 12, "improvedResponse": "Bonjour, voulez-vous venir samedi ?"},
            "copilot-mai": {"score": 13, "improvedResponse": "Bonjour, êtes-vous disponible samedi ?"},
        }
        evaluation_data = {"provider": "copilot-astra", "reports": reports}
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            status=WritingSimulationAttemptStatus.SUBMITTED, body=body,
            evaluation_status=WritingSimulationEvaluationStatus.PROCESSING,
            evaluation_started_at=timezone.now(), evaluation=evaluation_data,
        )
        edits = {
            "groq": ["### Bienvenue !\n\nOn se retrouve **chez moi**. <small>À bientôt</small>."],
            "copilot-mai": ["On se retrouve samedi pour dîner."],
        }
        rendered = {
            "groq": ["<h3>Bienvenue !</h3>\n<p>On se retrouve <strong>chez moi</strong>. "
                     "&lt;small&gt;À bientôt&lt;/small&gt;.</p>\n"],
            "copilot-mai": ["<p>On se retrouve samedi pour dîner.</p>\n"],
        }
        with patch.object(writing_simulation.evaluations, "wake") as wake, self.captureOnCommitCallbacks(execute=True):
            for provider, parts in edits.items():
                saved = self.client.patch(endpoint, {"provider": provider, "parts": parts}, content_type="application/json")
                self.assertEqual(saved.status_code, 200)
                self.assertEqual(saved.json()["proposalEdit"], {
                    "parts": parts, "wordCount": _ee_word_count(parts[0]), "renderedParts": rendered[provider],
                })
        wake.assert_not_called()
        for provider, parts in edits.items():
            with self.assertNumQueries(3):
                result = self.client.get(endpoint, {"provider": provider}).json()
            self.assertEqual(result["status"], "ready")
            self.assertEqual(result["proposalEdit"]["parts"], parts)
            self.assertEqual(result["proposalEdit"]["renderedParts"], rendered[provider])
            self.assertEqual(result["report"], reports[provider])
        pending = self.client.get(endpoint, {"provider": "copilot-astra"}).json()
        self.assertEqual(pending["status"], "processing")
        self.assertNotIn("proposalEdit", pending)
        attempt.refresh_from_db()
        self.assertEqual((attempt.body, attempt.evaluation), (body, evaluation_data))
        self.assertEqual(attempt.proposal_edits, {
            provider: {"parts": parts, "wordCount": _ee_word_count(parts[0])}
            for provider, parts in edits.items()
        })
        account = self.client.get(reverse("study:export_account")).json()
        self.assertEqual(account["writing_simulation_attempts"][0]["proposal_edits"], attempt.proposal_edits)

        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            evaluation_status=WritingSimulationEvaluationStatus.READY,
            evaluation={**evaluation_data, "provider": "copilot-mai"},
        )
        url = self._attempt_url(attempt)
        page = self.client.get(url)
        self.assertIn("no-store", page.headers["Cache-Control"])
        self.assertEqual(page.context["saved_evaluation"]["report"], reports["copilot-mai"])
        self.assertEqual(page.context["saved_evaluation"]["proposalEdit"]["parts"], edits["copilot-mai"])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)

    @override_settings(EE1_EVALUATION_PROVIDER="groq", GROQ_API_KEY="fixture-groq-key")
    def test_refresh_replaces_the_selected_writing_bilan_only_on_success(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        endpoint = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        query = {"provider": "groq"}
        consent = {**query, "consent": True}
        refresh = {**consent, "refresh": True}
        inputs, provider_report = self._copilot_proposal()
        body = inputs["response"]
        current_version = writing_evaluation.GRADER_VERSION
        previous = {"score": 10, "graderVersion": 1, "improvedResponse": "Proposition d’origine."}
        other_model = {"score": 11, "graderVersion": current_version}
        edits = {"groq": {"parts": ["Mon texte à garder."], "wordCount": 4}}
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            status=WritingSimulationAttemptStatus.SUBMITTED, body=body, word_count=inputs["word_count"],
            evaluation_status=WritingSimulationEvaluationStatus.READY,
            evaluation={"provider": "groq", "reports": {"groq": previous, "cloudflare": other_model}},
            proposal_edits=edits,
        )
        self.sujet.prompt = "Une nouvelle consigne pour les prochains essais."
        self.sujet.save(update_fields=["prompt"])

        def post(data):
            return self.client.post(endpoint, data, content_type="application/json")

        with patch.object(writing_simulation.evaluations, "wake") as wake, self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.get(endpoint, query).json()["report"], previous)
            self.assertEqual(post(consent).json()["report"], previous)
            self.assertEqual(post({**refresh, "consent": False}).status_code, 400)
            self.assertEqual(post({**refresh, "provider": "copilot-astra"}).status_code, 409)
            wake.assert_not_called()

        for outcome in ("timeout", "unversioned", "success"):
            with (
                patch.object(writing_simulation.evaluations, "wake") as wake,
                self.captureOnCommitCallbacks(execute=True),
            ):
                for response in (post(refresh), post(refresh), self.client.get(endpoint, query)):
                    self.assertIn(response.status_code, (200, 202))
                    self.assertEqual(response.json()["status"], "processing")
                    self.assertEqual(response.json()["report"], previous)
                reopened = self.client.get(self._attempt_url(attempt)).context["saved_evaluation"]
                self.assertEqual(reopened["status"], "processing")
                self.assertEqual(reopened["proposalEdit"]["parts"], edits["groq"]["parts"])
            wake.assert_called_with("groq")
            claim, _ = writing_simulation._claim_evaluation(copilot=False)
            self.assertIsNone(writing_simulation._claim_evaluation(copilot=False)[0])
            error = evaluation.EvaluationError(504, "Bilan hors délai.") if outcome == "timeout" else None
            with (
                patch.object(writing_simulation.connections, "close_all"),
                patch.object(writing_evaluation, "GRADER_VERSION", None if outcome == "unversioned" else current_version),
                patch.object(evaluation, "request_provider_report", return_value=provider_report, side_effect=error) as request,
            ):
                claim.run()
            request.assert_called_once()
            packet = request.call_args.args[2]
            self.assertEqual((packet["subject"], packet["response"]), (attempt.snapshot["prompt"], body))
            if outcome != "success":
                failed = self.client.get(endpoint, query).json()
                self.assertEqual((failed["status"], failed["report"]), ("unavailable", previous))
                self.assertTrue(failed["retryable"])

        attempt.refresh_from_db()
        current = attempt.evaluation["reports"]["groq"]
        self.assertEqual((current["graderVersion"], current["score"]), (current_version, provider_report["score"]))
        self.assertEqual(attempt.evaluation["reports"], {"groq": current, "cloudflare": other_model})
        self.assertEqual((attempt.body, attempt.proposal_edits), (body, edits))
        with patch.object(writing_simulation.evaluations, "wake") as wake, self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(post(refresh).json()["report"], current)
        wake.assert_not_called()
        self.client.force_login(self.other)
        self.assertEqual(post(refresh).status_code, 404)

    def test_proposal_edit_requires_valid_text_csrf_and_an_owned_saved_proposal(self):
        self.client.post(self._start_url(), {"sujet_id": self.sujet.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.owner)
        endpoint = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        payload = {"provider": "groq", "parts": ["Mon texte."]}
        self.assertEqual(self.client.patch(endpoint, payload, content_type="application/json").status_code, 409)
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            status=WritingSimulationAttemptStatus.SUBMITTED,
            evaluation_status=WritingSimulationEvaluationStatus.READY, evaluation={"score": 12, "improvedResponse": ""},
        )
        self.assertEqual(self.client.patch(endpoint, payload, content_type="application/json").status_code, 409)
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            evaluation={"score": 12, "improvedResponse": "Bonjour !"},
        )
        for case, changes in (
            ("invalid provider type", {"provider": []}),
            ("blank", {"parts": ["\n  "]}),
            ("invalid JSON text for PostgreSQL", {"parts": ["A\0B"]}),
            ("over the save limit", {"parts": ["é" * (writing_simulation.MAX_BODY_LENGTH + 1)]}),
        ):
            with self.subTest(case=case):
                response = self.client.patch(endpoint, {**payload, **changes}, content_type="application/json")
                self.assertEqual(response.status_code, 400)
        secured = Client(enforce_csrf_checks=True)
        secured.force_login(self.owner)
        self.assertEqual(secured.patch(endpoint, payload, content_type="application/json").status_code, 403)
        self.client.force_login(self.other)
        self.assertEqual(self.client.patch(endpoint, payload, content_type="application/json").status_code, 404)
        attempt.refresh_from_db()
        self.assertEqual(attempt.proposal_edits, {})

    def test_verb_feedback_keeps_cited_explanations_without_repeating_the_quote(self):
        response = "Il pleuvait quand nous sommes arrivés.\n\nNous avons acheter deux billets."
        background, event = response.split("\n\n")
        report = self._provider_report()
        note = "« Pleuvait » is in the imparfait because it sets the scene for your arrival."
        report["verbFeedback"] = [
            {"evidenceId": "E1", "text": note},
            {"evidenceId": "E99", "text": "This has no supporting passage."},
            {"evidenceId": "E2", "text": event},
        ]
        report["corrections"] = [{
            "before": "Nous avons acheter", "after": "Nous avons acheté",
            "type": "Passé composé", "why": "After « avons », use the past participle « acheté », not the infinitive.",
        }, {
            "before": "deux billets", "after": "deux billets",
            "type": "No change", "why": "This is not a correction.",
        }]
        report["priorities"] = ["After « avoir », recheck the past participle: « avons acheté »."]
        with patch.object(evaluation, "request_report", return_value=report) as request:
            result = writing_evaluation.score(
                task_number=2, subject="Racontez votre visite au musée.",
                response=response, word_count=11, word_min=120, word_max=150,
            )
        request.assert_called_once()
        instruction = request.call_args.args[0]
        self.assertIn("a completed event or bounded period may use the passé composé", instruction)
        self.assertIn("judge the actions the subject requests, not whether the answer is a past narrative", instruction)
        self.assertEqual(result["verbFeedback"], [{"quote": background, "text": note}])
        self.assertEqual(result["corrections"], report["corrections"][:1])
        self.assertEqual(result["score"], 12)
        self.assertEqual(result["priorities"], report["priorities"])
        self.assertEqual(set(result["omittedSections"]), {"gradeEvidence", "verbFeedback", "corrections", "improvedResponse"})

    @override_settings(GROQ_API_KEY="fixture-groq-key")
    def test_qwen_completes_missing_task_requirements_without_changing_the_supported_grade(self):
        subject = (
            "Demandez à un ami de s’occuper de votre maison pendant votre absence. "
            "Proposez un moyen de lui remettre les clés et demandez-lui de confirmer sa disponibilité."
        )
        response = (
            "Salut Alex, merci pour ta aide pendant mon absence. Peux-tu arroser les plantes mercredi et samedi ? "
            "J’ai laissé l’arrosoir près du balcon. Pour le chien, les croquettes sont dans le placard de la cuisine. "
            "Tu peux le sortir après le travail. Le facteur passe le matin ; laisse le courrier sur la table. "
            "Si tu as une question, appelle-moi. Merci encore pour ta aide. À bientôt !"
        )
        key_offer = "Pour les clés, je te propose de passer chez moi avant mon départ."
        corrected = response.replace("ta aide", "ton aide").replace(
            "Si tu as une question", f"{key_offer} Dis-moi si tu es disponible. Si tu as une question",
        )
        report = {
            **self._provider_report(), "improvedResponse": corrected, "gradeEvidenceIds": ["E1"],
            "taskCompliance": [
                {"item": "Remise des clés", "status": "Missing", "evidenceId": "",
                 "evidence": "The original does not say how to hand over the keys.", "proposalQuote": key_offer},
                {"item": "Confirmation de la disponibilité", "status": "Partly met", "evidenceId": "E2",
                 "evidence": "You ask for help but not for confirmation.",
                 "proposalQuote": "Dis-moi si tu es disponible."},
                {"item": "Consignes pour la maison", "status": "Met", "evidenceId": "E2",
                 "evidence": "You explain when to water the plants.", "proposalQuote": ""},
            ],
        }
        completion = json.dumps({"choices": [{
            "finish_reason": "stop", "message": {"content": json.dumps(report)},
        }]}).encode()
        with patch.object(evaluation, "_post", return_value=(completion, 1)) as request:
            result = writing_evaluation.score(
                task_number=1, subject=subject, response=response, word_count=_ee_word_count(response),
                word_min=60, word_max=120, provider="groq",
            )
        request.assert_called_once()
        call = request.call_args
        payload = json.loads(call.args[0])
        self.assertEqual(call.kwargs["host"], "api.groq.com")
        self.assertEqual(payload["model"], "qwen/qwen3.8-27b")
        self.assertEqual(payload["reasoning_effort"], "none")
        schema = payload["response_format"]["json_schema"]
        self.assertTrue(schema["strict"])
        instruction = payload["messages"][0]["content"]
        self.assertLess(instruction.index("READ THE CONSIGNE FIRST"), instruction.index("Then read the entire original"))
        self.assertLess(instruction.index("taskCompliance: List"), instruction.index("corrections: Go through"))
        self.assertLess(instruction.index("corrections: Go through"), instruction.index("Now give score"))
        fields = schema["schema"]["required"]
        self.assertLess(fields.index("taskCompliance"), fields.index("corrections"))
        self.assertLess(fields.index("corrections"), fields.index("score"))
        self.assertIn("does not need matching tenses", instruction)
        self.assertIn("Do not turn tangents into checklist requirements", instruction)
        self.assertIn("Repair every Missing or Partly met item", instruction)
        self.assertIn("turn a vague claim into a concrete reason", instruction)
        self.assertIn("Don't count optional improvements as errors", instruction)
        self.assertIn("Ground Context edits in the consigne or response", instruction)
        self.assertIn("use one short French example or contrast to practise a rule", instruction)
        packet = json.loads(payload["messages"][1]["content"])
        self.assertEqual(packet["response"], response)
        self.assertEqual(packet["subject"], subject)
        self.assertTrue(all(quote in response for quote in result["gradeEvidence"]))
        self.assertEqual(result["score"], report["score"])
        self.assertEqual([item["status"] for item in result["taskCompliance"]], ["Missing", "Partly met", "Met"])
        self.assertEqual(result["taskCompliance"][0]["quote"], "")
        self.assertNotIn("proposalQuote", result["taskCompliance"][0])
        self.assertEqual(result["improvedResponse"], corrected)
        self.assertEqual(result["proposalTarget"], "NCLC 7")

    def _copilot_proposal(self):
        response = (
            "Salut Alex,\n\nJe t’invite à ma fête samedi soir. La salle est bien desservi par le métro et elle est tres "
            "proche de la sortie principale. Une fois dehors, traverse la rue et cherche la porte bleue. Tu pourras "
            "laisser ton manteau à l’entrée. On pourra ainsi se retrouver facilement. "
            "Si tu veux venir avec une amie, dis-le-moi avant vendredi.\n\nÀ bientôt,\nNora"
        )
        revised = response.replace("desservi", "desservie").replace("tres", "très")
        report = {
            **self._provider_report(), "gradeEvidenceIds": ["E1"], "improvedResponse": revised,
            "corrections": [
                {"before": "desservi", "after": "desservie", "type": "Accord", "why": "Accord avec « salle »."},
                {"before": "tres", "after": "très", "type": "Orthographe", "why": "Accent grave sur « très »."},
            ],
        }
        inputs = {
            "task_number": 1, "subject": self.sujet.prompt, "response": response,
            "word_count": _ee_word_count(response), "word_min": 60, "word_max": 120,
        }
        return inputs, report

    def test_copilot_models_return_a_complete_locally_checked_revision_in_one_call(self):
        inputs, report = self._copilot_proposal()
        inputs["response"] = inputs["response"].replace(
            "Une fois dehors, traverse la rue", "Le quartier est bien desservi. Une fois dehors, traverse la rue",
        )
        inputs["word_count"] = _ee_word_count(inputs["response"])
        report["improvedResponse"] = report["improvedResponse"].replace(
            "Une fois dehors, traverse la rue", "Le quartier est bien desservi. À la sortie, traverse la rue",
        )
        for provider in copilot_runtime.MODELS:
            with (
                self.subTest(provider=provider),
                patch.object(evaluation, "request_provider_report", return_value=report) as request,
            ):
                result = writing_evaluation.score(**inputs, provider=provider)
                request.assert_called_once()
                self.assertEqual(request.call_args.kwargs["name"], "ee1_bilan")
                self.assertEqual(result["improvedResponse"], report["improvedResponse"])
                self.assertEqual(result["scoreRange"], report["scoreRange"])
                self.assertEqual(result["score"], report["score"])

    def test_writing_proposal_supplies_a_missing_invitation_date_without_changing_given_facts(self):
        deadline = "avant vendredi"
        response = (
            "Bonjour à toutes et à tous,\n\nJe voudrais vous inviter au Bistrot du Canal pour fêter la fin de mon stage. "
            "Nous pourrons manger ensemble de 19 h à 21 h et profiter de la musique. Le menu coûte 25 $ par personne. "
            f"Merci de me confirme votre présence {deadline} afin que je puisse réserver une table.\n\nCamille"
        )
        inputs = dict(
            task_number=1, provider=copilot_runtime.DEFAULT, response=response,
            subject="Invitez vos collègues à dîner pour fêter votre départ. Indiquez la date, le lieu et l’heure du repas.",
            word_count=_ee_word_count(response), word_min=60, word_max=120,
        )
        corrected = response.replace("me confirme", "me confirmer")
        date = "Je vous propose de nous retrouver le 14 juin."
        revised = corrected.replace("Nous pourrons", f"{date} Nous pourrons")
        report = {
            **self._provider_report(), "gradeEvidenceIds": ["E1"],
            "taskCompliance": [{
                "item": "Date du dîner", "status": "Missing", "evidenceId": "",
                "evidence": "The reply deadline does not tell your colleagues when dinner is.",
                "proposalQuote": date,
            }],
            "corrections": [{
                "before": "me confirme", "after": "me confirmer", "type": "Infinitif", "why": "Infinitif après « de ».",
            }],
        }
        invented_date = "J’ai réservé une table le 14 juin."
        added_fee = revised.replace("25 $", "25 $ plus un supplément de 14 $").replace("me confirmer", "me confirme")
        for case, draft, quote, complete in (
            ("writer can propose a date", revised, date, True),
            ("new claim about a reservation", revised.replace(date, invented_date), invented_date, False),
            ("another fact changes", revised.replace("25 $", "30 $"), date, False),
            ("local correction cannot rescue an invented fee", added_fee, date, False),
            ("date still missing", corrected, date, False),
            ("reply deadline is not the event date", corrected, f"Merci de me confirmer votre présence {deadline}", False),
        ):
            with self.subTest(case=case):
                supplied = {**report, "improvedResponse": draft, "taskCompliance": [
                    {**report["taskCompliance"][0], "proposalQuote": quote},
                ]}
                with patch.object(evaluation, "request_provider_report", return_value=supplied) as request:
                    result = writing_evaluation.score(**inputs)
                request.assert_called_once()
                self.assertEqual(result["improvedResponse"], draft if complete else corrected)
                self.assertEqual(result.get("proposalTarget"), "NCLC 7" if complete else None)
                self.assertEqual(result.get("proposalFromCorrections", False), not complete)
                self.assertEqual(result["taskCompliance"][0]["status"], "Missing")
                self.assertEqual(result["corrections"], report["corrections"])
                self.assertEqual(result["score"], report["score"])
        for case, subject_suffix, reply_by, accepted in (
            ("assigned date is not a choice", " Le repas est prévu le 12 juin.", deadline, False),
            ("assigned date can fill the gap", " Le repas est prévu le 14 juin.", deadline, True),
            ("dinner after reply deadline", "", "avant le 12 juin", True),
            ("dinner before reply deadline", "", "avant le 20 juin", False),
        ):
            draft = revised.replace(deadline, reply_by)
            original = response.replace(deadline, reply_by)
            with (
                self.subTest(case=case),
                patch.object(evaluation, "request_provider_report", return_value={**report, "improvedResponse": draft}),
            ):
                result = writing_evaluation.score(**{
                    **inputs, "subject": inputs["subject"] + subject_suffix,
                    "response": original, "word_count": _ee_word_count(original),
                })
                self.assertEqual(result["improvedResponse"], draft if accepted else corrected.replace(deadline, reply_by))
                self.assertEqual(result.get("proposalTarget"), "NCLC 7" if accepted else None)
                self.assertEqual(result["score"], report["score"])

    def test_copilot_uses_a_correction_only_copy_if_it_cannot_verify_a_complete_revision(self):
        inputs, report = self._copilot_proposal()
        revised = report["improvedResponse"]
        missing_requirement = {
            "item": "Proposer un retour ensemble", "status": "Missing", "evidenceId": "",
            "evidence": "You do not suggest going home together.",
        }
        report_changes = {
            "missing proposal": {"improvedResponse": ""},
            "too short": {"improvedResponse": "Salut Alex !"},
            "changed fact": {"improvedResponse": revised.replace("samedi", "dimanche")},
            "missing proposal evidence": {"taskCompliance": [*report["taskCompliance"], missing_requirement]},
            "invented proposal evidence": {"taskCompliance": [
                *report["taskCompliance"], {**missing_requirement, "proposalQuote": "On pourrait rentrer ensemble."},
            ]},
            "unchanged passage cannot fill a gap": {"taskCompliance": [
                *report["taskCompliance"], {**missing_requirement, "proposalQuote": "On pourra ainsi se retrouver facilement."},
            ]},
            "ungrounded correction": {"corrections": [*report["corrections"], {
                "before": "chambre", "after": "chambres", "type": "Accord", "why": "Pluriel.",
            }]},
        }
        provider = copilot_runtime.DEFAULT
        for case, changes in report_changes.items():
            subject = inputs["subject"] + (" Proposez de rentrer ensemble." if "taskCompliance" in changes else "")
            with (
                self.subTest(case=case),
                patch.object(evaluation, "request_provider_report", return_value={**report, **changes}) as request,
            ):
                result = writing_evaluation.score(**{**inputs, "subject": subject}, provider=provider)
                request.assert_called_once()
                self.assertEqual(result["score"], report["score"])
                self.assertEqual(result["improvedResponse"], revised)
                self.assertTrue(result["proposalFromCorrections"])
                self.assertNotIn("proposalTarget", result)

    def test_role_play_proposal_answers_the_assigned_friend_about_the_assigned_school(self):
        subject = (
            "Tu as suivi un cours au centre de langues Les Tilleuls. Réponds à ton amie Inès et décris-lui "
            "l’école : la salle, le matériel et le professeur."
        )
        wrong_school = "J’ai suivi un cours à l’Institut du Parc."
        original = (
            f"Salut Léo,\n\n{wrong_school} Le professeur expliquait bien les exercices. Après le cours, "
            "nous avons pratiqué à deux. On a pu se poser des questions et corriger nos réponses ensemble.\n\n"
            "À bientôt,\nNora"
        )
        room = "La salle est lumineuse et les tables sont disposées en cercle."
        materials = "On utilise des fiches et des enregistrements pour s’entraîner à écouter et à parler."
        revised = (
            f"Salut Inès,\n\nJ’ai bien suivi un cours au centre de langues Les Tilleuls. {room} {materials}\n\n"
            "Le professeur expliquait bien les exercices. Après le cours, nous avons pratiqué à deux : "
            "on a pu se poser des questions et corriger nos réponses ensemble. Si tu aimes apprendre "
            "en discutant, je pense que ce cours te plaira.\n\nÀ bientôt,\nNora"
        )
        report = {
            **self._provider_report(), "gradeEvidenceIds": ["E1"], "improvedResponse": revised,
            "taskCompliance": [
                {"item": item, "status": "Missing", "evidenceId": "", "evidence": "You did not include this detail.",
                 "proposalQuote": quote}
                for item, quote in (("Salle de cours", room), ("Matériel", materials))
            ],
            "relevance": [
                {"quote": "Salut Léo,", "decision": "Cut", "replacement": "", "why": "The subject addresses Inès."},
                {"quote": wrong_school, "decision": "Cut", "replacement": "", "why": "Use the school named in the task."},
            ],
        }
        inputs = dict(task_number=1, subject=subject, response=original, word_count=_ee_word_count(original),
                      word_min=60, word_max=120, provider="copilot-astra")
        with patch.object(evaluation, "request_provider_report", return_value=report) as request:
            result = writing_evaluation.score(**inputs)
            request.assert_called_once()
            instruction = request.call_args.args[1]
            self.assertIn("Use the setting, role and recipient assigned by the subject", instruction)
            self.assertIn("Quote the actual detail in proposalQuote, not a promise to look it up", instruction)
            self.assertEqual(result["improvedResponse"], revised)
            self.assertEqual(result["proposalTarget"], "NCLC 7")
            self.assertEqual(result["score"], report["score"])
            self.assertTrue(all(quote in original for quote in result["gradeEvidence"]))
            self.assertEqual([item["status"] for item in result["taskCompliance"]], ["Missing", "Missing"])

            request.return_value = {**report, "relevance": report["relevance"][1:]}
            ungrounded = writing_evaluation.score(**inputs)
            self.assertEqual(ungrounded["improvedResponse"], "")
            self.assertEqual(ungrounded["score"], report["score"])

    def test_writing_proposal_applies_suggestions_and_demonstrates_priorities(self):
        response = (
            "Salut Inès,\n\nJe te conseille l’atelier du centre culturel. Les cours sont adapté à tous les niveaux. "
            "On y propose des cours pour dessiner. Chaque séance dure 50 minutes, trois fois par semaine. "
            "L’inscription coûte 18 $ et le matériel est compris, ce qui est pratique. "
            "Tu peux te renseigner à l’accueil avant de prendre une décision. "
            "Je peux aussi t’accompagner pour ta première séance.\n\nÀ bientôt,\nNora"
        )
        location = "L’atelier a lieu dans la salle d’arts, au rez-de-chaussée."
        fixed = response.replace("sont adapté ", "sont adaptés ")
        simplified = "Les séances durent 50 minutes et ont lieu trois fois par semaine."
        developed = "le matériel est compris : tu n’as donc pas besoin de l’acheter séparément."
        suggestions = [
            {"quote": "Chaque séance dure 50 minutes, trois fois par semaine.", "decision": "Simplify",
             "replacement": simplified, "why": "Separate duration from frequency."},
            {"quote": "le matériel est compris, ce qui est pratique.", "decision": "Develop",
             "replacement": developed, "why": "Explain what Inès gains from having materials included."},
        ]
        applied = fixed.replace(suggestions[0]["quote"], simplified).replace(suggestions[1]["quote"], developed)
        complete = applied.replace("L’inscription", f"{location} L’inscription")
        report = {
            **self._provider_report(), "gradeEvidenceIds": ["E1"],
            "taskCompliance": [{
                "item": "Lieu exact", "status": "Missing", "evidenceId": "",
                "evidence": "You name the centre but not the room.", "proposalQuote": location,
            }],
            "corrections": [{
                "before": "sont adapté", "after": "sont adaptés", "type": "Accord",
                "why": "Agree the participle with « cours ».",
            }],
            "relevance": suggestions,
            "priorities": ["Give the exact location.", "Check agreement with the plural subject."],
        }
        inputs = dict(
            task_number=1, provider=copilot_runtime.DEFAULT, response=response,
            subject="Recommandez cet atelier de dessin au centre culturel et indiquez son lieu exact, sa fréquence et son tarif. "
                    "Les séances se tiennent dans la salle d’arts, au rez-de-chaussée.",
            word_count=_ee_word_count(response), word_min=60, word_max=120,
        )
        for case, draft, expected, partial in (
            ("model applies all advice", complete, complete, False),
            ("local edit of full proposal", fixed.replace("L’inscription", f"{location} L’inscription"), complete, False),
            ("local correction keeps the required location", response.replace("L’inscription", f"{location} L’inscription"),
             complete, False),
            ("unverified location is not presented as complete", fixed, applied, True),
        ):
            with (
                self.subTest(case=case),
                patch.object(
                    evaluation, "request_provider_report", return_value={**report, "improvedResponse": draft},
                ) as request,
            ):
                result = writing_evaluation.score(**inputs)
                request.assert_called_once()
                self.assertEqual(result["improvedResponse"], expected)
                self.assertEqual(result["improvedWordCount"], _ee_word_count(expected))
                self.assertEqual(result.get("proposalFromCorrections", False), partial)
                self.assertEqual(result.get("proposalFromSuggestions", False), partial)
                self.assertEqual(result.get("proposalTarget"), None if partial else "NCLC 7")
                self.assertEqual(result["taskCompliance"][0]["status"], "Missing")
                self.assertEqual(result["priorities"], report["priorities"])
                self.assertEqual(result["relevance"], suggestions)
                self.assertEqual(result["score"], report["score"])
                self.assertEqual(result["corrections"], report["corrections"])

    def test_writing_distinguishes_context_and_fluency_from_required_fixes(self):
        response = (
            "Salut les amis,\n\nPour mon anniversaire, j’aimerais recevoir un pull de Puma et un chapeau de Reebok. "
            "Je préférais les deux en couleur verte et une taille moyenne me convient pour le pull. "
            "Vous m’avez dit que vous n’aviez pas encore choisi, alors je vous donne quelques idées. "
            "Ne vous sentez pas obligés : le plus important pour moi, c’est de vous voir samedi. "
            "Merci encore pour le cadeaux !\n\nCamille"
        )
        corrections = [
            {"before": "préférais", "after": "préférerais", "type": "Conditionnel",
             "why": "You are expressing a preference for upcoming gifts, not a past preference."},
            {"before": "le cadeaux", "after": "les cadeaux", "type": "Accord",
             "why": "Use the plural article with « cadeaux »."},
        ]
        refinements = [
            {"quote": "un pull de Puma", "decision": "Rephrase", "replacement": "un pull Puma",
             "why": "Putting the brand right after the garment is more natural."},
            {"quote": "un chapeau de Reebok", "decision": "Rephrase", "replacement": "un chapeau Reebok",
             "why": "Name the brand without changing the type of hat."},
            {"quote": "en couleur verte", "decision": "Simplify", "replacement": "en vert",
             "why": "The shorter phrase already names the colour."},
            {"quote": "Merci encore", "decision": "Context", "replacement": "Merci d’avance",
             "why": "This fits because you are thanking friends for gifts they have not chosen yet."},
        ]
        report = {
            **self._provider_report(), "gradeEvidenceIds": ["E1"], "corrections": corrections,
            "relevance": [
                {"quote": "Merci encore pour le cadeaux", "decision": "Context",
                 "replacement": "Merci d’avance pour les cadeaux", "why": "Overlaps the required agreement fix."},
                *refinements,
                {"quote": "pull de Puma", "decision": "Simplify", "replacement": "pull Puma",
                 "why": "Repeats the brand suggestion."},
                {"quote": "pull", "decision": "Rephrase", "replacement": "chandail",
                 "why": "This span has more than one possible location."},
                {"quote": "samedi", "decision": "Context", "replacement": "dimanche",
                 "why": "An unsupported date change."},
            ],
        }
        inputs = dict(
            task_number=1, provider=copilot_runtime.DEFAULT, response=response,
            subject="Vos amis n’ont pas encore acheté vos cadeaux. Dites ce qui vous ferait plaisir, "
                    "en précisant la taille et la couleur.",
            word_count=_ee_word_count(response), word_min=60, word_max=120,
        )
        corrected = response.replace("préférais", "préférerais").replace("le cadeaux", "les cadeaux")
        polished = corrected
        for edit in refinements:
            polished = polished.replace(edit["quote"], edit["replacement"])
        for draft, expected, fallback in (
            (corrected.replace("en couleur verte", "de couleur verte"),
             polished.replace("en vert", "de couleur verte"), False),
            ("", polished, True),
        ):
            with (
                self.subTest(fallback=fallback),
                patch.object(
                    evaluation, "request_provider_report", return_value={**report, "improvedResponse": draft},
                ) as request,
            ):
                result = writing_evaluation.score(**inputs)
                request.assert_called_once()
                self.assertEqual(request.call_args.args[2]["response"], response)
                self.assertEqual(result["corrections"], corrections)
                self.assertEqual(result["relevance"], refinements)
                self.assertIn("relevance", result["omittedSections"])
                self.assertEqual(result["improvedResponse"], expected)
                self.assertEqual(result.get("proposalTarget"), None if fallback else "NCLC 7")
                self.assertEqual(result.get("proposalFromSuggestions", False), fallback)
                self.assertEqual(result["score"], report["score"])

    def test_suggestions_do_not_replace_facts_or_invalidate_a_complete_proposal(self):
        inputs, report = self._copilot_proposal()
        inputs["subject"] += " Proposez de rentrer ensemble."
        original = "On pourra ainsi se retrouver facilement"
        reunion = f"{original} et rentrer ensemble."
        draft = report["improvedResponse"].replace(f"{original}.", reunion)
        report.update(
            improvedResponse=draft,
            taskCompliance=[{
                "item": "Retour ensemble", "status": "Missing", "evidenceId": "",
                "evidence": "You do not suggest going home together.", "proposalQuote": reunion,
            }],
        )
        for decision in ("Rephrase", "Develop"):
            suggestion = {
                "quote": original, "decision": decision,
                "replacement": "On pourra se retrouver sans difficulté près de la sortie",
                "why": "Give your guest a concrete point of reference for meeting up.",
            }
            report["relevance"] = [
                suggestion,
                {"quote": "samedi soir", "decision": decision, "replacement": "dimanche soir",
                 "why": "An unsupported date change."},
            ]
            with (
                self.subTest(decision=decision),
                patch.object(evaluation, "request_provider_report", return_value=report) as request,
            ):
                result = writing_evaluation.score(**inputs, provider=copilot_runtime.DEFAULT)

                request.assert_called_once()
                self.assertEqual(result["improvedResponse"], draft)
                self.assertEqual(result["relevance"], [suggestion] if decision == "Rephrase" else [])
                self.assertEqual(result["proposalTarget"], "NCLC 7")
                self.assertEqual(result["score"], report["score"])

    def test_enriched_proposal_can_offer_to_verify_a_flagged_detail_but_cannot_guess_it(self):
        original = (
            "Bonsoir,\n\nJe vends mon projecteur pour 150 $. Il est en bon état et je fournis le câble "
            "d’alimentation. La lampe fonctionne encore 4 minutes. Je m’en servais pour regarder des films "
            "dans mon salon. Le prix est négociable. Je peux vous montrer comment installer le projecteur "
            "et le ranger après chaque utilisation. Si cela vous intéresse, envoyez-moi un message.\n\nCamille"
        )
        revised = (
            "Bonjour,\n\nJe vends mon projecteur en bon état avec son câble d’alimentation. "
            "C’est une option pratique pour regarder des films à la maison. Je peux vous montrer comment "
            "l’installer et vérifier avec vous l’état de la lampe lors d’un essai jeudi. "
            "Vous pourrez ainsi juger de la qualité de l’image.\n\n"
            "J’en demande 150 $, mais le prix est négociable. Si vous êtes intéressé, écrivez-moi pour "
            "convenir d’un rendez-vous.\n\nCamille"
        )
        cut = {"quote": "La lampe fonctionne encore 4 minutes.", "decision": "Cut",
               "why": "Verify the remaining lamp life before including this figure."}
        for draft, relevance, expected in (
            (revised, [cut], revised),
            (revised, [], ""),
            (revised.replace("l’état de la lampe", "s’il reste au moins 400 minutes d’autonomie"), [cut], ""),
            (revised.replace("150 $", "un prix modique"), [cut], ""),
        ):
            with self.subTest(expected_valid=bool(expected), draft=draft, relevance=relevance):
                report = {
                    **self._provider_report(), "gradeEvidenceIds": ["E1"],
                    "improvedResponse": draft, "relevance": [{**entry, "replacement": ""} for entry in relevance],
                }
                with patch.object(evaluation, "request_provider_report", return_value=report) as request:
                    result = writing_evaluation.score(
                        task_number=1, provider=copilot_runtime.DEFAULT,
                        subject="Rédigez une annonce pour vendre votre projecteur. Un essai est possible jeudi.",
                        response=original, word_count=_ee_word_count(original), word_min=60, word_max=120,
                    )
                request.assert_called_once()
                self.assertEqual(result["improvedResponse"], expected)
                self.assertEqual(result["relevance"], relevance)
                self.assertEqual(result["score"], report["score"])

    @override_settings(EE1_EVALUATION_PROVIDER="groq")
    def test_groq_reports_ground_evidence_in_strict_mode_and_after_schema_retry(self):
        greeting = "Bonjour, j’ai trouvé une salle de sport près de chez moi."
        original = f"{greeting}\n\nÀ bientôt !"
        valid = {**self._provider_report(), "strengths": ["Not a structured strength"]}
        invalid = {**valid, "score": True}
        rejected = json.dumps({"error": {"code": "json_validate_failed", "message": original}}).encode()

        def completion(report):
            return json.dumps({"choices": [{
                "finish_reason": "stop", "message": {"content": json.dumps(report)},
            }]}).encode()

        for responses, expected in (
            ([(200, completion(valid))], "ready"),
            ([(400, rejected), (200, completion(valid))], "ready"),
            ([(400, rejected), (200, completion(invalid))], "n’a pas pu être vérifié"),
            ([(400, rejected), (400, rejected)], "json_validate_failed"),
            ([(400, b'{"error":{"code":"invalid_request_error"}}')], "invalid_request_error"),
            ([(400, b'{"error":{"code":"private_upstream_code"}}')], "HTTP 400"),
        ):
            with self.subTest(expected=expected), patch.object(
                evaluation, "HTTPSConnection", autospec=True,
            ) as transport:
                conn = transport.return_value
                conn.sock = None
                response = conn.getresponse.return_value.__enter__.return_value
                remaining = iter(responses)

                def respond(*args, **kwargs):
                    response.status, response.read.return_value = next(remaining)

                conn.request.side_effect = respond

                def score():
                    return writing_evaluation.score(
                        task_number=1, subject=self.sujet.prompt, response=original,
                        word_count=13, word_min=60, word_max=120,
                    )

                if expected == "ready":
                    report = score()
                    self.assertEqual(report["gradeEvidence"], [greeting])
                    self.assertEqual(report["criteria"][0]["quotes"], [greeting])
                    self.assertEqual(report["taskCompliance"][0]["quote"], greeting)
                    self.assertEqual(report["strengths"], [])
                else:
                    with self.assertLogs(evaluation.logger, "WARNING") as logs:
                        with self.assertRaisesRegex(evaluation.EvaluationError, expected):
                            score()
                    diagnostics = "\n".join(logs.output)
                    self.assertNotIn(greeting, diagnostics)
                    self.assertNotIn("private_upstream_code", diagnostics)
                    if responses[0][1] == rejected:
                        self.assertIn("provider HTTP 400 json_validate_failed", diagnostics)
                requests = [json.loads(call.kwargs["body"]) for call in conn.request.call_args_list]
                self.assertEqual([request["response_format"]["type"] for request in requests],
                                 ["json_schema", "json_object"][:len(responses)])
                system, user = requests[0]["messages"]
                self.assertIn("Choose CEFR first", system["content"])
                self.assertIn("an informal message to a friend does not need a more formal tone", system["content"])
                self.assertIn("FILL-IN REPORT TEMPLATE", system["content"])
                self.assertIn("improvedResponse: [Complete corrected answer", system["content"])
                self.assertNotIn("improvedPosition", system["content"])
                self.assertNotIn("MANDATORY WRITTEN REPORT", system["content"])
                self.assertNotIn("wait silently", system["content"])
                self.assertEqual(json.loads(user["content"]), {
                    "subject": self.sujet.prompt, "response": original,
                    "passages": [{"id": "E1", "text": greeting}, {"id": "E2", "text": "À bientôt !"}],
                    "wordCount": 13, "wordMin": 60, "wordMax": 120,
                })
                if len(responses) == 2:
                    self.assertEqual(requests[0]["messages"][1], requests[1]["messages"][1])

    @override_settings(EE1_EVALUATION_PROVIDER="gemini", GEMINI_API_KEY="fixture-gemini-key")
    @patch.object(evaluation, "HTTPSConnection", autospec=True)
    def test_gemini_uses_the_writing_rubric_and_grounds_its_report(self, transport):
        conn = transport.return_value
        conn.sock = None
        upstream = conn.getresponse.return_value.__enter__.return_value
        upstream.status = 200
        fixture = self._provider_report()
        fixture["criteria"]["sociolinguistic"]["rating"] = "Excellent"
        output = json.dumps(fixture)
        upstream.read.return_value = json.dumps({"candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [
                {"thought": True, "text": "Not part of the report."},
                {"text": output[:80]}, {"text": output[80:]},
            ]},
        }]}).encode()

        report = writing_evaluation.score(
            task_number=1, subject=self.sujet.prompt, response="Bonjour",
            word_count=1, word_min=60, word_max=120,
        )

        self.assertEqual((report["score"], report["cefr"], report["gradeEvidence"]), (12, "B2", ["Bonjour"]))
        self.assertEqual(report["criteria"][-1]["rating"], "Excellent")
        transport.assert_called_once()
        self.assertEqual(transport.call_args.args, ("generativelanguage.googleapis.com",))
        request = conn.request.call_args
        self.assertEqual(request.args, ("POST", "/v1beta/models/gemini-3.8-flash:generateContent"))
        self.assertEqual(request.kwargs["headers"]["x-goog-api-key"], settings.GEMINI_API_KEY)
        payload = json.loads(request.kwargs["body"])
        self.assertIn(writing_evaluation._rubric(1), payload["systemInstruction"]["parts"][0]["text"])
        self.assertEqual(json.loads(payload["contents"][0]["parts"][0]["text"]), {
            "subject": self.sujet.prompt, "response": "Bonjour", "passages": [{"id": "E1", "text": "Bonjour"}],
            "wordCount": 1, "wordMin": 60, "wordMax": 120,
        })
        self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")
        self.assertEqual(payload["generationConfig"]["responseJsonSchema"], writing_evaluation._SCHEMA)

    @override_settings(GEMINI_API_KEY="fixture-gemini-key")
    def test_gemini_retries_a_transient_failure_once_with_the_same_request_and_deadline(self):
        complete = json.dumps({"candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [{"text": json.dumps({"score": 12})}]},
        }]}).encode()
        errors = {
            503: b'{"error":{"code":503,"status":"UNAVAILABLE"}}',
            429: b'{"error":{"code":429,"status":"RESOURCE_EXHAUSTED"}}',
        }
        for statuses in ((503, 200), (503, 503), (429,)):
            with (
                self.subTest(statuses=statuses),
                patch.object(evaluation, "HTTPSConnection", autospec=True) as transport,
                patch.object(evaluation, "_post", wraps=evaluation._post) as post,
                patch.object(evaluation.time, "sleep") as backoff,
                self.assertLogs(evaluation.logger, "WARNING"),
            ):
                conn = transport.return_value
                conn.sock = None
                upstream = conn.getresponse.return_value.__enter__.return_value
                upstream.getheader.return_value = None
                pending = iter(statuses)

                def respond(*args, **kwargs):
                    upstream.status = next(pending)
                    upstream.read.return_value = errors.get(upstream.status, complete)

                conn.request.side_effect = respond
                if statuses[-1] == 200:
                    self.assertEqual(evaluation.request_gemini_report("Rubric", {}, {}), {"score": 12})
                else:
                    with self.assertRaisesRegex(evaluation.EvaluationError, f"HTTP {statuses[-1]}"):
                        evaluation.request_gemini_report("Rubric", {}, {})

                self.assertEqual(post.call_count, len(statuses))
                self.assertEqual(backoff.call_count, len(statuses) - 1)
                self.assertEqual(post.call_args.kwargs["service"], "Gemini")
                if len(statuses) == 2:
                    self.assertEqual(post.call_args_list[0], post.call_args_list[1])

    @override_settings(GEMINI_API_KEY="fixture-gemini-key")
    def test_gemini_does_not_grade_blocked_or_incomplete_responses(self):
        for reply, message in (
            ({"promptFeedback": {"blockReason": "SAFETY"}}, "Aucun bilan"),
            ({"candidates": [{"finishReason": "MAX_TOKENS"}]}, "incomplet"),
            ({"candidates": [{"finishReason": "STOP", "content": {"parts": []}}]}, "illisible"),
        ):
            with self.subTest(message=message), patch.object(
                evaluation, "_post", return_value=(json.dumps(reply).encode(), 1),
            ) as post:
                with self.assertRaisesRegex(evaluation.EvaluationError, message):
                    evaluation.request_gemini_report("Rubric", {}, {})
                post.assert_called_once()

    @override_settings(GEMINI_API_KEY="")
    @patch.object(evaluation, "_post")
    def test_gemini_grading_does_not_call_the_provider_without_a_key(self, post):
        with self.assertLogs(evaluation.logger, "WARNING"), self.assertRaises(evaluation.EvaluationError):
            evaluation.request_gemini_report("Rubric", {}, {})
        post.assert_not_called()

    @override_settings(CLOUDFLARE_WORKERS_API_KEY="fixture-workers-token", CLOUDFLARE_ACCOUNT_ID=workers_account_id)
    def test_workers_grades_with_the_same_rubric_and_evidence_checks(self):
        reply = self._workers_reply(json.dumps(self._provider_report()), reasoning_content="Not assessment feedback.")
        with patch.object(evaluation, "HTTPSConnection", autospec=True) as transport:
            conn = transport.return_value
            conn.sock = None
            upstream = conn.getresponse.return_value.__enter__.return_value
            upstream.status = 200
            upstream.read.return_value = json.dumps(reply).encode()
            report = writing_evaluation.score(
                task_number=1, subject=self.sujet.prompt, response="Bonjour",
                word_count=1, word_min=60, word_max=120, provider="cloudflare",
            )

        self.assertEqual((report["score"], report["gradeEvidence"]), (12, ["Bonjour"]))
        transport.assert_called_once()
        self.assertEqual(transport.call_args.args, ("api.cloudflare.com",))
        request = conn.request.call_args
        self.assertEqual(request.args, (
            "POST", f"/client/v4/accounts/{self.workers_account_id}/ai/run/@cf/google/gemma-4-26b-a4b-it",
        ))
        self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer fixture-workers-token")
        payload = json.loads(request.kwargs["body"])
        self.assertIn(writing_evaluation._rubric(1), payload["messages"][0]["content"])
        self.assertEqual(json.loads(payload["messages"][1]["content"])["response"], "Bonjour")
        self.assertEqual(payload["response_format"], {
            "type": "json_schema",
            "json_schema": {"name": "ee1_bilan", "strict": True, "schema": writing_evaluation._SCHEMA},
        })
        self.assertIs(payload["store"], False)

    @override_settings(CLOUDFLARE_WORKERS_API_KEY="fixture-workers-token", CLOUDFLARE_ACCOUNT_ID=workers_account_id)
    def test_workers_rejects_unsuccessful_or_malformed_replies(self):
        for reply, message in (
            ({"success": False, "errors": [{"message": "private upstream detail"}]}, "refusé"),
            (self._workers_reply("not JSON"), "illisible"),
            (self._workers_reply('{"score":12,"score":15}'), "illisible"),
            (self._workers_reply('{"score":12}', finish="length"), "incomplet"),
            (self._workers_reply(None, finish="content_filter", refusal="private upstream detail"), "Aucun bilan"),
        ):
            with (
                self.subTest(message=message),
                patch.object(evaluation, "_post", return_value=(json.dumps(reply).encode(), 1)) as post,
                self.assertLogs(evaluation.logger, "WARNING") as logs,
                self.assertRaisesRegex(evaluation.EvaluationError, message),
            ):
                evaluation.request_workers_report("Rubric", {}, {})
            self.assertNotIn("private upstream detail", "\n".join(logs.output))
            post.assert_called_once()


@override_settings(GROQ_API_KEY="fixture-groq", COPILOT_GITHUB_CLIENT_ID="")
@skipUnlessDBFeature("has_select_for_update")
@tag("database-locking")
class WritingEvaluationConnectionTests(TransactionTestCase):
    def setUp(self):
        self.user = factories.make_user("writing-worker-learner")
        self.task = factories.make_task(factories.make_part("ee"), "tache-1")
        self.client.force_login(self.user)

    def _attempt(self, **fields):
        return WritingSimulationAttempt.objects.create(
            user=self.user, task=self.task, deadline_at=timezone.now(), status="submitted",
            snapshot={"prompt": "Invitez un ami."}, body="Bonjour !", word_count=1, **fields,
        )

    def test_two_consumers_can_only_recover_one_claim_after_worker_start_fails(self):
        attempt = self._attempt()
        url = reverse("study:ee1_simulation_evaluate", args=[attempt.pk])
        with (
            patch("study.simulation.job_queue.threading.Thread.start", side_effect=RuntimeError),
            self.assertLogs("study.simulation.job_queue", "ERROR"),
        ):
            response = self.client.post(url, {"provider": "groq", "consent": True}, content_type="application/json")
        self.assertEqual(response.status_code, 202)
        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.evaluation_queued_at)
        self.assertIsNone(attempt.evaluation_started_at)
        self.assertIsNone(attempt.evaluation_lease_until)
        barrier = Barrier(2, timeout=10)

        def claim():
            try:
                barrier.wait()
                return writing_simulation._claim_evaluation(copilot=False)[0]
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(claim) for _ in range(2)]
            jobs = [request.result(timeout=10) for request in requests]
        (job,) = [job for job in jobs if job is not None]
        self.assertEqual((job.attempt_id, job.queued_at), (attempt.pk, attempt.evaluation_queued_at))
        with patch.object(writing_evaluation, "score", return_value={"score": 12}) as score:
            job.run()
        score.assert_called_once()
        self.assertEqual(self.client.get(url).json()["report"], {"score": 12})

    def test_restart_drains_http_while_copilot_waits_without_a_lease_or_credentials(self):
        http, linked = self._attempt(), self._attempt()
        with patch.object(writing_simulation.evaluations, "wake"):
            writing_simulation._queue_evaluation(linked, "copilot-mai", timezone.now(), copilot_link_id=42)
            writing_simulation._queue_evaluation(http, "groq", timezone.now())
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(copilot_runtime, "_SLOT_PATH", Path(directory) / "copilot.lock"))
        queue = writing_simulation.evaluations
        with (
            patch.object(copilot_runtime, "linked_report_transport") as transport,
            patch.object(writing_evaluation, "score", return_value={"score": 12}) as score,
        ):
            with copilot_runtime.runtime_slot():
                queue.wake()
                queue.wake("copilot-mai")
                waiting = queue._threads[True]
                runner = queue._threads.get(False)
                if runner is not None:
                    runner.join(10)
                http.refresh_from_db()
                self.assertEqual(http.evaluation_status, "ready")
                linked.refresh_from_db()
                self.assertIsNotNone(linked.evaluation_queued_at)
                self.assertIsNone(linked.evaluation_lease_until)
                transport.assert_not_called()
            waiting.join(10)
            self.assertFalse(waiting.is_alive())
        self.assertEqual([call.kwargs["provider"] for call in score.call_args_list], ["groq", "copilot-mai"])
        self.assertEqual(transport.call_args.args, (self.user.pk, "copilot-mai", 42))
        linked.refresh_from_db()
        self.assertEqual(linked.evaluation_status, "ready")

    def test_worker_closes_persistent_connections_before_grading_and_after_saving(self):
        started = timezone.now()
        attempt = self._attempt(evaluation_status="processing", evaluation_started_at=started)
        report = {"score": 12}
        open_at_grading = []

        def score(**kwargs):
            open_at_grading.append(connection.connection is not None)
            return report

        with (
            patch.dict(connection.settings_dict, {"CONN_MAX_AGE": 60}),
            patch.object(writing_evaluation, "score", side_effect=score),
        ):
            writing_simulation.run_evaluation(attempt.pk, started, writing_simulation.SPECS[1])
            self.assertIsNone(connection.connection)
        self.assertEqual(open_at_grading, [False])
        attempt.refresh_from_db()
        self.assertEqual((attempt.evaluation_status, attempt.evaluation), ("ready", report))
