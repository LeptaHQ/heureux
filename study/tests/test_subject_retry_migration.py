from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from study.models import EO2TopicStatus, Prompt

from . import factories


BEFORE = [("study", "0083_retire_written_review")]
AFTER = [("study", "0084_unify_subject_retries")]


class SubjectRetryMigrationTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate(BEFORE)
        self.legacy = executor.loader.project_state(BEFORE).apps

    def test_existing_bookmarks_and_simulation_marks_become_one_private_set(self):
        user, other = factories.make_user(), factories.make_user()
        ee = factories.make_part("ee")
        ee1 = factories.make_task(ee, "tache-1")
        ee2 = factories.make_task(ee, "tache-2")
        ee3 = factories.make_task(ee, "tache-3")
        eo2 = factories.make_task(factories.make_part("eo"), "tache-2")
        message = factories.make_writing_sujet(ee1, slug="same-slug")
        hidden = factories.make_writing_sujet(ee2, slug="same-slug")
        hidden.is_active = False
        hidden.save(update_fields=["is_active"])
        comparison = factories.make_response(theme=factories.make_theme("ee3", task=ee3))
        theme = factories.make_theme("eo2", task=eo2)
        oral = factories.make_response(theme=theme)
        other_oral = factories.make_response(theme=theme)
        prompt = oral.prompts.get()
        equivalent = Prompt.objects.create(
            content_key="legacy:equivalent", response=oral, theme=theme, family=prompt.family,
            number=999, text="Autre publication",
        )
        created_at = timezone.now()
        old_bookmarks = self.legacy.get_model("study", "SubjectBookmark").objects
        old_bookmarks.create(user_id=user.pk, sujet_id=message.pk, created_at=created_at)
        old_bookmarks.create(user_id=user.pk, response_id=oral.pk)
        old_bookmarks.create(user_id=other.pk, response_id=other_oral.pk)
        old_writing = self.legacy.get_model("study", "WritingSimulationRetry").objects
        for task, key in ((ee1, message.slug), (ee2, hidden.slug), (ee3, comparison.content_key), (ee1, "deleted")):
            old_writing.create(user_id=user.pk, task_id=task.pk, subject_key=key)
        old_eo2 = self.legacy.get_model("study", "EO2TopicStatus").objects
        for key in (prompt.content_key, equivalent.content_key, ""):
            old_eo2.create(user_id=user.pk, subject_key=key, done=key == prompt.content_key, retry=True)
        old_eo2.create(user_id=user.pk, subject_key=other_oral.prompts.get().content_key, done=True, retry=False)

        with self.assertLogs("study.migrations.0084_unify_subject_retries", level="WARNING") as logged:
            MigrationExecutor(connection).migrate(AFTER)
        self.assertIn("Skipped 1 legacy retry markers", logged.output[0])

        retries = MigrationExecutor(connection).loader.project_state(AFTER).apps.get_model("study", "SubjectRetry")
        self.assertEqual(
            set(retries.objects.values_list("user_id", "response_id", "sujet_id", "training_task_id")),
            {(user.pk, None, message.pk, None), (user.pk, None, hidden.pk, None),
             (user.pk, comparison.pk, None, None), (user.pk, oral.pk, None, None),
             (user.pk, None, None, eo2.pk), (other.pk, other_oral.pk, None, None)},
        )
        self.assertEqual(retries.objects.get(user_id=user.pk, sujet_id=message.pk).created_at, created_at)
        self.assertEqual(
            set(EO2TopicStatus.objects.filter(user=user, done=True).values_list("subject_key", flat=True)),
            {prompt.content_key, other_oral.prompts.get().content_key},
        )

        MigrationExecutor(connection).migrate(BEFORE)
        self.assertEqual(
            set(old_writing.filter(user_id=user.pk).values_list("task_id", "subject_key")),
            {(ee1.pk, message.slug), (ee2.pk, hidden.slug), (ee3.pk, comparison.content_key)},
        )
        self.assertEqual(
            set(old_eo2.filter(user_id=user.pk, retry=True).values_list("subject_key", flat=True)),
            {prompt.content_key, equivalent.content_key, ""},
        )
        self.assertTrue(old_eo2.get(user_id=user.pk, subject_key=prompt.content_key).done)


class FormulationRetryMigrationTests(TransactionTestCase):
    def test_existing_subject_retries_survive_forward_and_reverse_migration(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate(AFTER)
        retries = executor.loader.project_state(AFTER).apps.get_model("study", "SubjectRetry")
        user = factories.make_user()
        task = factories.make_task(factories.make_part("eo"))
        response = factories.make_response(theme=factories.make_theme(task=task))
        sujet = factories.make_writing_sujet(
            factories.make_task(factories.make_part("ee"), "tache-1"),
        )
        for target in ({"response_id": response.pk}, {"sujet_id": sujet.pk}, {"training_task_id": task.pk}):
            retries.objects.create(user_id=user.pk, **target)
        fields = ("pk", "user_id", "response_id", "sujet_id", "training_task_id", "created_at")
        original = list(retries.objects.order_by("pk").values_list(*fields))

        updated = [("study", "0085_formulation_retry_markers")]
        MigrationExecutor(connection).migrate(updated)
        retries = MigrationExecutor(connection).loader.project_state(updated).apps.get_model("study", "SubjectRetry")
        self.assertEqual(list(retries.objects.order_by("pk").values_list(*fields)), original)
        self.assertFalse(retries.objects.filter(formulation_key__isnull=False).exists())
        retries.objects.create(user_id=user.pk, formulation_key="formulation:ee1:v1:cadre-0")

        MigrationExecutor(connection).migrate(AFTER)
        retries = MigrationExecutor(connection).loader.project_state(AFTER).apps.get_model("study", "SubjectRetry")
        self.assertEqual(list(retries.objects.order_by("pk").values_list(*fields)), original)
