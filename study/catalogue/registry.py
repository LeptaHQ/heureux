"""Process-local catalogues for source-controlled bundled study content.

Requests share frozen parser records and read-only indexes, never ORM objects
or learner state. Deploys that change bundled content must restart workers;
tests that replace loaders must clear these caches before and after patching.
Use content_loader directly for custom paths, validation and content imports.
"""

from __future__ import annotations

import csv
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING

from study.catalogue import loader as content
from study.catalogue import sujets_2026
from study.expression.eo.tache_2.dialogues import TacheTwoDialogue, load_tache_two_dialogues
from study.expression.eo.tache_2.history import LocationHistory, load_location_history

if TYPE_CHECKING:
    from study.expression.eo.tache_3.taxonomy import SubjectTaxonomy
    from study.expression.eo.tache_3.responses import TacheThreeModel
    from study.expression.eo.tache_3.prompt_notes import TacheThreePromptNote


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
        for source in content.eo3_sources(sources)
    )
    return identities, MappingProxyType(load_archive_defaults(sources))


def _eo3_sources() -> tuple[_Eo3Source, ...]:
    return _eo3_source_catalogue()[0]


@lru_cache(maxsize=2)
def tache_two_subject_months(*, include_2026=False) -> tuple[content.TacheTwoSubjectMonthData, ...]:
    if include_2026:
        return (*tache_two_subject_months(), sujets_2026.oral().month)
    return content.load_tache_two_subject_months()


@lru_cache(maxsize=2)
def tache_two_subject_themes(*, include_2026=False) -> tuple[
    tuple[content.TacheTwoThemeData, ...], Mapping[str, str]
]:
    if include_2026:
        themes, mapping = tache_two_subject_themes()
        return themes, MappingProxyType({**mapping, **sujets_2026.oral().themes})
    themes, mapping = content.load_tache_two_subject_themes()
    return themes, MappingProxyType(mapping)


@lru_cache(maxsize=2)
def tache_two_subject_hints(*, include_2026=False) -> Mapping[str, tuple[content.SubjectHintData, ...]]:
    if include_2026:
        return MappingProxyType({**tache_two_subject_hints(), **sujets_2026.oral().hints})
    return MappingProxyType(
        content.load_tache_two_subject_hints(months=tache_two_subject_months())
    )


@lru_cache(maxsize=2)
def tache_two_dialogues(*, include_2026=False) -> Mapping[str, TacheTwoDialogue]:
    if include_2026:
        return MappingProxyType({**tache_two_dialogues(), **sujets_2026.oral().dialogues})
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
def eo_tache_one_model() -> str:
    path = content.EO_TACHE_ONE_QUESTION_BANK_DIR / "presentation.md"
    return path.read_text(encoding="utf-8").strip()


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


@lru_cache(maxsize=2)
def ee_tache_three_months(*, include_2026=False) -> tuple[content.EeTacheThreeMonth, ...]:
    if include_2026:
        return (*ee_tache_three_months(), sujets_2026.debates()[0])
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


@lru_cache(maxsize=4)
def ee_writing_categories(tache: int, *, include_2026=False) -> tuple[content.WritingCategoryData, ...]:
    if include_2026:
        archive = ee_writing_categories(tache)
        return sujets_2026.writing_categories(archive) if tache == 2 else archive
    return content.load_ee_writing_categories(tache)


@lru_cache(maxsize=1)
def ee_tache_three_sources_by_key() -> Mapping[
    str, tuple[content.EeTacheThreeMonth, content.EeTacheThreeCombinaison]
]:
    return MappingProxyType(
        {
            combinaison.content_key: (month, combinaison)
            for month in ee_tache_three_months(include_2026=True)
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
            for category in ee_writing_categories(tache, include_2026=True)
            for source in category.sujets
        }
    )


def reading_card_digest(passage: str, prompt: str, correct_answer: str) -> str:
    return hashlib.sha256("\n".join((passage, prompt, correct_answer)).encode()).hexdigest()


@lru_cache(maxsize=1)
def legacy_reading_cards() -> Mapping[tuple[str, str, str, str], tuple[str, str]]:
    """Index both editions: renumbering moved some passages and reused their old keys."""
    path = content.COMPREHENSION_DIR / "ce" / "legacy_cards.tsv"
    cards = {}
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            for key in (row["content_key"], row["previous_key"]):
                if not key:
                    continue
                source = (key, row["image"], row["prompt_fr"], row["answer"])
                if source in cards:
                    raise ValueError(f"Duplicate legacy reading card: {key}")
                cards[source] = (row["content_key"], row["transcription_sha256"])
    return MappingProxyType(cards)


def clear_catalogue_cache() -> None:
    """Discard all shared catalogue entries, including their derived indexes."""
    sujets_2026.oral.cache_clear()
    sujets_2026.opinions.cache_clear()
    sujets_2026.debates.cache_clear()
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
    eo_tache_one_model.cache_clear()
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
    legacy_reading_cards.cache_clear()
    content.ee_writing_canonical_slug_by_slug.cache_clear()
