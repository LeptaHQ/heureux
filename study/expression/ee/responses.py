"""Learner-owned writing versions without changing shared models or their indices."""

import hashlib
import json
from collections import Counter
from types import SimpleNamespace
from urllib.parse import urlencode

from django.urls import reverse
from django.db.models import Q

from study.db.querysets import published_writing_sujets
from study.models import WritingResponseOverride
from study.navigation.routing import subject_representatives


def overrides_by_sujet(user, sujet_ids, *, metadata_only=False):
    """Optionally return only deletion/body-truthiness flags for version counts."""
    result = {}
    rows = WritingResponseOverride.objects.filter(user=user, sujet_id__in=sujet_ids)
    if metadata_only:
        for sujet, key, deleted, has_body in rows.order_by().annotate(
            _has_body=~Q(body=""),
        ).values_list("sujet_id", "version_key", "is_deleted", "_has_body"):
            result.setdefault(sujet, {})[key] = SimpleNamespace(is_deleted=deleted, body=has_body)
        return result
    for override in rows:
        result.setdefault(override.sujet_id, {})[override.version_key] = override
    return result


def model_version_keys(models):
    keys = []
    occurrences = Counter()
    for source in models:
        digest = hashlib.sha256(
            json.dumps(source, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        occurrences[digest] += 1
        keys.append(f"{digest}-{occurrences[digest]}")
    return keys


def active_model_version_count(models, overrides):
    """Count visible shared versions without loading their database JSON."""
    return sum(
        not (
            (override := overrides.get(key)) is not None
            and override.is_deleted
        )
        for key in model_version_keys(models)
    )


def replaced_model_key(models, overrides, *, has_personal):
    """Let an existing personal answer replace the unedited first model."""
    if not has_personal or not models:
        return None
    key = model_version_keys(models)[0]
    override = overrides.get(key)
    if override is not None and (override.body or override.is_deleted):
        return None
    return key


def writing_model_versions(sujet, overrides):
    versions = []
    models = sujet.model_versions
    for number, (source, key) in enumerate(zip(models, model_version_keys(models)), 1):
        override = overrides.get(key)
        if override is not None and override.is_deleted:
            continue
        content = dict(source)
        if override is not None and override.body:
            content.update(body=override.body, origin="personal")
        versions.append({
            "key": key,
            "number": number,
            "copy_key": f"model-{number}",
            "content": content,
        })
    return versions


def visible_writing_models(sujet, overrides, *, has_personal):
    replaced = replaced_model_key(sujet.model_versions, overrides, has_personal=has_personal)
    return [card for card in writing_model_versions(sujet, overrides) if card["key"] != replaced]


def writing_theme_subjects(task_id, category, canonical_slugs, *, deduplicate):
    items = list(published_writing_sujets().filter(
        task_id=task_id, category=category,
    ).defer("versions").order_by("order", "pk"))
    if deduplicate:
        items = list(subject_representatives(
            items, key=lambda item: canonical_slugs.get(item.slug, item.slug),
        ).values())
    return items


def writing_subject_navigation(sujet, canonical_slugs, *, deduplicate):
    items = writing_theme_subjects(
        sujet.task_id, sujet.category, canonical_slugs, deduplicate=deduplicate,
    )

    def key(item):
        return canonical_slugs.get(item.slug, item.slug) if deduplicate else item.pk

    selected = key(sujet)
    position = next(index for index, item in enumerate(items, 1) if key(item) == selected)
    return items, position


def model_update_targets(sujets_by_slug, migrations):
    aliases = {
        (slug, key): (target["subject"], target["key"])
        for slug, updates in migrations.items() for key, target in updates.items()
    }
    keys_by_slug = {
        slug: model_version_keys(sujet.model_versions)
        for slug, sujet in sujets_by_slug.items()
    }
    targets = {}
    for source in aliases:
        if source[0] not in sujets_by_slug:
            continue
        target = source
        visited = set()
        while target[1] not in keys_by_slug.get(target[0], ()):
            if target in visited or target not in aliases:
                raise ValueError(f"Unresolved writing model key update: {source}")
            visited.add(target)
            target = aliases[target]
        destination = sujets_by_slug[target[0]]
        targets[(sujets_by_slug[source[0]].pk, source[1])] = (
            destination, target[1], keys_by_slug[target[0]].index(target[1]) + 1
        )
    return targets


def remap_model_overrides(targets):
    """Carry private edits/deletions only across explicitly declared model edits."""
    if not targets:
        return 0
    sujet_ids = {sujet_id for sujet_id, _ in targets}
    sujet_ids.update(destination.pk for destination, _, _ in targets.values())
    rows = list(WritingResponseOverride.objects.select_for_update().filter(
        sujet_id__in=sujet_ids,
    ).order_by("-updated_at", "-pk"))
    occupied = {(row.user_id, row.sujet_id, row.version_key) for row in rows}
    changed = []
    conflicts = 0
    for row in rows:
        target = targets.get((row.sujet_id, row.version_key))
        if target is None:
            continue
        destination, version_key, number = target
        if (row.sujet_id, row.version_key) == (destination.pk, version_key):
            continue
        # Hiding a former alternative must not hide a new subject's sole main model.
        if row.is_deleted and row.sujet_id != destination.pk and number == 1:
            conflicts += 1
            continue
        key = (row.user_id, destination.pk, version_key)
        if key in occupied:
            conflicts += 1
            continue
        occupied.add(key)
        row.sujet_id = destination.pk
        row.version_key = version_key
        changed.append(row)
    WritingResponseOverride.objects.bulk_update(changed, ["sujet", "version_key"])
    return conflicts


def writing_version_edit_url(part_slug, task_slug, sujet_id, version_key):
    return (
        reverse("study:writing_sujet_edit", args=[part_slug, task_slug, sujet_id])
        + "?"
        + urlencode({"version": version_key})
    )
