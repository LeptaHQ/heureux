"""Original practice adaptations of distinct gaps in the 2026 archive comparison.

The comparison IDs, not the order of the files or a provider's publication
date, own the study identities. Each entry is a single new semantic group.
"""

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from types import MappingProxyType
from typing import Mapping

from study.catalogue import loader as content
from study.expression.eo.tache_2.dialogues import (
    QUESTION_COUNT, TacheTwoDialogue, parse_tache_two_dialogues,
)

PROMPT_PREFIXES = {"eo": "tache2:2026:", "eo3": "tache3:2026:", "ee": "ee-tache3:2026:"}


def _subjects(paths, task, count, fields, themes):
    rows = {}
    slugs = {theme.slug for theme in themes}
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=content._unique_json_fields)
        for row in data:
            if not isinstance(row, dict) or set(row) != {"id", "theme", *fields}:
                raise ValueError(f"Invalid {task} 2026 subject in {path}")
            key = row["id"]
            if key in rows or row["theme"] not in slugs:
                raise ValueError(f"Duplicate ID or unknown theme for {key}")
            for field in fields - {"dialogue", "hints"}:
                if not isinstance(row[field], str) or not row[field].strip():
                    raise ValueError(f"{key} needs {field}")
            rows[key] = row
    width = max(2, len(str(count)))
    expected = [f"{task}-M{number:0{width}d}" for number in range(1, count + 1)]
    if rows.keys() != set(expected):
        raise ValueError(f"{task} 2026 comparison IDs differ: {sorted(rows.keys() ^ set(expected))}")
    return (rows[key] for key in expected)


@dataclass(frozen=True)
class OralSubjects:
    month: content.TacheTwoSubjectMonthData
    themes: Mapping[str, str]
    groups: tuple[content.OralSemanticGroupData, ...]
    dialogues: Mapping[str, TacheTwoDialogue]
    hints: Mapping[str, tuple[content.SubjectHintData, ...]]


@lru_cache(maxsize=1)
def oral():
    directory = content.QUESTION_BANK_DIR / "2026"
    themes, _ = content.load_tache_two_subject_themes()
    rows = _subjects(
        directory.glob("*.json"), "EO2", 104, {"title", "prompt", "dialogue", "hints"}, themes,
    )
    groups, models = [], []
    batches = defaultdict(list)
    mapping, hints = {}, {}
    for index, row in enumerate(rows):
        batch, number = divmod(index, 10)
        key = content.tache_two_subject_content_key("2026", batch + 1, number + 1)
        group = "2026-" + row["id"].lower()
        groups.append(content.OralSemanticGroupData(group, key, (key,), row["title"]))
        mapping[key] = row["theme"]
        models.append({**row["dialogue"], "group": group})
        hints[key] = content._parse_subject_hint_list(
            row["hints"], label=row["id"], max_items=QUESTION_COUNT, max_length=99,
        )
        if len(hints[key]) != QUESTION_COUNT:
            raise ValueError(f"{key} needs one bilingual hint per question")
        batches[batch + 1].append((key, row))
    dialogues = parse_tache_two_dialogues(groups, [(directory, {"version": 1, "dialogues": models})])
    month = content.TacheTwoSubjectMonthData(
        number=13, slug="2026", name="Sujets 2026",
        batches=tuple(
            content.TacheTwoSubjectBatchData(batch, tuple(
                content.TacheTwoSubjectData(
                    number, row["title"], row["prompt"],
                    tuple(content.TacheTwoSubjectQuestionData(q.question) for q in dialogues[key].questions),
                )
                for number, (key, row) in enumerate(items, 1)
            ))
            for batch, items in batches.items()
        ),
    )
    return OralSubjects(
        month, MappingProxyType(mapping), tuple(groups), MappingProxyType(dialogues), MappingProxyType(hints),
    )


def oral_responses(archive):
    extra = oral()
    themes, _ = content.load_tache_two_subject_themes()
    by_slug = {theme.slug: theme for theme in themes}
    storage = content.parse_tache_two_storage_responses(
        (extra.month,), category_by_key={key: by_slug[slug] for key, slug in extra.themes.items()},
    )
    offsets = Counter(prompt.theme for response in archive for prompt in response.prompts)
    for model in storage:
        model.prompts = [
            replace(prompt, number=offsets[prompt.theme] + prompt.number) for prompt in model.prompts
        ]
    return content._assemble_oral_semantic_responses(
        storage, "eo/tache-2", extra.themes, groups=extra.groups,
    )


@dataclass(frozen=True)
class OpinionSource:
    semantic_group: str
    theme: str
    prompts: tuple[content.PromptData, ...]


@lru_cache(maxsize=1)
def opinions():
    themes = content.load_themes()
    names = {theme.slug: theme.name for theme in themes}
    families = {content.family_content_key(order): name for name, order in content.parse_families()[1]}
    rows = _subjects(
        [content.EO_TACHE_THREE_DIR / "sources/2026.json"], "EO3", 8, {"prompt", "family"}, themes,
    )
    sources = {}
    numbers = Counter()
    for row in rows:
        key = PROMPT_PREFIXES["eo3"] + "p" + row["id"].removeprefix("EO3-M")
        theme = names[row["theme"]]
        numbers[theme] += 1
        if row["family"] not in families:
            raise ValueError(f"Unknown EO3 family for {key}")
        prompt = content.PromptData(key, theme, numbers[theme], row["prompt"], families[row["family"]], True)
        sources[key] = OpinionSource(f"eo/tache-3/2026-{row['id'].lower()}", theme, (prompt,))
    return MappingProxyType(sources)


def opinion_responses(archive, models):
    """Only new publications use the reviewed model as their import source."""
    from study.expression.eo.tache_3.responses import response_text

    offsets = Counter(prompt.theme for response in archive for prompt in response.prompts)
    for key, source in opinions().items():
        prompt, = source.prompts
        model = models[source.semantic_group].response
        body = response_text(model)
        response = content.ResponseData(
            content_key=key, theme=prompt.theme, family=prompt.family, prompt=prompt.text,
            semantic_group=source.semantic_group, semantic_rationale=model.reformulation,
            reformulation=model.reformulation, position=model.position, position_claire=model.position_claire,
            nuance=model.nuance, conclusion=model.conclusion, body=body, body_html=content._body_to_html(body),
            body_hash=hashlib.sha256(body.encode("utf-8")).hexdigest(),
            arguments=[content.ArgumentData(**asdict(argument)) for argument in model.arguments],
        )
        response.prompts = [replace(
            prompt, number=offsets[prompt.theme] + prompt.number, model_content=content._oral_model_content(response),
        )]
        yield response


def writing_categories(categories):
    themes, _ = content.load_ee_subject_themes(2)
    labels = {theme.slug: theme.name for theme in themes}
    rows = _subjects([content.EE_TACHE_TWO_DIR / "2026.json"], "EE2", 15, {"prompt", "body"}, themes)
    by_theme = {category.slug: list(category.sujets) for category in categories}
    minimum, maximum = content.EE_WRITING_MODEL_WORD_LIMITS[2]
    for number, row in enumerate(rows, 1):
        if not minimum <= content._ee_word_count(row["body"]) <= maximum:
            raise ValueError(f"{row['id']} needs a {minimum}–{maximum} word model")
        label = f"Combinaison {number}"
        key = content.ee_subject_content_key(2, "2026", label)
        slug = content.ee_writing_sujet_slug(key)
        theme = row["theme"]
        by_theme[theme].append(content.WritingSujetData(
            category=theme, category_label=labels[theme], slug=slug, order=len(by_theme[theme]) + 1,
            prompt=row["prompt"], versions=(content.WritingVersionData(row["body"], "practice"),),
            source_key=key, canonical_slug=slug, month_slug="2026", month_name="Série", year=2026,
            combinaison=label, position=number,
        ))
    return tuple(replace(category, sujets=tuple(by_theme[category.slug])) for category in categories)


@lru_cache(maxsize=1)
def debates():
    themes, _ = content.load_ee_subject_themes(3)
    rows = _subjects(
        [content.EE_TACHE_THREE_DIR / "2026.json"], "EE3", 18,
        {"sujet", "document1", "document2", "heading", "synthese", "point_de_vue"}, themes,
    )
    mapping, subjects = {}, []
    for number, row in enumerate(rows, 1):
        label = f"Combinaison {number}"
        key = content.ee_subject_content_key(3, "2026", label)
        mapping[key] = row["theme"]
        subject = content.EeTacheThreeCombinaison(
            content_key=key, combinaison=label, position=number, sujet=row["sujet"],
            document1=row["document1"], document2=row["document2"], heading=row["heading"],
            synthese=row["synthese"], point_de_vue=row["point_de_vue"],
            title_missing=False, document2_missing=False, documents_identical=False, document1_invalid=False,
        )
        if not subject.has_usable_documents:
            raise ValueError(f"{key} needs two distinct documents")
        subjects.append(subject)
    return content.EeTacheThreeMonth(13, "2026", "Série", tuple(subjects), year=2026), MappingProxyType(mapping)
