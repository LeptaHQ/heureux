from django.db import migrations
from django.db.models import Exists, OuterRef


def merge_bookmarks(apps, schema_editor):
    db = schema_editor.connection.alias
    Study = apps.get_model("study", "ComprehensionQuestionStudy")
    overrides = apps.get_model("study", "ComprehensionQuestionOverride").objects.using(db).filter(kind="retry")
    Study.objects.using(db).bulk_create([
        Study(user_id=user, question_id=question)
        for user, question in overrides.filter(marked=True).values_list("user_id", "question_id")
    ], ignore_conflicts=True)
    saved = Study.objects.using(db).filter(user_id=OuterRef("user_id"), question_id=OuterRef("question_id"))
    overrides.filter(Exists(saved)).delete()


class Migration(migrations.Migration):
    dependencies = [("study", "0094_recording_lease")]

    operations = [
        migrations.RunPython(merge_bookmarks, migrations.RunPython.noop),
        migrations.RemoveField(model_name="comprehensionquestionoverride", name="marked"),
    ]
