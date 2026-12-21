from django.db import migrations
from django.db.models import Case, Prefetch, Value, When
from django.db.models.functions import Replace


def renumber_listening_tests(apps, schema_editor):
    from study.audio.listening import PREFIX, question_spec

    def rows(name):
        return apps.get_model("study", name).objects.using(schema_editor.connection.alias)

    tests = rows("ComprehensionTest").filter(mode="orale")
    if tests.filter(slug="co-test-103").exists():
        return

    questions = rows("ComprehensionQuestion")
    choices = Prefetch("choices", queryset=rows("ComprehensionChoice").filter(is_active=True))
    renamed = {}
    # Move 40 first so 41 can take its place.
    for old, new in ((40, 103), (41, 40), (42, 101), (43, 102)):
        slug, target = f"co-test-{old}", f"co-test-{new}"
        if not tests.filter(slug=slug).update(
            slug=target, number=new, order=new, is_published=new == 40,
            title=f"Test {new}" if new == 40 else f"Test {new} · Custom",
        ):
            continue
        rows("Annotation").filter(source_path__startswith=f"/comprehension/orale/tests/{slug}/").update(
            source_path=Replace("source_path", Value(f"/{slug}/"), Value(f"/{target}/")),
        )

        # Move every take, but only the matching script gets the current fingerprint.
        moved = list(questions.filter(test__slug=target).prefetch_related(choices))
        fingerprints = []
        for question in moved:
            before = question_spec(question)
            old_key = question.content_key
            question.content_key = old_key.replace(slug, target)
            renamed[old_key] = question.content_key
            if before:
                after = question_spec(question)
                fingerprints.append(When(pk=before.fingerprint, then=Value(after.fingerprint)))
        questions.bulk_update(moved, ["content_key"])
        for model, field in (("FrenchNarration", "target_group"), ("EO3Narration", "group")):
            rows(model).filter(**{f"{field}__startswith": f"{PREFIX}co:{slug}:"}).update(
                fingerprint=Case(*fingerprints, default="fingerprint"),
                **{field: Replace(field, Value(slug), Value(target))},
            )

    images = {
        f"study/images/test-{old}.png": f"study/images/test-{new}.png"
        for old, new in (
            ("40-q1", "01-q1"), ("40-q1-serie-43", "103-q1"), ("40-q2", "103-q2"),
            ("41-q1", "40-q1"), ("42-q1", "101-q1"), ("42-q2", "101-q2"), ("43-q1", "102-q1"),
        )
    }
    pictures = list(questions.filter(test__mode="orale", listening__image__in=images))
    for question in pictures:
        question.listening["image"] = images[question.listening["image"]]
    questions.bulk_update(pictures, ["listening"])

    def update_snapshot(item):
        key = item.get("content_key")
        if key in renamed:
            item["content_key"] = renamed[key]
        script = item.get("listening", {})
        if script.get("image") in images:
            script["image"] = images[script["image"]]

    affected = questions.filter(content_key__in=set(renamed.values()) | {q.content_key for q in pictures})
    for attempt in rows("ComprehensionAttempt").filter(test_id__in=affected.values("test_id")).iterator():
        items = attempt.content_snapshot.get("questions", [])
        for item in items:
            update_snapshot(item)
        if items:
            attempt.save(update_fields=["content_snapshot"])
    for answer in rows("ComprehensionAnswer").filter(question__in=affected).iterator():
        if answer.question_snapshot:
            update_snapshot(answer.question_snapshot)
            answer.save(update_fields=["question_snapshot"])


class Migration(migrations.Migration):
    dependencies = [("study", "0098_writing_simulation_title")]

    operations = [migrations.RunPython(renumber_listening_tests, migrations.RunPython.noop)]
