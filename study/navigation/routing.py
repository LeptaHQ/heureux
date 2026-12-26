"""Canonical public URL builders for scoped study content."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.urls import reverse

from study.models import ComprehensionMode, ComprehensionTest, Prompt, Response, Theme

TACHE_TWO_PROMPT_KEY = re.compile(
    r"^tache2:(?P<month>[a-z0-9-]+):batch-(?P<batch>\d+):"
    r"subject-(?P<subject>\d+)$"
)
FORMULATION_ROUTE_NAMES = {
    tache: {
        "directory": f"study:{prefix}_formulations",
        **{
            kind: f"study:{prefix}_formulation_{kind}"
            for kind in (
                "essentials", "function", "theme", "search", "language",
                "language_progress", "entry", "progress",
            )
        },
    }
    for tache, prefix in (
        (1, "ee_tache_one"), (2, "ee_tache_two"), (3, "ee"),
    )
}

# Slug -> mode is static reference data, but review_url is called once per
# rendered deck link, which turned a single page into dozens of identical
# lookups. Cache it and drop the cache whenever a test changes.
_TEST_MODE_CACHE: dict[str, str] = {}


@receiver(post_save, sender=ComprehensionTest)
@receiver(post_delete, sender=ComprehensionTest)
def _clear_test_mode_cache(**_kwargs) -> None:
    _TEST_MODE_CACHE.clear()


def _test_mode(slug: str) -> str:
    mode = _TEST_MODE_CACHE.get(slug)
    if mode is None:
        mode = ComprehensionTest.objects.values_list("mode", flat=True).get(
            slug=slug
        )
        _TEST_MODE_CACHE[slug] = mode
    return mode


def _expression_task_args(task) -> list[str]:
    return [task.part.slug, task.slug]


def formulation_directory_url(part_slug, task_slug):
    if part_slug == "ee" and task_slug in ("tache-1", "tache-2", "tache-3"):
        return reverse(FORMULATION_ROUTE_NAMES[int(task_slug[-1])]["directory"])
    return ""


def subject_selection_url(url: str, request) -> str:
    """Carry the publication opt-out without losing queries or deep links."""
    if request is None:
        return url
    parts = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "deduplicate"
    ]
    if request.GET.get("deduplicate", "1") != "1":
        query.append(("deduplicate", "0"))
    return urlunsplit(parts._replace(query=urlencode(query)))


def subject_directory_filters(params):
    filters = {}
    theme = params.get("theme", "")
    if re.fullmatch(r"[-a-z0-9_]{1,120}", theme):
        filters["theme"] = theme
    status = params.get("etat")
    if status == "bookmarked":
        status = "retry"
    if status in {"new", "active", "done", "retry"}:
        filters["etat"] = status
    if params.get("tri") in {"az", "za", "reprendre"}:
        filters["tri"] = params["tri"]
    if params.get("deduplicate") == "0":
        filters["deduplicate"] = "0"
    return filters


def subject_representatives(items, *, key):
    """Keep the first eligible publication for each equivalent subject."""
    representatives = {}
    for item in items:
        representatives.setdefault(key(item), item)
    return representatives


def theme_boundary_navigation(
    request, themes, current_slug, *, position, total, subjects, subject_url,
):
    """Link a boundary subject to the first available subject in the adjacent theme."""
    if position not in (1, total):
        return {}
    themes = list(themes)
    index = next((i for i, (slug, _) in enumerate(themes) if slug == current_slug), None)
    if index is None:
        return {}
    links = {}
    for direction, at_boundary, candidates, action in (
        ("previous", position == 1, reversed(themes[:index]), "Thème précédent"),
        ("next", position == total, themes[index + 1:], "Thème suivant"),
    ):
        if not at_boundary:
            continue
        for slug, name in candidates:
            first = next(iter(subjects(slug)), None)
            if first is None:
                continue
            links[direction] = {
                "url": subject_selection_url(subject_url(first), request),
                "title": f"{action} : {name} · premier sujet",
            }
            break
    return links


def prompt_detail_url(prompt: Prompt) -> str:
    task = prompt.theme.task
    if task is None:
        raise ValueError("A public prompt must belong to an expression task.")
    if task.part.slug == "eo" and task.slug == "tache-2":
        match = TACHE_TWO_PROMPT_KEY.fullmatch(prompt.content_key)
        if match is None:
            raise ValueError(
                "A Tâche 2 subject prompt must use its canonical content key."
            )
        return reverse(
            "study:task_subject_detail",
            args=[
                task.part.slug,
                task.slug,
                match["month"],
                int(match["batch"]),
                int(match["subject"]),
            ],
        )
    return reverse(
        "study:response_detail",
        args=[task.part.slug, task.slug, prompt.pk],
    )


def response_detail_url(response: Response) -> str:
    if response.semantic_owner_id:
        source = Prompt.objects.select_related("theme__task__part").filter(
            content_key=response.content_key, is_active=True,
        ).first()
        if source is not None:
            return prompt_detail_url(source)
        response = response.semantic_owner
    prompt = response.canonical_prompt
    if prompt is None:
        raise ValueError("A public response must have an active canonical prompt.")
    return prompt_detail_url(prompt)


def subject_group_url(
    part_slug: str, task_slug: str, theme_slug: str, family_slug: str | None = None,
) -> str:
    if (part_slug, task_slug) == ("eo", "tache-3"):
        directory = reverse("study:task_browse", args=[part_slug, task_slug])
        anchor = f"theme-{theme_slug}"
        if family_slug:
            anchor += f"-family-{family_slug}"
        return f"{directory}#{anchor}"
    if (part_slug, task_slug) == ("ee", "tache-3") and not family_slug:
        return reverse(
            "study:task_browse", args=[part_slug, task_slug],
            query={"theme": theme_slug.removeprefix("ee-tache-3-")},
        )
    return reverse(
        "study:task_family_detail" if family_slug else "study:theme_detail",
        args=[part_slug, task_slug, family_slug or theme_slug],
    )


def theme_detail_url(theme: Theme) -> str:
    if theme.task is None:
        raise ValueError("A public theme must belong to an expression task.")
    return subject_group_url(
        theme.task.part.slug, theme.task.slug, theme.slug,
    )


def comprehension_skill(mode: str) -> str:
    if mode == ComprehensionMode.ECRITE:
        return "ce"
    if mode == ComprehensionMode.ORALE:
        return "co"
    raise ValueError(f"Unsupported comprehension mode: {mode}")


def comprehension_vocabulary_url(
    *,
    test: ComprehensionTest | None = None,
    mode: str | None = None,
) -> str:
    mode = test.mode if test is not None else mode
    if mode == ComprehensionMode.ECRITE:
        route = (
            "study:comprehension_test_vocabulary"
            if test is not None
            else "study:comprehension_vocabulary"
        )
    elif mode == ComprehensionMode.ORALE:
        route = (
            "study:comprehension_oral_test_vocabulary"
            if test is not None
            else "study:comprehension_oral_vocabulary"
        )
    else:
        raise ValueError(f"Unsupported comprehension mode: {mode}")
    return reverse(route, args=[test.slug] if test is not None else None)


def vocabulary_url(*, task=None, category=None) -> str:
    if task is not None and category is not None:
        return reverse(
            "study:task_vocabulary_category",
            args=[*_expression_task_args(task), category.slug],
        )
    if task is not None:
        return reverse("study:task_phrases", args=_expression_task_args(task))
    if category is not None:
        return reverse("study:vocabulary_category", args=[category.slug])
    return reverse("study:dashboard")


def review_url(scope: dict) -> str:
    query = {key: value for key, value in scope.items() if value not in (None, "")}
    part_slug = query.pop("part", None)
    task_slug = query.pop("task", None)
    test_slug = query.pop("test", None)

    if task_slug:
        if not part_slug:
            raise ValueError("A task review URL requires its expression part.")
        base = reverse("study:task_review", args=[part_slug, task_slug])
        if test_slug:
            query["test"] = test_slug
    elif part_slug:
        base = reverse("study:part_review", args=[part_slug])
        if test_slug:
            query["test"] = test_slug
    elif test_slug:
        route = (
            "study:comprehension_vocabulary_review"
            if _test_mode(test_slug) == ComprehensionMode.ECRITE
            else "study:comprehension_oral_vocabulary_review"
        )
        base = reverse(route, args=[test_slug])
    else:
        base = reverse("study:review")

    return f"{base}?{urlencode(query)}" if query else base
