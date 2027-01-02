"""Publish the 2026 supplement as a unit, without changing private study state."""

from django.db import transaction

from study.accounts.services import acquire_study_data_lock, users_with_study_state
from study.catalogue import registry, sujets_2026
from study.models import Card, CardType, Prompt, Response, WritingSujet


def sujets_2026_published():
    return Prompt.objects.filter(content_key__startswith=sujets_2026.PROMPT_PREFIXES[0], is_active=True).exists()


@transaction.atomic
def publish_sujets_2026(enabled):
    acquire_study_data_lock()
    oral_keys = sujets_2026.oral().themes
    keys = [*oral_keys, *sujets_2026.debates()[1]]
    slugs = [
        source.slug for source in registry.ee_writing_sources_by_slug(2).values() if source.year == 2026
    ]
    responses = Response.objects.filter(content_key__in=keys)
    prompts = Prompt.objects.filter(content_key__in=keys, response__in=responses)
    writing = WritingSujet.objects.filter(task__part__slug="ee", task__slug="tache-2", slug__in=slugs)
    if responses.count() != len(keys) or prompts.count() != len(keys) or writing.count() != len(slugs):
        return False
    responses.update(is_active=enabled)
    prompts.update(is_active=enabled)
    writing.update(is_active=enabled)
    if enabled:
        # A visibility change does not change the import fingerprint. Existing
        # learners need only the new oral cards, not a full deck rebuild.
        ids = list(responses.filter(content_key__in=oral_keys).values_list("pk", flat=True))
        for user_id in users_with_study_state().values_list("pk", flat=True):
            Card.objects.bulk_create([
                Card(user_id=user_id, card_type=CardType.SPINE, response_id=pk) for pk in ids
            ], ignore_conflicts=True)
    return True
