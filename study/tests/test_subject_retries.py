"""À refaire marks a private subject without changing study activity."""

from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.template import Context
from django.test import Client, RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from study.catalogue import loader as content
from study.models import (
    Card,
    MemoryQuestionProgress,
    Prompt,
    Response,
    SubjectRetry,
    Task,
    WritingSujet,
    WritingSujetCompletion,
)
from study.navigation.routing import prompt_detail_url, response_detail_url, theme_detail_url
from study.navigation.routing import FORMULATION_ROUTE_NAMES
from study.review.progress import subject_progress_by_response
from study.templatetags.study_retries import subject_retry

from . import factories
from .formulation_fixtures import formulation_catalog, mock_catalog


class SubjectRetryTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("retry-owner")
        self.other = factories.make_user("other-retry-owner")
        self.task = factories.make_task(factories.make_part("eo"), "tache-3")
        self.response = factories.make_response(
            theme=factories.make_theme("retry-theme", task=self.task),
        )
        self.writing_task = factories.make_task(factories.make_part("ee"), "tache-1")
        self.sujet = factories.make_writing_sujet(task=self.writing_task)
        self.client.force_login(self.user)

    def url(self, *, task=None, target_type="response", target_id=None):
        task = task or self.task
        return reverse("study:subject_retry", args=[
            task.part.slug, task.slug, target_type,
            self.response.pk if target_id is None else target_id,
        ])

    def save(self, value, **kwargs):
        return self.client.post(
            self.url(**kwargs), {"retry": value},
            HTTP_X_REQUESTED_WITH="fetch",
        )

    def test_retry_is_persistent_idempotent_private_and_independent_of_progress(self):
        initial = subject_progress_by_response(self.user, {self.response.pk})
        cards = list(Card.objects.values())
        for value in ("1", "1", "0", "0"):
            with self.subTest(value=value):
                result = self.save(value)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json(), {
                    "key": f"response:{self.response.pk}", "retry": value == "1",
                })
                self.assertEqual(
                    SubjectRetry.objects.filter(user=self.user).count(),
                    int(value),
                )
                self.assertEqual(list(Card.objects.values()), cards)
                self.assertEqual(
                    subject_progress_by_response(self.user, {self.response.pk}), initial,
                )
        self.save("1")
        self.client.force_login(self.other)
        self.save("0")
        self.assertTrue(SubjectRetry.objects.filter(user=self.user).exists())
        self.assertFalse(SubjectRetry.objects.filter(user=self.other).exists())
        self.save("1")
        self.assertEqual(SubjectRetry.objects.count(), 2)

    def test_database_enforces_exactly_one_target_and_unique_user_target(self):
        invalid_targets = (
            {},
            {"formulation_key": ""},
            {"response": self.response, "sujet": self.sujet},
            {"response": self.response, "training_task": self.task},
            {"response": self.response, "formulation_key": "formulation:ee1:v1:cadre-0"},
        )
        for target in invalid_targets:
            with self.subTest(target=target), self.assertRaises(IntegrityError):
                with transaction.atomic():
                    SubjectRetry.objects.create(user=self.user, **target)
        for target in (
            {"response": self.response}, {"sujet": self.sujet}, {"training_task": self.task},
            {"formulation_key": "formulation:ee1:v1:cadre-0"},
        ):
            SubjectRetry.objects.create(user=self.user, **target)
            with self.subTest(target=target), self.assertRaises(IntegrityError):
                with transaction.atomic():
                    SubjectRetry.objects.create(user=self.user, **target)
            SubjectRetry.objects.create(user=self.other, **target)

    def test_formulation_bookmarks_are_private_task_scoped_and_independent_of_learning(self):
        keys = set()
        for tache in (1, 2, 3):
            task = factories.make_task(self.writing_task.part, f"tache-{tache}")
            catalog = formulation_catalog(tache=tache)
            entry = catalog.entries[0]
            keys.add(entry.content_key)
            url = reverse("study:formulation_retry", args=[task.slug, entry.slug])
            with self.subTest(tache=tache), mock_catalog(catalog):
                for value in ("1", "1", "0", "0", "1"):
                    result = self.client.post(url, {"retry": value}, HTTP_X_REQUESTED_WITH="fetch")
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json(), {
                        "key": f"formulation:{entry.content_key}", "retry": value == "1",
                    })
                    self.assertEqual(SubjectRetry.objects.filter(
                        user=self.user, formulation_key=entry.content_key,
                    ).count(), int(value))
                    self.assertFalse(MemoryQuestionProgress.objects.filter(
                        user=self.user, question_key=entry.content_key,
                    ).exists())
                progress = reverse(FORMULATION_ROUTE_NAMES[tache]["progress"], args=[entry.slug])
                self.assertEqual(self.client.post(progress, {"completed": "1"}).status_code, 302)
                self.client.post(url, {"retry": "0"})
                self.assertTrue(MemoryQuestionProgress.objects.filter(
                    user=self.user, question_key=entry.content_key,
                ).exists())
                self.client.post(url, {"retry": "1"})
                self.client.force_login(self.other)
                self.client.post(url, {"retry": "0"})
                self.assertTrue(SubjectRetry.objects.filter(
                    user=self.user, formulation_key=entry.content_key,
                ).exists())
                self.assertFalse(SubjectRetry.objects.filter(
                    user=self.other, formulation_key=entry.content_key,
                ).exists())
                self.client.force_login(self.user)
        self.assertEqual(set(SubjectRetry.objects.filter(
            user=self.user,
        ).values_list("formulation_key", flat=True)), keys)

    def test_formulation_retry_validates_targets_states_and_return_urls(self):
        catalog = formulation_catalog(tache=1)
        entry = catalog.entries[0]
        url = reverse("study:formulation_retry", args=[self.writing_task.slug, entry.slug])
        detail = reverse(FORMULATION_ROUTE_NAMES[1]["entry"], args=[entry.slug])
        with mock_catalog(catalog):
            self.assertEqual(self.client.get(url).status_code, 405)
            for payload in ({}, {"retry": ""}, {"retry": ["0", "1"]}):
                with self.subTest(payload=payload):
                    self.assertEqual(self.client.post(
                        url, payload, HTTP_X_REQUESTED_WITH="fetch",
                    ).status_code, 400)
            self.assertRedirects(
                self.client.post(url, {"retry": "1", "next": "https://example.com/"}),
                detail, fetch_redirect_response=False,
            )
            next_url = reverse(FORMULATION_ROUTE_NAMES[1]["function"], args=[entry.category]) + "?q=PREVENTION"
            self.assertRedirects(
                self.client.post(url, {"retry": "0", "next": next_url}),
                next_url, fetch_redirect_response=False,
            )
            missing = reverse("study:formulation_retry", args=[self.writing_task.slug, "missing"])
            self.assertEqual(self.client.post(missing, {"retry": "1"}).status_code, 404)
            self.writing_task.available = False
            self.writing_task.save(update_fields=["available"])
            self.assertEqual(self.client.post(url, {"retry": "1"}).status_code, 404)
            self.client.logout()
            self.assertEqual(self.client.post(url, {"retry": "1"}).status_code, 302)

    def test_rejects_bad_state_task_target_method_and_anonymous_requests(self):
        for value in ("yes", "", "2"):
            self.assertEqual(self.save(value).status_code, 400)
        self.assertEqual(self.client.post(self.url()).status_code, 400)
        self.assertEqual(self.client.post(self.url(), {"retry": ["0", "1"]}).status_code, 400)
        self.assertEqual(self.client.get(self.url()).status_code, 405)
        wrong_task = factories.make_task(self.task.part, "tache-2")
        for kwargs in (
            {"task": wrong_task},
            {"target_type": "unknown"},
            {"target_type": "writing-sujet", "target_id": self.sujet.pk},
            {"target_id": self.response.pk + 100000},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.save("1", **kwargs).status_code, 404)
        self.assertFalse(SubjectRetry.objects.exists())
        self.client.logout()
        self.assertEqual(self.save("1").status_code, 302)

    def test_rejects_inactive_response_prompt_theme_and_writing_sujet(self):
        prompt = self.response.prompts.get(is_canonical=True)
        for target in (self.response, prompt, self.response.theme):
            with self.subTest(model=type(target).__name__):
                target.is_active = False
                target.save(update_fields=["is_active"])
                self.assertEqual(self.save("1").status_code, 404)
                target.is_active = True
                target.save(update_fields=["is_active"])
        self.sujet.is_active = False
        self.sujet.save(update_fields=["is_active"])
        self.assertEqual(self.save(
            "1", task=self.writing_task, target_type="writing-sujet",
            target_id=self.sujet.pk,
        ).status_code, 404)
        self.assertFalse(SubjectRetry.objects.exists())

    def test_non_javascript_submission_redirects_and_csrf_is_required(self):
        fallback = prompt_detail_url(self.response.prompts.get(is_canonical=True))
        for next_url in ("", "//example.com", "https://example.com/"):
            self.assertRedirects(
                self.client.post(self.url(), {"retry": "1", "next": next_url}),
                fallback, fetch_redirect_response=False,
            )
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.user)
        self.assertEqual(protected.post(
            self.url(), {"retry": "0"},
            HTTP_X_REQUESTED_WITH="fetch",
        ).status_code, 403)
        self.assertTrue(SubjectRetry.objects.filter(user=self.user).exists())

    def test_equivalent_prompts_share_detail_and_directory_retry_state(self):
        alias = Prompt.objects.create(
            content_key="test:retry-alias", response=self.response,
            theme=self.response.theme, family=self.response.family,
            number=999, text="Une autre formulation du même sujet.",
        )
        self.save("1")
        for url in (
            response_detail_url(self.response),
            prompt_detail_url(alias),
            reverse("study:task_browse", args=["eo", "tache-3"]) + "?deduplicate=0",
        ):
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertContains(page, f'data-subject-retry-key="response:{self.response.pk}"')
                self.assertContains(page, 'aria-pressed="true"')
                self.assertContains(page, 'name="retry" value="0"')
        self.client.force_login(self.other)
        page = self.client.get(response_detail_url(self.response))
        self.assertNotContains(page, 'name="retry" value="0"')

    def test_writing_alias_setter_uses_canonical_target_without_completion(self):
        alias = factories.make_writing_sujet(task=self.writing_task)
        with patch(
            "study.views.library.content_module.ee_writing_canonical_slug_by_slug",
            return_value={alias.slug: self.sujet.slug},
        ):
            for value in ("1", "1", "0", "0"):
                result = self.save(
                    value, task=self.writing_task, target_type="writing-sujet",
                    target_id=alias.pk,
                )
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json(), {
                    "key": f"writing-sujet:{self.sujet.pk}",
                    "retry": value == "1",
                })
                self.assertFalse(SubjectRetry.objects.filter(sujet=alias).exists())
                self.assertEqual(
                    SubjectRetry.objects.filter(sujet=self.sujet).count(), int(value),
                )
        self.assertFalse(WritingSujetCompletion.objects.exists())
        self.assertFalse(Card.objects.exists())

    def test_oral_directory_retry_filter_uses_private_shared_response_ids(self):
        theme = self.response.theme
        canonical = self.response.prompts.get(is_canonical=True)
        alias = Prompt.objects.create(
            content_key="test:retry-filter-alias", response=self.response,
            theme=theme, family=canonical.family, number=999, text="Autre formulation.",
        )
        other = factories.make_response(theme=theme)
        fresh = factories.make_response(theme=theme)
        SubjectRetry.objects.create(user=self.user, response=self.response)
        SubjectRetry.objects.create(user=self.user, response=fresh)
        SubjectRetry.objects.create(user=self.other, response=other)
        self.client.post(
            reverse("study:subject_completion", args=["eo", "tache-3", self.response.pk]),
            {"completed": "1"},
        )
        url = reverse("study:task_browse", args=["eo", "tache-3"])
        filters = {"theme": theme.slug, "etat": "retry"}
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get(url, {**filters, "tri": "reprendre"})
        self.assertEqual(sum('FROM "study_subjectretry"' in q["sql"] for q in queries), 1)
        self.assertEqual(
            [(r["prompt"].response_id, r["progress"].status) for r in page.context["directory_selection"]["rows"]],
            [(fresh.pk, "new"), (self.response.pk, "done")],
        )
        all_publications = self.client.get(url, {**filters, "deduplicate": "0"})
        self.assertContains(all_publications, prompt_detail_url(alias))
        self.assertContains(all_publications, f'data-subject-progress-row="{self.response.pk}"', count=2)
        self.assertNotContains(all_publications, f'data-subject-progress-row="{other.pk}"')
        self.client.force_login(self.other)
        own = self.client.get(url, filters)
        self.assertEqual([r["prompt"].response_id for r in own.context["directory_selection"]["rows"]], [other.pk])

    def test_retry_ids_are_batched_per_request_user_task_and_target_type(self):
        SubjectRetry.objects.create(user=self.user, response=self.response)
        SubjectRetry.objects.create(user=self.other, sujet=self.sujet)
        request = RequestFactory().get("/")
        request.user = self.user
        context = Context({"request": request, "task": self.task})
        with self.assertNumQueries(1):
            for _ in range(25):
                self.assertTrue(subject_retry(context, response_id=self.response.pk)["marked"])
        context["task"] = self.writing_task
        with self.assertNumQueries(1):
            self.assertFalse(subject_retry(context, sujet_id=self.sujet.pk)["marked"])
        request.user = self.other
        with self.assertNumQueries(1):
            self.assertTrue(subject_retry(context, sujet_id=self.sujet.pk)["marked"])
        entry = formulation_catalog(tache=1).entries[0]
        SubjectRetry.objects.create(user=self.user, formulation_key=entry.content_key)
        request.user = self.user
        with self.assertNumQueries(1):
            for _ in range(25):
                self.assertTrue(subject_retry(context, formulation=entry)["marked"])
        with CaptureQueriesContext(connection) as queries:
            subject_progress_by_response(self.user, {self.response.pk}, summary_only=True)
        self.assertFalse(any("study_subjectretry" in row["sql"] for row in queries))

    def test_account_export_includes_all_owned_retry_targets_once(self):
        SubjectRetry.objects.create(user=self.user, response=self.response)
        SubjectRetry.objects.create(user=self.user, sujet=self.sujet)
        SubjectRetry.objects.create(user=self.user, training_task=self.task)
        SubjectRetry.objects.create(user=self.user, formulation_key="formulation:ee1:v1:cadre-0")
        SubjectRetry.objects.create(user=self.other, response=self.response)
        payload = self.client.get(reverse("study:export_account")).json()
        self.assertNotIn("subject_bookmarks", payload)
        self.assertNotIn("writing_simulation_retries", payload)
        exported = payload["subject_retries"]
        self.assertEqual(len(exported), 4)
        self.assertEqual(exported[0]["response_key"], self.response.content_key)
        self.assertIsNone(exported[0]["sujet"])
        self.assertEqual(exported[1]["sujet"], self.sujet.slug)
        self.assertEqual((exported[1]["part"], exported[1]["task"]), ("ee", "tache-1"))
        self.assertEqual(
            (exported[2]["part"], exported[2]["task"], exported[2]["response_key"], exported[2]["sujet"]),
            ("eo", "tache-3", None, None),
        )
        self.assertEqual(exported[3]["formulation_key"], "formulation:ee1:v1:cadre-0")


class SubjectRetryCatalogueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("import_content", stdout=StringIO())
        cls.user = factories.make_user("catalogue-retry-owner")

    def setUp(self):
        self.client.force_login(self.user)

    def test_oral_and_written_task_three_share_saved_state_with_one_directory_query(self):
        for part in ("eo", "ee"):
            with self.subTest(part=part):
                task = Task.objects.select_related("part").get(
                    part__slug=part, slug="tache-3",
                )
                response = Response.objects.filter(
                    theme__task=task, is_active=True,
                ).order_by("pk").first()
                SubjectRetry.objects.create(user=self.user, response=response)
                key = f'data-subject-retry-key="response:{response.pk}"'
                directory_url = reverse("study:task_browse", args=[part, task.slug])
                self.client.get(directory_url)
                with CaptureQueriesContext(connection) as queries:
                    directory = self.client.get(directory_url)
                self.assertContains(directory, key)
                self.assertContains(directory, 'name="retry" value="0"')
                self.assertNotContains(directory, 'class="icon-button prompt-copy-button"')
                self.assertEqual(
                    sum('FROM "study_subjectretry"' in row["sql"] for row in queries), 1,
                )
                saved = self.client.get(directory_url, {"etat": "retry", "tri": "az"})
                selected = saved.context["directory_selection"]["rows"]
                self.assertEqual([r["prompt"].response_id for r in selected], [response.pk])
                self.assertContains(saved, "data-t1-table-theme open", count=1)
                if part == "ee":
                    self.assertContains(saved, 'class="t1-table__versions-col">Contenu</th>')
                    self.assertContains(saved, f'{selected[0]["document_count"]} documents')
                detail = self.client.get(response_detail_url(response))
                self.assertContains(detail, key)
                self.assertContains(detail, 'name="retry" value="0"')
                self.assertContains(detail, 'data-icon="copy"')

    def test_published_writing_aliases_display_and_save_canonical_retry_state(self):
        for tache in (1, 2):
            with self.subTest(tache=tache):
                task = Task.objects.select_related("part").get(
                    part__slug="ee", slug=f"tache-{tache}",
                )
                group = content.load_ee_equivalent_groups(tache)[0]
                canonical = WritingSujet.objects.get(
                    task=task, slug=content.ee_writing_sujet_slug(group.canonical),
                )
                alias = WritingSujet.objects.get(
                    task=task, slug=content.ee_writing_sujet_slug(
                        next(member for member in group.members if member != group.canonical)
                    ),
                )
                result = self.client.post(reverse("study:subject_retry", args=[
                    "ee", task.slug, "writing-sujet", alias.pk,
                ]), {"retry": "1"}, HTTP_X_REQUESTED_WITH="fetch")
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()["key"], f"writing-sujet:{canonical.pk}")
                detail = self.client.get(reverse("study:writing_sujet_detail", args=[
                    "ee", task.slug, alias.pk,
                ]))
                self.assertContains(detail, 'name="retry" value="0"')
                self.assertContains(detail, f'data-subject-retry-key="writing-sujet:{canonical.pk}"')
                directory_url = reverse("study:task_browse", args=["ee", task.slug])
                with CaptureQueriesContext(connection) as queries:
                    directory = self.client.get(directory_url)
                self.assertContains(directory, f'data-subject-retry-key="writing-sujet:{canonical.pk}"')
                self.assertNotContains(directory, f'data-subject-retry-key="writing-sujet:{alias.pk}"')
                self.assertEqual(
                    sum('FROM "study_subjectretry"' in row["sql"] for row in queries), 1,
                )
                with CaptureQueriesContext(connection) as queries:
                    saved = self.client.get(directory_url, {"etat": "retry", "tri": "az"})
                self.assertEqual(sum('FROM "study_subjectretry"' in q["sql"] for q in queries), 1)
                rows = saved.context["directory_selection"]["rows"]
                self.assertEqual([r["progress_sujet"].pk for r in rows], [canonical.pk])
                self.assertContains(saved, "data-t1-table-theme open", count=1)
                self.assertContains(saved, 'class="t1-table__versions-col">Versions</th>', count=int(tache == 1))
                publications = self.client.get(directory_url, {"etat": "retry", "deduplicate": "0"})
                self.assertEqual(len(publications.context["directory_selection"]["rows"]), len(group.members))
                alias_url = reverse("study:writing_sujet_detail", args=["ee", task.slug, alias.pk])
                self.assertContains(publications, f'href="{alias_url}?deduplicate=0"')
                self.assertContains(publications, f'href="{directory_url}?deduplicate=0" aria-label="Réinitialiser')
        self.assertFalse(WritingSujetCompletion.objects.exists())

    def test_alternate_oral_batch_and_written_month_directories_show_retry_state(self):
        batch_url = reverse("study:task_subject_batch", args=["eo", "tache-2", "janvier", 1])
        batch = self.client.get(batch_url)
        response_id = batch.context["subject_batch"]["subjects"][0]["response_id"]
        SubjectRetry.objects.create(user=self.user, response_id=response_id)
        batch = self.client.get(batch_url)
        self.assertContains(batch, f'data-subject-retry-key="response:{response_id}"')
        self.assertContains(batch, 'name="retry" value="0"')
        self.assertNotContains(batch, "data-prompt-copy-source")
        prompt = Prompt.objects.select_related("theme__task__part").filter(
            theme__task__part__slug="ee", theme__task__slug="tache-3",
            is_active=True, response__is_active=True,
        ).first()
        SubjectRetry.objects.create(user=self.user, response_id=prompt.response_id)
        month = self.client.get(theme_detail_url(prompt.theme))
        self.assertContains(month, f'data-subject-retry-key="response:{prompt.response_id}"')
        self.assertContains(month, 'name="retry" value="0"')
