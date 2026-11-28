import logging
from collections import defaultdict
from itertools import islice

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


logger = logging.getLogger(__name__)


def _batches(rows):
    rows = iter(rows)
    while batch := list(islice(rows, 500)):
        yield batch


def _lock_sources(schema_editor, *sources):
    if schema_editor.connection.vendor == "postgresql":
        tables = ", ".join(schema_editor.quote_name(source.model._meta.db_table) for source in sources)
        schema_editor.execute(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")


def _check_deferred_constraints(schema_editor):
    # Django creates FK indexes at the end of the migration, after the copy.
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def _tables(apps, schema_editor):
    db = schema_editor.connection.alias
    names = ("SubjectRetry", "WritingSimulationRetry", "EO2TopicStatus", "Task", "Prompt", "WritingSujet", "Response")
    return [apps.get_model("study", name).objects.using(db) for name in names]


def _eo2_task(tasks):
    return tasks.filter(part__slug="eo", slug="tache-2").values_list("pk", flat=True).first()


def merge_retries(apps, schema_editor):
    retries, writing, eo2, tasks, prompts, sujets, responses = _tables(apps, schema_editor)
    # Keep a write to either old store from slipping between the copy and the schema cutover.
    _lock_sources(schema_editor, writing, eo2)
    training_task = _eo2_task(tasks)
    eo2_responses = dict(prompts.filter(theme__task_id=training_task).order_by().values_list(
        "content_key", "response_id",
    )) if training_task else {}
    writing_targets = {
        (task_id, slug): {"sujet_id": pk}
        for task_id, slug, pk in sujets.filter(
            task__part__slug="ee", task__slug__in=("tache-1", "tache-2"),
        ).order_by().values_list("task_id", "slug", "pk")
    }
    writing_targets.update({
        (task_id, key): {"response_id": pk}
        for task_id, key, pk in responses.filter(
            theme__task__part__slug="ee", theme__task__slug="tache-3",
        ).order_by().values_list("theme__task_id", "content_key", "pk")
    })
    skipped = 0

    def markers():
        nonlocal skipped
        for user, task, key in writing.order_by().values_list("user_id", "task_id", "subject_key").iterator():
            target = writing_targets.get((task, key))
            if target:
                yield retries.model(user_id=user, **target)
            else:
                skipped += 1
        for user, key in eo2.filter(retry=True).order_by().values_list("user_id", "subject_key").iterator():
            if not key and training_task:
                yield retries.model(user_id=user, training_task_id=training_task)
            elif key in eo2_responses:
                yield retries.model(user_id=user, response_id=eo2_responses[key])
            else:
                skipped += 1

    for batch in _batches(markers()):
        retries.bulk_create(batch, ignore_conflicts=True)
    _check_deferred_constraints(schema_editor)
    if skipped:
        logger.warning("Skipped %d legacy retry markers whose subjects no longer exist.", skipped)


def restore_simulation_retries(apps, schema_editor):
    retries, writing, eo2, tasks, prompts, _, _ = _tables(apps, schema_editor)
    _lock_sources(schema_editor, retries)
    # A downgrade exposes the merged set in both old interfaces.
    for lookup, task_field, key_field in (
        ({"sujet__task__part__slug": "ee", "sujet__task__slug__in": ("tache-1", "tache-2")},
         "sujet__task_id", "sujet__slug"),
        ({"response__theme__task__part__slug": "ee", "response__theme__task__slug": "tache-3"},
         "response__theme__task_id", "response__content_key"),
    ):
        rows = retries.filter(**lookup).values_list("user_id", task_field, key_field).iterator()
        for batch in _batches(writing.model(user_id=user, task_id=task, subject_key=key) for user, task, key in rows):
            writing.bulk_create(batch, ignore_conflicts=True)

    training_task = _eo2_task(tasks)
    if training_task:
        publications = defaultdict(list)
        for response, key in prompts.filter(theme__task_id=training_task).values_list("response_id", "content_key"):
            publications[response].append(key)
        rows = retries.filter(response_id__in=publications).values_list("user_id", "response_id").iterator()
        markers = (
            eo2.model(user_id=user, subject_key=key, retry=True)
            for user, response in rows for key in publications[response]
        )
        for batch in _batches(markers):
            eo2.bulk_create(batch, update_conflicts=True, unique_fields=["user", "subject_key"], update_fields=["retry"])
        for batch in _batches(
            eo2.model(user_id=user, subject_key="", retry=True)
            for user in retries.filter(training_task_id=training_task).values_list("user_id", flat=True)
        ):
            eo2.bulk_create(batch, update_conflicts=True, unique_fields=["user", "subject_key"], update_fields=["retry"])
    retries.filter(training_task__isnull=False).delete()
    _check_deferred_constraints(schema_editor)


class Migration(migrations.Migration):
    dependencies = [
        ("study", "0083_retire_written_review"),
    ]

    operations = [
        migrations.RenameModel("SubjectBookmark", "SubjectRetry"),
        migrations.RemoveConstraint("subjectretry", "subject_bookmark_has_one_target"),
        migrations.RemoveConstraint("subjectretry", "unique_user_response_bookmark"),
        migrations.RemoveConstraint("subjectretry", "unique_user_writing_bookmark"),
        migrations.AddField(
            "subjectretry", "training_task",
            models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name="training_retry_markers", to="study.task",
            ),
        ),
        migrations.AlterField(
            "subjectretry", "user",
            models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, related_name="subject_retries",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            "subjectretry", "response",
            models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name="retry_markers", to="study.response",
            ),
        ),
        migrations.AlterField(
            "subjectretry", "sujet",
            models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name="retry_markers", to="study.writingsujet",
            ),
        ),
        migrations.AddConstraint(
            "subjectretry",
            models.CheckConstraint(
                condition=(
                    models.Q(response__isnull=False, sujet__isnull=True, training_task__isnull=True)
                    | models.Q(response__isnull=True, sujet__isnull=False, training_task__isnull=True)
                    | models.Q(response__isnull=True, sujet__isnull=True, training_task__isnull=False)
                ),
                name="subject_retry_has_one_target",
            ),
        ),
        migrations.AddConstraint(
            "subjectretry", models.UniqueConstraint(fields=["user", "response"], name="unique_user_response_retry"),
        ),
        migrations.AddConstraint(
            "subjectretry", models.UniqueConstraint(fields=["user", "sujet"], name="unique_user_writing_retry"),
        ),
        migrations.AddConstraint(
            "subjectretry", models.UniqueConstraint(fields=["user", "training_task"], name="unique_user_training_retry"),
        ),
        migrations.RunPython(merge_retries, restore_simulation_retries),
        migrations.RemoveField("eo2topicstatus", "retry"),
        migrations.DeleteModel("WritingSimulationRetry"),
    ]
