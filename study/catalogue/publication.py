"""Publish each 2026 expression bank without changing private study state."""

from django.db import transaction

from study.accounts.services import acquire_study_data_lock, users_with_study_state
from study.catalogue import registry, sujets_2026
from study.models import Card, CardType, Prompt, Response, WritingSujet


def published_2026_parts():
    # EE2 and EE3 are published together; EE3 holds the writing switch state.
    return {
        part for part, prefix in sujets_2026.PROMPT_PREFIXES.items()
        if Prompt.objects.filter(content_key__startswith=prefix, is_active=True).exists()
    }


def _subject_keys(part):
    if part == "eo":
        return sujets_2026.oral().themes, ()
    if part == "eo3":
        return sujets_2026.opinions(), ()
    if part == "ee":
        slugs = [s.slug for s in registry.ee_writing_sources_by_slug(2).values() if s.year == 2026]
        return sujets_2026.debates()[1], slugs
    raise ValueError("Unknown expression bank")


def _writing_sujets(slugs):
    return WritingSujet.objects.filter(task__part__slug="ee", task__slug="tache-2", slug__in=slugs)


def sujets_2026_summary(part):
    keys, slugs = _subject_keys(part)
    prompts = Prompt.objects.filter(content_key__in=keys, response__content_key__in=keys)
    return {
        "total": len(keys) + len(slugs),
        "available": prompts.count() == len(keys) and _writing_sujets(slugs).count() == len(slugs),
        "published": prompts.filter(is_active=True).exists(),
    }


@transaction.atomic
def publish_sujets_2026(part, enabled):
    acquire_study_data_lock()
    keys, slugs = _subject_keys(part)
    responses = Response.objects.filter(content_key__in=keys)
    prompts = Prompt.objects.filter(content_key__in=keys, response__in=responses)
    writing = _writing_sujets(slugs)
    if responses.count() != len(keys) or prompts.count() != len(keys) or writing.count() != len(slugs):
        return False
    responses.update(is_active=enabled)
    prompts.update(is_active=enabled)
    if part == "ee":
        writing.update(is_active=enabled)
    elif enabled:
        # A visibility change does not change the import fingerprint. Existing
        # learners need only the new oral cards, not a full deck rebuild.
        ids = list(responses.values_list("pk", flat=True))
        for user_id in users_with_study_state().values_list("pk", flat=True):
            Card.objects.bulk_create([
                Card(user_id=user_id, card_type=CardType.SPINE, response_id=pk) for pk in ids
            ], ignore_conflicts=True)
    return True
