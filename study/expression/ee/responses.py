"""Shared writing models and navigation across equivalent publications."""

import hashlib
import json

from django.db.models import Q

from study.db.querysets import published_writing_sujets
from study.navigation.routing import subject_representatives


def writing_model_versions(sujet):
    cards = []
    for source in sujet.model_versions:
        digest = hashlib.sha256(
            json.dumps(source, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        cards.append({"key": f"{digest}-1", "copy_key": "model-1", "content": source})
    return cards


def writing_theme_subjects(task_id, category, *, include_slugs=()):
    return published_writing_sujets().filter(
        Q(category=category) | Q(slug__in=include_slugs), task_id=task_id,
    ).defer("versions").order_by("order", "pk")


def writing_subject_navigation(sujet, canonical_slugs, *, deduplicate):
    canonical = canonical_slugs.get(sujet.slug, sujet.slug)
    aliases = {slug for slug, target in canonical_slugs.items() if target == canonical}
    publications = list(writing_theme_subjects(sujet.task_id, sujet.category, include_slugs=aliases))
    equivalents = [item for item in publications if item.slug in aliases and item.pk != sujet.pk]
    items = [item for item in publications if item.category == sujet.category]

    def key(item):
        return canonical_slugs.get(item.slug, item.slug) if deduplicate else item.pk

    if deduplicate:
        items = list(subject_representatives(items, key=key).values())
    selected = key(sujet)
    position = next(index for index, item in enumerate(items, 1) if key(item) == selected)
    return items, position, equivalents
