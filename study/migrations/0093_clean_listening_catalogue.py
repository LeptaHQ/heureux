from django.db import migrations


def remove_obsolete_listening_tests(apps, schema_editor):
    db = schema_editor.connection.alias
    tests = apps.get_model("study", "ComprehensionTest").objects.using(db)
    attempts = apps.get_model("study", "ComprehensionAttempt").objects.using(db)
    obsolete = tests.filter(mode="orale").exclude(
        slug__in=("co-test-1", "co-test-2", "co-test-3"),
    )
    # Answers protect their question and choice until the attempt is removed.
    attempts.filter(test__in=obsolete).delete()
    obsolete.delete()


class Migration(migrations.Migration):
    dependencies = [("study", "0092_listening_simulation_and_markers")]

    operations = [
        migrations.RunPython(remove_obsolete_listening_tests, migrations.RunPython.noop),
    ]
