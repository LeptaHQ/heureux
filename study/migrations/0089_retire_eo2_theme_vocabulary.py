from itertools import islice

from django.db import migrations, models


BATCH_SIZE = 500
CATEGORIES = ("Thème · Mots clés", "Thème · Expressions utiles", "Thème · Fragments de phrase")
DIRECTORY = "/expression/orale/tache-2/vocabulaire-par-theme/"


def _batches(items):
    items = iter(items)
    while batch := list(islice(items, BATCH_SIZE)):
        yield batch


def _clean_sessions(sessions, cards, themes, prompts, categories):
    theme_slugs = set(themes.values_list("slug", flat=True))
    prompt_ids = set(map(str, prompts.values_list("pk", flat=True)))
    response_ids = set(map(str, prompts.values_list("response_id", flat=True)))
    fields = (
        "scope", "current_card", "previous_card", "previous_review",
        "presentation_token", "revisit_seen_card_ids",
    )
    rows = sessions.select_related("previous_review").only(
        *fields, "previous_review__card_id",
    ).order_by("pk")
    for batch in _batches(rows.iterator(chunk_size=BATCH_SIZE)):
        references = {
            int(pk) for row in batch
            for pk in (
                row.current_card_id, row.previous_card_id,
                row.previous_review.card_id if row.previous_review_id else None,
                *(row.revisit_seen_card_ids or []),
            )
            if str(pk).isdecimal()
        }
        removed = set()
        for ids in _batches(references):
            removed.update(cards.filter(pk__in=ids).values_list("pk", flat=True))
        changed = []
        for row in batch:
            scope = row.scope if isinstance(row.scope, dict) else {}
            deck = scope.get("kind") == "theme_vocab" or scope.get("content") == "theme_vocabulary"
            retired = scope.get("category") in categories or (
                deck and not scope.get("test") and scope.get("part") in (None, "eo") and (
                    scope.get("task") == "tache-2"
                    or (not scope.get("task") and (
                        scope.get("theme") in theme_slugs
                        or str(scope.get("prompt")) in prompt_ids
                        or str(scope.get("response")) in response_ids
                        or not any(scope.get(key) for key in ("theme", "prompt", "response", "category"))
                    ))
                )
            )
            current = row.current_card_id in removed
            previous = row.previous_card_id in removed or (
                row.previous_review_id and row.previous_review.card_id in removed
            )
            seen = [
                pk for pk in (row.revisit_seen_card_ids or [])
                if not (str(pk).isdecimal() and int(pk) in removed)
            ]
            if not (retired or current or previous or seen != row.revisit_seen_card_ids):
                continue
            if retired:
                row.scope = {}
            if retired or current:
                row.current_card_id = None
                row.presentation_token = ""
            if retired or previous:
                row.previous_card_id = None
                row.previous_review_id = None
            row.revisit_seen_card_ids = [] if retired else seen
            changed.append(row)
        sessions.bulk_update(changed, fields, batch_size=BATCH_SIZE)


def retire_eo2_theme_vocabulary(apps, schema_editor):
    alias = schema_editor.connection.alias

    def rows(name):
        return apps.get_model("study", name).objects.using(alias)

    themes = rows("Theme").filter(task__part__slug="eo", task__slug="tache-2").order_by()
    phrases = rows("Phrase").order_by()
    links = phrases.model.source_prompts.through.objects.using(alias)
    eo2_links = links.filter(prompt__theme__in=themes)
    categories = rows("PhraseCategory").filter(name__in=CATEGORIES)
    candidates = phrases.filter(tier="theme").filter(
        models.Q(pk__in=eo2_links.values("phrase_id"))
        | models.Q(vocabulary_theme__in=themes)
        | models.Q(category__in=categories)
    )
    # Cards and grades belong to a phrase, not to a particular task. Even
    # inactive sources elsewhere must keep their history.
    exclusive = candidates.exclude(
        models.Q(pk__in=links.exclude(prompt__theme__in=themes).values("phrase_id"))
        | models.Q(source_questions__isnull=False)
        | (models.Q(vocabulary_theme__isnull=False) & ~models.Q(vocabulary_theme__in=themes))
    )
    removed = dict(exclusive.values_list("pk", "phrase_id"))
    shared = set(candidates.values_list("pk", flat=True)) - removed.keys()
    obsolete = categories.exclude(
        pk__in=phrases.exclude(pk__in=exclusive.values("pk")).values("category_id"),
    )
    cards = rows("Card").filter(phrase_id__in=exclusive.values("pk"))
    _clean_sessions(
        rows("ReviewSession"), cards,
        themes, rows("Prompt").filter(theme__in=themes), set(obsolete.values_list("slug", flat=True)),
    )

    annotations = rows("Annotation")
    codes = set(removed.values())
    sources = annotations.filter(
        models.Q(source_key__startswith="phrase:") | models.Q(source_path__startswith=DIRECTORY)
    ).order_by("pk").values_list("pk", "source_key", "source_path")
    for batch in _batches(sources.iterator(chunk_size=BATCH_SIZE)):
        ids = [
            pk for pk, key, path in batch
            if (key.split(":", 2)[1] in codes if key.startswith("phrase:") else path.startswith(DIRECTORY))
        ]
        annotations.filter(pk__in=ids).delete()

    for ids in _batches(shared):
        eo2_links.filter(phrase_id__in=ids).delete()
        phrases.filter(pk__in=ids, vocabulary_theme__in=themes).update(vocabulary_theme=None)
    # Bound the cascade into review logs and progress even on a large learner base.
    while ids := list(cards.order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE]):
        rows("Card").filter(pk__in=ids).delete()
    for ids in _batches(removed):
        phrases.filter(pk__in=ids).delete()
    categories.filter(phrases__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("study", "0088_writing_evaluation_queue"),
    ]

    operations = [
        migrations.RunPython(retire_eo2_theme_vocabulary, migrations.RunPython.noop),
    ]
