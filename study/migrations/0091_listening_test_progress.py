from django.db import migrations, models


def retire_old_listening_tests(apps, schema_editor):
    db = schema_editor.connection.alias
    tests = apps.get_model("study", "ComprehensionTest").objects.using(db)
    attempts = apps.get_model("study", "ComprehensionAttempt").objects.using(db)
    retired = tests.filter(
        mode="orale",
        slug__in=[f"oral-test-{number}" for number in (1, 4, 5, 6, 8, 9, 10)],
    )
    # Answers protect their question and choice until the owning attempt is gone.
    attempts.filter(test__in=retired).delete()
    retired.delete()

    # Keep each pinned question set, including the original 17-question edition.
    active = attempts.filter(test__mode="orale", test__slug="co-test-1", status="in_progress")
    for attempt in active.iterator(chunk_size=50):
        questions = attempt.content_snapshot.get("questions", [])
        answered = set(attempt.answers.using(db).values_list("question_id", flat=True))
        remaining = [q["number"] for q in questions if q["id"] not in answered]
        if remaining and attempt.current_question != min(remaining):
            attempts.filter(pk=attempt.pk).update(current_question=min(remaining))


class Migration(migrations.Migration):
    dependencies = [("study", "0090_listening_notebook")]

    operations = [
        migrations.AddField(
            model_name="comprehensionattempt",
            name="counts_for_progress",
            field=models.BooleanField(default=True, db_default=True),
        ),
        migrations.RunPython(retire_old_listening_tests, migrations.RunPython.noop),
    ]
