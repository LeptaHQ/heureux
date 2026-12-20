from itertools import islice

from django.db import migrations, models


BATCH_SIZE = 500


def _batches(items):
    items = iter(items)
    while batch := list(islice(items, BATCH_SIZE)):
        yield batch


def _clean_sessions(sessions, cards, slugs, categories):
    # SET_NULL handles foreign keys, not saved deck scopes or the JSON revisit queue.
    sessions.filter(models.Q(scope__test__in=slugs) | models.Q(scope__category__in=categories)).update(
        scope={}, current_card=None, previous_card=None, previous_review=None,
        revisit_seen_card_ids=[], presentation_token="",
    )
    sessions.filter(current_card__in=cards).update(presentation_token="")
    queues = sessions.exclude(revisit_seen_card_ids=[]).only("revisit_seen_card_ids").order_by("pk")
    for batch in _batches(queues.iterator(chunk_size=BATCH_SIZE)):
        ids = {
            int(pk) for session in batch for pk in session.revisit_seen_card_ids
            if str(pk).isdecimal()
        }
        removed = set()
        for keys in _batches(ids):
            removed.update(map(str, cards.filter(pk__in=keys).values_list("pk", flat=True)))
        changed = []
        for session in batch:
            seen = session.revisit_seen_card_ids
            kept = [pk for pk in seen if str(pk) not in removed]
            if kept != seen:
                session.revisit_seen_card_ids = kept
                changed.append(session)
        sessions.bulk_update(changed, ["revisit_seen_card_ids"], batch_size=BATCH_SIZE)


def reset_reading_catalogue(apps, schema_editor):
    alias = schema_editor.connection.alias

    def rows(name):
        return apps.get_model("study", name).objects.using(alias)

    tests = rows("ComprehensionTest").filter(mode="ecrite")
    slugs = set(tests.values_list("slug", flat=True))
    phrases = rows("Phrase").order_by()
    links = phrases.model.source_questions.through.objects.using(alias)
    written = links.filter(comprehensionquestion__test__mode="ecrite")
    # Old imports could leave inactive CE entries without their question links.
    # A phrase with another source still owns its cards and review history.
    exclusive = phrases.filter(
        models.Q(pk__in=written.values("phrase_id")) | models.Q(phrase_id__regex=r"^CE[0-9]{2}V[0-9]{3}$"),
        tier="comprehension", vocabulary_theme__isnull=True, source_prompts__isnull=True,
    ).exclude(pk__in=links.exclude(comprehensionquestion__test__mode="ecrite").values("phrase_id"))
    removed = dict(exclusive.values_list("pk", "phrase_id"))
    categories = rows("PhraseCategory").filter(pk__in=exclusive.values("category_id")).exclude(
        pk__in=phrases.exclude(pk__in=exclusive.values("pk")).values("category_id"),
    )
    empty_categories = dict(categories.values_list("pk", "slug"))
    cards = rows("Card").filter(phrase_id__in=exclusive.values("pk"))

    _clean_sessions(rows("ReviewSession"), cards, slugs, set(empty_categories.values()))

    annotations = rows("Annotation")
    codes = set(removed.values())
    # Include the reading URLs used before the skill and public URL migrations.
    annotations.filter(
        models.Q(source_path__startswith="/comprehension/ecrite/")
        | models.Q(source_path__startswith="/comprehension/ce/")
        | models.Q(source_path__startswith="/comprehension-ecrite/")
        | models.Q(source_path__startswith="/ce/"),
        task__isnull=True,
    ).delete()
    category_paths = {f"/vocabulaire/categories/{slug}/" for slug in empty_categories.values()}
    marks = annotations.filter(
        models.Q(source_key__startswith="phrase:") | models.Q(source_path__startswith="/vocabulaire/categories/")
    ).order_by("pk").values_list("pk", "source_key", "source_path")
    for batch in _batches(marks.iterator(chunk_size=BATCH_SIZE)):
        ids = [
            pk for pk, key, path in batch
            if (key.split(":", 2)[1] in codes if key.startswith("phrase:")
                else path.partition("?")[0].partition("#")[0] in category_paths)
        ]
        annotations.filter(pk__in=ids).delete()

    # Answers protect their question and choice until the attempt is removed.
    attempts = rows("ComprehensionAttempt").filter(test__in=tests)
    for targets in (attempts, cards):
        while ids := list(targets.order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE]):
            targets.filter(pk__in=ids).delete()
    for ids in _batches(removed):
        phrases.filter(pk__in=ids).delete()
    rows("PhraseCategory").filter(pk__in=empty_categories, phrases__isnull=True).delete()
    tests.delete()


class Migration(migrations.Migration):
    dependencies = [("study", "0096_shared_expression_models")]

    operations = [migrations.RunPython(reset_reading_catalogue, migrations.RunPython.noop)]
