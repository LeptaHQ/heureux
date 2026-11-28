"""Process-local catalogues for source-controlled bundled expression content.

Requests share frozen parser records and read-only indexes, never ORM objects
or learner state. Deploys that change bundled content must restart workers;
tests that replace loaders must clear these caches before and after patching.
Use content_loader directly for custom paths, validation and content imports.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING

from study.catalogue import loader as content
from study.expression.eo.tache_2.dialogues import TacheTwoDialogue, load_tache_two_dialogues
from study.expression.eo.tache_2.history import LocationHistory, load_location_history

if TYPE_CHECKING:
    from study.expression.eo.tache_3.taxonomy import SubjectTaxonomy
    from study.expression.eo.tache_3.responses import TacheThreeModel
    from study.expression.eo.tache_3.prompt_notes import TacheThreePromptNote


EE2_PUBLISHED_THEME_SLUGS = frozenset({"voyages", "vie-quartier", "travail"})


@dataclass(frozen=True)
class _PromptSignature:
    content_key: str
    text: str


@dataclass(frozen=True)
class _Eo3Source:
    semantic_group: str
    theme: str
    prompts: tuple[_PromptSignature, ...]


@lru_cache(maxsize=1)
def _eo3_source_catalogue():
    from study.expression.eo.tache_3.responses import load_archive_defaults

    sources = content.parse_responses()
    identities = tuple(
        _Eo3Source(
            source.semantic_group, source.theme,
            tuple(_PromptSignature(prompt.content_key, prompt.text) for prompt in source.prompts),
        )
        for source in sources
    )
    return identities, MappingProxyType(load_archive_defaults(sources))


def _eo3_sources() -> tuple[_Eo3Source, ...]:
    return _eo3_source_catalogue()[0]


@lru_cache(maxsize=1)
def tache_two_subject_months() -> tuple[content.TacheTwoSubjectMonthData, ...]:
    return content.load_tache_two_subject_months()


@lru_cache(maxsize=1)
def tache_two_subject_themes() -> tuple[
    tuple[content.TacheTwoThemeData, ...], Mapping[str, str]
]:
    themes, mapping = content.load_tache_two_subject_themes()
    return themes, MappingProxyType(mapping)


@lru_cache(maxsize=1)
def tache_two_subject_hints() -> Mapping[str, tuple[content.SubjectHintData, ...]]:
    return MappingProxyType(
        content.load_tache_two_subject_hints(months=tache_two_subject_months())
    )


@lru_cache(maxsize=1)
def tache_two_dialogues() -> Mapping[str, TacheTwoDialogue]:
    return MappingProxyType(
        load_tache_two_dialogues(months=tache_two_subject_months())
    )


@lru_cache(maxsize=1)
def tache_two_location_history() -> Mapping[str, LocationHistory]:
    history = load_location_history()
    groups = {dialogue.group for dialogue in tache_two_dialogues().values()}
    if set(history) - groups:
        raise ValueError("EO2 location history contains unknown dialogue groups")
    return MappingProxyType(history)


@lru_cache(maxsize=1)
def tache_three_subject_hints() -> Mapping[str, content.SpeakingHintsData]:
    return MappingProxyType(content.load_tache_three_subject_hints(responses=_eo3_sources()))


def tache_three_subject_plan(semantic_group: str) -> content.SpeakingHintsData | None:
    if not semantic_group.startswith("eo/tache-3/"):
        return None
    return tache_three_subject_hints().get(semantic_group)


@lru_cache(maxsize=1)
def tache_three_models() -> Mapping[str, TacheThreeModel]:
    """Preserved reviewed editions and their original argument identities."""
    from study.expression.eo.tache_3.responses import load_tache_three_models

    return MappingProxyType(load_tache_three_models(responses=_eo3_sources()))


@lru_cache(maxsize=1)
def tache_three_public_models() -> Mapping[str, TacheThreeModel]:
    from study.expression.eo.tache_3.responses import publish_archive_defaults

    return MappingProxyType(publish_archive_defaults(tache_three_models(), _eo3_source_catalogue()[1]))


@lru_cache(maxsize=1)
def tache_three_prompt_notes() -> Mapping[str, TacheThreePromptNote]:
    from study.expression.eo.tache_3.prompt_notes import load_tache_three_prompt_notes

    return MappingProxyType(load_tache_three_prompt_notes(responses=_eo3_sources()))


@lru_cache(maxsize=1)
def ee_tache_one_subject_hints() -> Mapping[str, tuple[content.SubjectHintData, ...]]:
    return MappingProxyType(
        content.load_ee_tache_one_subject_hints(categories=ee_writing_categories(1))
    )


@lru_cache(maxsize=3)
def task_memoires(
    part_slug: str, task_slug: str
) -> tuple[content.QuestionBankData, ...]:
    directory, namespace = content.MEMOIRE_TASKS[(part_slug, task_slug)]
    return content.load_question_banks(directory, key_namespace=namespace)


@lru_cache(maxsize=1)
def eo_tache_three_taxonomy() -> SubjectTaxonomy:
    from study.expression.eo.tache_3.taxonomy import load_eo_tache_three_taxonomy

    return load_eo_tache_three_taxonomy(responses=_eo3_sources())


@lru_cache(maxsize=1)
def eo_tache_three_family_labels() -> Mapping[tuple[str, str], str]:
    return MappingProxyType(content.load_eo_tache_three_family_labels())


@lru_cache(maxsize=1)
def ee_tache_three_months() -> tuple[content.EeTacheThreeMonth, ...]:
    return content.load_ee_tache_three_months()


@lru_cache(maxsize=3)
def ee_subject_keys(tache: int) -> tuple[str, ...]:
    return content.load_ee_subject_keys(tache)


@lru_cache(maxsize=3)
def ee_subject_themes(tache: int) -> tuple[
    tuple[content.EeSubjectThemeData, ...], Mapping[str, str]
]:
    themes, mapping = content.load_ee_subject_themes(tache)
    return themes, MappingProxyType(mapping)


@lru_cache(maxsize=2)
def ee_writing_categories(tache: int) -> tuple[content.WritingCategoryData, ...]:
    categories = content.load_ee_writing_categories(tache)
    if tache == 2:
        return tuple(category for category in categories if category.slug in EE2_PUBLISHED_THEME_SLUGS)
    return categories


@lru_cache(maxsize=1)
def ee_tache_three_sources_by_key() -> Mapping[
    str, tuple[content.EeTacheThreeMonth, content.EeTacheThreeCombinaison]
]:
    return MappingProxyType(
        {
            combinaison.content_key: (month, combinaison)
            for month in ee_tache_three_months()
            for combinaison in month.combinaisons
        }
    )


@lru_cache(maxsize=2)
def ee_writing_sources_by_slug(
    tache: int,
) -> Mapping[str, content.WritingSujetData]:
    return MappingProxyType(
        {
            source.slug: source
            for category in ee_writing_categories(tache)
            for source in category.sujets
        }
    )


def clear_catalogue_cache() -> None:
    """Discard all shared catalogue entries, including their derived indexes."""
    _eo3_source_catalogue.cache_clear()
    tache_two_subject_months.cache_clear()
    tache_two_subject_themes.cache_clear()
    tache_two_subject_hints.cache_clear()
    tache_two_dialogues.cache_clear()
    tache_two_location_history.cache_clear()
    tache_three_subject_hints.cache_clear()
    tache_three_models.cache_clear()
    tache_three_public_models.cache_clear()
    tache_three_prompt_notes.cache_clear()
    ee_tache_one_subject_hints.cache_clear()
    task_memoires.cache_clear()
    eo_tache_three_family_labels.cache_clear()
    eo_tache_three_taxonomy.cache_clear()
    ee_tache_three_months.cache_clear()
    ee_subject_keys.cache_clear()
    ee_subject_themes.cache_clear()
    ee_writing_categories.cache_clear()
    ee_tache_three_sources_by_key.cache_clear()
    ee_writing_sources_by_slug.cache_clear()
    content.ee_writing_canonical_slug_by_slug.cache_clear()
    content._load_default_ee_tache_three_author_responses.cache_clear()
