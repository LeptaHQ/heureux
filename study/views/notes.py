"""Annotations, notes, and highlight views."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
from datetime import datetime, time, timedelta
from http.client import HTTPException
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.utils import IntegrityError
from django.db.models import Case, Count, F, Q, Value, When
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from study.accounts.access import accessible_annotations, accessible_tasks, is_simulation_route, route_allowed
from study.catalogue import registry as catalogue
from study.catalogue import loader as content_module
from study.translations.service import DeepLResponseError, deepl_translate, post_json as _post_json
from ..forms import (
    NewNoteForm,
    NoteForm,
)
from study.expression.ee.annotations import WritingSourceChanged, lock_ee2_personal_annotation_source
from study.expression.ee.formulations.progress import formulation_annotation_progress_payload
from ..models import (
    Annotation,
    AnnotationKind,
    ComprehensionAttempt,
    Prompt,
    Task,
    WritingSujet,
)
from study.review.progress import (
    subject_progress_by_response,
    writing_sujet_id_from_source_key,
    writing_sujet_progress_by_id,
)
from study.db.querysets import lean_prompt_rows
from study.navigation.routing import prompt_detail_url
from ..templatetags.study_markdown import render_markdown

from .helpers import _route_task

MAX_ANNOTATION_QUOTE_LENGTH = 5000


MAX_ANNOTATION_BODY_LENGTH = 20000
NOTES_PAGE_SIZE = 50


ANNOTATION_SOURCE_KEY_RE = re.compile(r"^[A-Za-z0-9:._-]{0,200}$")
LEARNING_LESSON_PATH_RE = re.compile(
    r"^/apprendre/(?:cours/)?[a-z0-9]+(?:-[a-z0-9]+)*/$"
)
SUBJECT_SOURCE_PATH_RE = re.compile(
    r"^/expression/(?P<part>orale|ecrite)/"
    r"(?P<task>[-a-zA-Z0-9_]+)/"
    r"sujets/(?P<prompt_id>\d+)/$"
)
TACHE_TWO_SUBJECT_PATH_RE = re.compile(
    r"^/expression/(?P<part>orale|ecrite)/"
    r"(?P<task>[-a-zA-Z0-9_]+)/"
    r"sujets/(?P<month>[a-z0-9-]+)/batch-(?P<batch>\d+)/"
    r"(?P<subject>\d+)/$"
)
WRITING_SUJET_PATH_RE = re.compile(
    r"^/expression/(?P<part>orale|ecrite)/"
    r"(?P<task>[-a-zA-Z0-9_]+)/"
    r"sujets/messages/(?P<sujet_id>\d+)/"
    r"(?P<edit>personnaliser/)?$"
)
EXPRESSION_PART_BY_PATH = {
    "orale": "eo",
    "ecrite": "ee",
}
COMPREHENSION_PATH_PREFIX = "/comprehension/"
COMPREHENSION_NOTE_MODES = ("ecrite", "orale")
COMPREHENSION_NOTE_LABELS = {
    "ecrite": "Compréhension écrite",
    "orale": "Compréhension orale",
}
CUSTOM_NOTE_FILTER = Q(
    kind=AnnotationKind.NOTE,
    task__isnull=True,
    quote="",
    source_path="",
)


def _comprehension_scope_prefix(mode):
    return f"{COMPREHENSION_PATH_PREFIX}{mode}/"


def _check_source_access(request, source_path, task=None):
    path = urlsplit(source_path).path
    try:
        match = resolve(path)
    except Resolver404:
        match = None
    access = request.access
    simulation = match and match.namespace == "study" and is_simulation_route(match, path)
    if task and (simulation or access.restricted_practice) and task.slug not in access.task_slugs(
        task.part.slug, simulation=simulation,
    ):
        raise PermissionDenied
    if not match or match.namespace != "study":
        return
    if not route_allowed(match, path, access):
        raise PermissionDenied
    if path.startswith(COMPREHENSION_PATH_PREFIX) and "attempt_id" in match.kwargs:
        mode = path.split("/")[2]
        if (mode in access.modes) != (mode in access.simulation_modes):
            if not ComprehensionAttempt.objects.filter(
                user=request.user, test__mode=mode, test__slug=match.kwargs["test_slug"],
                pk=match.kwargs["attempt_id"], is_simulation=mode in access.simulation_modes,
            ).exists():
                raise PermissionDenied


def _scope_annotations(
    annotations,
    *,
    task,
    aggregate,
    comprehension,
    custom=False,
):
    """Restrict a base annotation queryset to a single notes scope.

    ``custom`` keeps standalone notes created from the notes screen.
    ``comprehension`` ("ecrite"/"orale") keeps task-less notes captured on the
    matching compréhension pages. Générales excludes both groups so these
    folders never overlap. ``aggregate`` (Toutes) keeps everything.
    """
    if custom:
        return annotations.filter(CUSTOM_NOTE_FILTER)
    if comprehension:
        return annotations.filter(
            task__isnull=True,
            source_path__startswith=_comprehension_scope_prefix(comprehension),
        )
    if aggregate:
        return annotations
    annotations = annotations.filter(task=task)
    if task is None:
        annotations = annotations.exclude(
            source_path__startswith=COMPREHENSION_PATH_PREFIX
        ).exclude(CUSTOM_NOTE_FILTER)
    return annotations


def _annotation_counts(user):
    """Every notes-nav count for one learner, from a single grouped scan.

    Returns ``(task_totals, folder_counts)``: ``{task_id: total}`` for the
    tasks that own annotations, and the task-less split the folder nav shows.
    Grouping by task resolves both in one pass — the task list and the folder
    counts used to scan the same rows twice. The conditional columns only
    describe the task-less bucket, which is the only row that reads them.
    """
    task_totals = {}
    folders = {"custom": 0, "ecrite": 0, "orale": 0, "general": 0}
    rows = (
        accessible_annotations(user)
        .order_by()
        .values("task_id")
        .annotate(
            total=Count("id"),
            custom=Count("id", filter=CUSTOM_NOTE_FILTER),
            ecrite=Count(
                "id",
                filter=Q(
                    source_path__startswith=_comprehension_scope_prefix(
                        "ecrite"
                    )
                ),
            ),
            orale=Count(
                "id",
                filter=Q(
                    source_path__startswith=_comprehension_scope_prefix(
                        "orale"
                    )
                ),
            ),
        )
    )
    for row in rows:
        total = row["total"] or 0
        if row["task_id"] is not None:
            task_totals[row["task_id"]] = total
            continue
        custom = row["custom"] or 0
        ecrite = row["ecrite"] or 0
        orale = row["orale"] or 0
        folders = {
            "custom": custom,
            "ecrite": ecrite,
            "orale": orale,
            "general": total - custom - ecrite - orale,
        }
    return task_totals, folders


def _annotation_scope_key(annotation):
    """Return the scope-nav bucket key for an annotation.

    Mirrors :func:`_scope_annotations`: task notes map to ``task:<pk>``,
    standalone notes to ``custom``, compréhension notes to
    ``ecrite``/``orale``, and everything else to ``general``. Used to keep the
    scope-nav counts in sync when an item is deleted in place.
    """
    if annotation.task_id is not None:
        return f"task:{annotation.task_id}"
    if (
        annotation.kind == AnnotationKind.NOTE
        and not annotation.quote
        and not annotation.source_path
    ):
        return "custom"
    source_path = annotation.source_path or ""
    for mode in COMPREHENSION_NOTE_MODES:
        if source_path.startswith(_comprehension_scope_prefix(mode)):
            return mode
    return "general"


_TASK_LESS_SCOPE_LABELS = {
    "custom": "Notes personnelles",
    "ecrite": COMPREHENSION_NOTE_LABELS["ecrite"],
    "orale": COMPREHENSION_NOTE_LABELS["orale"],
    "general": "Notes générales",
}


def _annotation_scope_label(annotation):
    if annotation.task_id is not None:
        return f"{annotation.task.part.short_name} · {annotation.task.name}"
    return _TASK_LESS_SCOPE_LABELS[_annotation_scope_key(annotation)]


def _fixed_scope_label(task, *, comprehension=None, custom=False):
    """The one label every row of a single-folder scope carries.

    Outside « Toutes », :func:`_scope_annotations` has already narrowed the
    rows to one bucket, so the label is a property of the folder rather than of
    each row: no ``task``/``part`` join, and no per-row classification.
    """
    if task is not None:
        return f"{task.part.short_name} · {task.name}"
    if custom:
        return _TASK_LESS_SCOPE_LABELS["custom"]
    if comprehension:
        return _TASK_LESS_SCOPE_LABELS[comprehension]
    return _TASK_LESS_SCOPE_LABELS["general"]


def _apply_scope_labels(
    annotations,
    *,
    task,
    aggregate,
    comprehension,
    custom,
):
    if aggregate:
        for annotation in annotations:
            annotation.scope_label = _annotation_scope_label(annotation)
        return
    label = _fixed_scope_label(task, comprehension=comprehension, custom=custom)
    for annotation in annotations:
        annotation.scope_label = label


@require_http_methods(["GET", "POST"])
def notes_overview(request):
    if {"part", "task", "scope"}.intersection(request.GET):
        raise Http404
    return _notes_scope(request, aggregate=True)


def _annotation_scope_url(task=None, *, custom=False, comprehension=None):
    if task:
        return reverse(
            "study:task_notes",
            args=[task.part.slug, task.slug],
        )
    if comprehension:
        return reverse("study:comprehension_notes", args=[comprehension])
    if custom:
        return reverse("study:custom_notes")
    return reverse("study:general_notes")


def _annotation_tab_url(task, kind, *, custom=False, comprehension=None):
    tab = (
        "highlights"
        if kind == AnnotationKind.HIGHLIGHT
        else "notes"
    )
    url = _annotation_scope_url(
        task, custom=custom, comprehension=comprehension
    )
    return f"{url}?tab={tab}"


def _annotation_folder_url(annotation):
    scope = _annotation_scope_key(annotation)
    return _annotation_tab_url(
        annotation.task,
        annotation.kind,
        custom=scope == "custom",
        comprehension=scope if scope in COMPREHENSION_NOTE_MODES else None,
    )


def _annotation_study_url(
    task=None,
    *,
    aggregate=False,
    comprehension=None,
    custom=False,
):
    if task:
        return reverse(
            "study:task_annotation_study",
            args=[task.part.slug, task.slug],
        )
    if comprehension:
        return reverse(
            "study:comprehension_annotation_study",
            args=[comprehension],
        )
    if custom:
        return reverse("study:custom_annotation_study")
    if aggregate:
        return reverse("study:annotation_study")
    return reverse("study:general_annotation_study")


_HIGHLIGHT_ORIGIN_LABELS = {
    "responses": "Réponse",
    "expressions": "Expression",
}


def _highlight_origin(highlight):
    """Classify a highlight by the kind of source it was captured from."""
    source_key = highlight.source_key or ""
    if source_key.startswith("phrase:"):
        return "expressions"
    if source_key.startswith("response:"):
        return "responses"
    source = urlsplit(highlight.source_path or "")
    source_query = parse_qs(source.query)
    is_expression = (
        "/vocabulaire/" in source.path
        or source.path == reverse("study:vocabulary")
        or source_query.get("kind") == ["phrase"]
    )
    return "expressions" if is_expression else "responses"


_ANNOTATION_DATE_BUCKETS = (
    ("today", "Aujourd’hui"),
    ("yesterday", "Hier"),
    ("week", "Cette semaine"),
    ("month", "Ce mois-ci"),
    ("earlier", "Plus tôt"),
)


def _annotation_date_bucket(local_date, today, yesterday, week_start):
    if local_date >= today:
        return "today"
    if local_date == yesterday:
        return "yesterday"
    if local_date >= week_start:
        return "week"
    if local_date.year == today.year and local_date.month == today.month:
        return "month"
    return "earlier"


def _annotation_period_filters(today):
    starts = (
        ("today", today),
        ("yesterday", today - timedelta(days=1)),
        ("week", today - timedelta(days=6)),
        ("month", today.replace(day=1)),
    )
    remaining = Q()
    filters = {}
    for key, date in starts:
        start = timezone.make_aware(datetime.combine(date, time.min))
        filters[key] = remaining & Q(created_at__gte=start)
        remaining &= Q(created_at__lt=start)
    filters["earlier"] = remaining
    return filters


_CUSTOM_NOTE = Q(
    task__isnull=True, kind=AnnotationKind.NOTE, quote="", source_path="",
)
_TASK_LESS_CONTEXT_ORDER = (*COMPREHENSION_NOTE_MODES, "general", "custom")
_NATURAL_PARTS = re.compile(r"(\d+)")


def _natural_key(text):
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part.casefold())
        for part in _NATURAL_PARTS.split(text or "")
        if part
    )


def _source_order_keys(paths):
    """Catalogue position of each source page, so sujets follow the browse order."""
    resolved = {}
    for path in paths:
        try:
            match = resolve(urlsplit(path).path)
        except Resolver404:
            match = None
        resolved[path] = match
    prompt_ids = {
        match.kwargs["prompt_id"] for match in resolved.values()
        if match and match.url_name == "response_detail"
    }
    sujet_ids = {
        match.kwargs["sujet_id"] for match in resolved.values()
        if match and match.url_name == "writing_sujet_detail"
    }
    prompt_order = {
        pk: (theme_order, number)
        for pk, theme_order, number in Prompt.objects.filter(pk__in=prompt_ids)
        .values_list("pk", "theme__order", "number")
    } if prompt_ids else {}
    sujet_order = dict(
        WritingSujet.objects.filter(pk__in=sujet_ids).values_list("pk", "order")
    ) if sujet_ids else {}
    month_order = {}
    if any(match and match.url_name == "task_subject_detail" for match in resolved.values()):
        month_order = {
            month.slug: index
            for index, month in enumerate(catalogue.tache_two_subject_months(include_2026=True))
        }
    keys = {}
    for path, match in resolved.items():
        position = None
        if match and match.url_name == "response_detail":
            position = prompt_order.get(match.kwargs["prompt_id"])
        elif match and match.url_name == "writing_sujet_detail":
            sujet_id = match.kwargs["sujet_id"]
            if sujet_id in sujet_order:
                position = (sujet_order[sujet_id], sujet_id)
        elif match and match.url_name == "task_subject_detail":
            month = month_order.get(match.kwargs["month_slug"])
            if month is not None:
                position = (
                    month,
                    match.kwargs["batch_number"],
                    match.kwargs["subject_number"],
                )
        keys[path] = (
            (0, position, ()) if position is not None
            else (1, (), _natural_key(path)) if path
            else (2, (), ())
        )
    return keys


def _annotation_context_rank(annotations):
    """One integer per row: scope in catalogue order, then source in sujet order.

    Mirrors the « Contexte » column (scope label and source link), so ordering
    by it keeps rows that share a context together.
    """
    contexts = list(
        annotations.order_by()
        .annotate(_custom=Case(When(_CUSTOM_NOTE, then=Value(True)), default=Value(False)))
        .values_list("task_id", "source_path", "_custom")
        .distinct()
    )
    if not contexts:
        return Value(0)
    task_order = {
        pk: (part_order, order)
        for pk, part_order, order in Task.objects.filter(
            pk__in={task_id for task_id, _path, _custom in contexts if task_id}
        ).values_list("pk", "part__order", "order")
    }
    source_keys = _source_order_keys({path for _task, path, _custom in contexts})

    def scope_key(task_id, path, custom):
        if task_id is not None:
            return (0, task_order.get(task_id, (0, 0)), task_id)
        if custom:
            scope = "custom"
        else:
            scope = next(
                (
                    mode for mode in COMPREHENSION_NOTE_MODES
                    if path.startswith(_comprehension_scope_prefix(mode))
                ),
                "general",
            )
        return (1, (_TASK_LESS_CONTEXT_ORDER.index(scope), 0), 0)

    keyed = sorted(
        ((scope_key(*item), source_keys[item[1]]), item) for item in contexts
    )
    # Variants of one page (e.g. ``?from=review``) share a rank, so their rows
    # interleave by date instead of forming separate groups.
    ranks = {key: rank for rank, key in enumerate(dict.fromkeys(key for key, _item in keyed))}
    return Case(
        *(
            When(
                (Q(task__isnull=True) if task_id is None else Q(task_id=task_id))
                & (_CUSTOM_NOTE if custom else ~_CUSTOM_NOTE)
                & Q(source_path=path),
                then=Value(ranks[key]),
            )
            for key, (task_id, path, custom) in keyed
        ),
        default=Value(len(ranks)),
    )


def _order_annotation_periods(annotations, ascending, period_filters, context_rank=None):
    if not ascending and context_rank is None:
        return annotations.order_by("-is_pinned", "-created_at", "-id")
    ranks = {key: rank for rank, (key, _title) in enumerate(_ANNOTATION_DATE_BUCKETS)}
    annotations = annotations.alias(
        _period_rank=Case(
            *(When(period_filters[key], then=Value(rank)) for key, rank in ranks.items()),
        ),
    )
    ordering = ["-is_pinned", "_period_rank"]
    if context_rank is not None:
        # Context groups sit inside each date section; each group keeps the
        # section's own date direction.
        annotations = annotations.alias(_context_rank=context_rank)
        ordering.append("_context_rank")
    if ascending:
        ascending_ranks = [ranks[key] for key in ascending]
        ordering += [
            Case(When(_period_rank__in=ascending_ranks, then=F("created_at"))).asc(),
            Case(When(_period_rank__in=ascending_ranks, then=F("pk"))).asc(),
        ]
    return annotations.order_by(*ordering, "-created_at", "-pk")


def _annotation_date_sections(annotations, *, today=None):
    """Group annotations into ordered, non-empty relative-date sections.

    Sections are keyed on ``created_at`` (the stable capture date) so the
    learning timeline never reshuffles when a card's ``updated_at`` changes,
    e.g. when toggling "à étudier".
    """
    today = today or timezone.localdate()
    yesterday = today - timedelta(days=1)
    week_start = today - timedelta(days=6)
    buckets = (("pinned", "Épinglées"), *_ANNOTATION_DATE_BUCKETS)
    items = {key: [] for key, _title in buckets}
    for annotation in annotations:
        if annotation.is_pinned:
            items["pinned"].append(annotation)
            continue
        local_date = timezone.localtime(annotation.created_at).date()
        bucket = _annotation_date_bucket(
            local_date, today, yesterday, week_start
        )
        items[bucket].append(annotation)
    return [
        {"key": key, "title": title, "items": items[key]}
        for key, title in buckets
        if items[key]
    ]


def _filter_annotation_query(annotations, query):
    if not query:
        return annotations
    return annotations.filter(
        Q(title__icontains=query)
        | Q(body__icontains=query)
        | Q(quote__icontains=query)
        | Q(source_title__icontains=query)
    )


def _annotation_status_filter(status):
    if status == "todo":
        return Q(
            completed_at__isnull=True,
            study_later=False,
        )
    if status == "done":
        return Q(completed_at__isnull=False)
    if status == "study":
        return Q(study_later=True)
    return Q()


def _filter_annotation_status(annotations, status):
    return annotations.filter(_annotation_status_filter(status))


def _new_note_redirect(request, note):
    target = urlsplit(_annotation_redirect(request, note))
    folder = urlsplit(_annotation_folder_url(note))
    if target.path != folder.path:
        target = folder
    params = parse_qs(target.query)
    params.pop("page", None)
    params.pop("locate", None)
    query = params.get("q", [""])[0].strip()
    status = params.get("status", [""])[0]
    if query or status:
        matching = _filter_annotation_query(
            Annotation.objects.filter(pk=note.pk), query
        )
        if not _filter_annotation_status(matching, status).exists():
            params.pop("q", None)
            params.pop("status", None)
    if "tab" in params:
        params["tab"] = ["notes"]
    params["locate"] = [str(note.pk)]
    return target._replace(
        query=urlencode(params, doseq=True), fragment=f"note-{note.pk}"
    ).geturl()


def _notes_scope(
    request,
    task=None,
    *,
    aggregate=False,
    comprehension=None,
    custom=False,
):
    annotations = accessible_annotations(request.user)
    if aggregate:
        # « Toutes » is the only folder that mixes scopes, so it is the only
        # one that has to reach a task and a part to label each row.
        annotations = annotations.select_related("task__part")
    annotations = _scope_annotations(
        annotations,
        task=task,
        aggregate=aggregate,
        comprehension=comprehension,
        custom=custom,
    )
    query = (request.GET.get("q") or "").strip()
    annotations = _filter_annotation_query(annotations, query)
    status = (
        request.GET.get("status")
        if request.GET.get("status") in {"todo", "done", "study"}
        else ""
    )
    active_tab = (
        request.GET.get("tab")
        if not custom
        and request.GET.get("tab") in {"notes", "highlights"}
        else "notes"
    )
    today = timezone.localdate()
    period_filters = _annotation_period_filters(today)
    ascending_periods = {
        key for key, _title in _ANNOTATION_DATE_BUCKETS
        if request.GET.get(f"sort_{key}") == "asc"
    }
    by_context = request.GET.get("order") == "context"
    sort_params = {
        f"sort_{key}": "asc" for key, _title in _ANNOTATION_DATE_BUCKETS
        if key in ascending_periods
    }
    if by_context:
        sort_params["order"] = "context"
    if request.method == "POST":
        active_tab = "notes"
        instance = Annotation(
            user=request.user,
            kind=AnnotationKind.NOTE,
        )
        form = NewNoteForm(request.POST, instance=instance)
        if request.access.restricted_practice:
            form.fields["task"].queryset = accessible_tasks(request.access).filter(is_active=True)
        if form.is_valid():
            note = form.save()
            if _is_fetch(request):
                return JsonResponse({
                    "id": note.pk,
                    "created": True,
                    "scope_label": _annotation_scope_label(note),
                }, status=201)
            return redirect(_new_note_redirect(request, note))
        if _is_fetch(request):
            return JsonResponse({
                "error": "Corrigez la note avant de l'enregistrer.",
                "errors": form.errors,
            }, status=400)
    else:
        form = NewNoteForm()
    status_filter = _annotation_status_filter(status)
    active_kind = AnnotationKind.HIGHLIGHT if active_tab == "highlights" else AnnotationKind.NOTE
    active_filter = status_filter & Q(kind=active_kind)
    counts = annotations.aggregate(
        notes_count=Count(
            "id", filter=Q(kind=AnnotationKind.NOTE) & status_filter
        ),
        highlights_count=Count(
            "id", filter=Q(kind=AnnotationKind.HIGHLIGHT) & status_filter
        ),
        study_count=Count("id", filter=Q(study_later=True)),
        pinned_count=Count("id", filter=active_filter & Q(is_pinned=True)),
        **{
            f"period_{key}": Count(
                "id", filter=active_filter & period_filter & Q(is_pinned=False)
            )
            for key, period_filter in period_filters.items()
        },
    )
    period_counts = {key: counts.pop(f"period_{key}") for key in period_filters}
    active_rows = annotations.filter(active_filter)
    active_rows = _order_annotation_periods(
        active_rows,
        ascending_periods,
        period_filters,
        _annotation_context_rank(active_rows) if by_context else None,
    )
    preserved = dict(sort_params)
    if query:
        preserved["q"] = query
    if status:
        preserved["status"] = status
    page_params = {**preserved, "tab": active_tab}

    def page_url(number):
        return request.path + "?" + urlencode({**page_params, "page": number})

    # Search links locate an item within its whole folder without loading the
    # preceding pages (or issuing a rank query for every search result).
    if request.method == "GET" and "locate" in request.GET:
        item_id = request.GET["locate"]
        if (
            not item_id.isascii()
            or not item_id.isdigit()
            or len(item_id) > 19
            or int(item_id) > 2**63 - 1
        ):
            raise Http404
        item = get_object_or_404(
            active_rows.annotate(
                _item_context=F("_context_rank") if by_context else Value(0),
            ).values("pk", "created_at", "_item_context", "is_pinned"),
            pk=int(item_id),
        )
        period = _annotation_date_bucket(
            timezone.localtime(item["created_at"]).date(),
            today, today - timedelta(days=1), today - timedelta(days=6),
        )
        earlier_periods = Q(pk__in=[])
        for key, _title in _ANNOTATION_DATE_BUCKETS:
            if key == period:
                break
            earlier_periods |= period_filters[key]
        comparison = "lt" if period in ascending_periods else "gt"
        same_place = Q(**{f"created_at__{comparison}": item["created_at"]}) | Q(
            created_at=item["created_at"], **{f"pk__{comparison}": item["pk"]}
        )
        if by_context:
            same_place = Q(_context_rank__lt=item["_item_context"]) | (
                Q(_context_rank=item["_item_context"]) & same_place
            )
        same_place = earlier_periods | (period_filters[period] & same_place)
        preceding = active_rows.filter(
            Q(is_pinned__gt=item["is_pinned"])
            | (Q(is_pinned=item["is_pinned"]) & same_place)
        ).count()
        prefix = "highlight" if active_tab == "highlights" else "note"
        return redirect(
            page_url(preceding // NOTES_PAGE_SIZE + 1)
            + f"#{prefix}-{item['pk']}"
        )

    paginator = Paginator(active_rows, NOTES_PAGE_SIZE)
    # Reuse the exact aggregate instead of running another COUNT for this tab.
    paginator.count = counts[f"{active_tab}_count"]
    page = paginator.get_page(request.GET.get("page"))
    if (
        request.method == "GET"
        and "page" in request.GET
        and request.GET["page"] != str(page.number)
    ):
        return redirect(page_url(page.number))
    rows = list(page.object_list)
    page.object_list = rows
    notes = rows if active_tab == "notes" else []
    highlights = rows if active_tab == "highlights" else []
    _apply_scope_labels(
        rows,
        task=task,
        aggregate=aggregate,
        comprehension=comprehension,
        custom=custom,
    )
    for highlight in highlights:
        highlight.origin_label = _HIGHLIGHT_ORIGIN_LABELS[
            _highlight_origin(highlight)
        ]
    sections = _annotation_date_sections(rows, today=today)
    period_pages = {}
    preceding = counts["pinned_count"]
    for key, _title in _ANNOTATION_DATE_BUCKETS:
        period_pages[key] = preceding // NOTES_PAGE_SIZE + 1
        preceding += period_counts[key]
    for section in sections:
        if section["key"] == "pinned":
            continue
        sort_key = f"sort_{section['key']}"
        section.update(
            sort_key=sort_key,
            ascending=section["key"] in ascending_periods,
            by_context=by_context,
            context_params={
                **{key: value for key, value in page_params.items() if key != "order"},
                **({} if by_context else {"order": "context"}),
            },
            sort_params={
                **{key: value for key, value in page_params.items() if key != sort_key},
                **(
                    {"page": period_pages[section["key"]]}
                    if period_pages[section["key"]] > 1 else {}
                ),
            },
        )
    task_totals, general_counts = _annotation_counts(request.user)
    task_filters = [
        {
            "task": filter_task,
            "count": task_totals.get(filter_task.pk, 0),
        }
        # Tasks retired from the catalogue stay listed while they still own
        # annotations; their ids come from the counts above, so this needs no
        # join back onto the annotations.
        for filter_task in Task.objects.select_related("part")
        .filter(Q(is_active=True, pk__in=accessible_tasks(request.access)) | Q(pk__in=list(task_totals)))
        .order_by("part__order", "order")
    ]
    form.fields["task"].choices = [
        ("", form.fields["task"].empty_label),
    ] + [
        (item["task"].pk, str(item["task"]))
        for item in task_filters if item["task"].is_active and request.access.can_practice(item["task"])
    ]
    tab_url_prefix = "?" + (urlencode(preserved) + "&" if preserved else "")
    status_base_params = {**sort_params, "tab": active_tab}
    if query:
        status_base_params["q"] = query
    status_filters = []
    for value, label in (
        ("", "Tous"),
        ("todo", "À faire"),
        ("done", "Terminées"),
        ("study", "À étudier"),
    ):
        params = dict(status_base_params)
        if value:
            params["status"] = value
        status_filters.append(
            {
                "value": value,
                "label": label,
                "active": status == value,
                "url": request.path + "?" + urlencode(params),
            }
        )
    flashcard_params = {
        "mode": "all",
        "tab": active_tab,
    }
    if query:
        flashcard_params["q"] = query
    if status:
        flashcard_params["status"] = status
    if page.number > 1 or sort_params:
        flashcard_params["next"] = request.get_full_path()
    study_queue_url = _annotation_study_url(
        task,
        aggregate=aggregate,
        comprehension=comprehension,
        custom=custom,
    )
    if request.GET:
        study_queue_url += "?" + urlencode({"next": request.get_full_path()})
    flashcard_url = (
        _annotation_study_url(
            task,
            aggregate=aggregate,
            comprehension=comprehension,
            custom=custom,
        )
        + "?"
        + urlencode(flashcard_params)
    )
    return render(
        request,
        "study/notes/notes_list.html",
        {
            "part": task.part if task else None,
            "task": task,
            "comprehension": comprehension,
            "custom": custom,
            "scope_title": (
                task.name
                if task
                else COMPREHENSION_NOTE_LABELS[comprehension]
                if comprehension
                else "Notes personnelles"
                if custom
                else "Toutes mes notes"
                if aggregate
                else "Notes générales"
            ),
            "notes": notes,
            "highlights": highlights,
            "notes_sections": sections if active_tab == "notes" else [],
            "highlights_sections": sections if active_tab == "highlights" else [],
            "active_tab": active_tab,
            **counts,
            "page_obj": page,
            "page_links": [
                {
                    "number": number,
                    "url": page_url(number) if number != paginator.ELLIPSIS else "",
                }
                for number in paginator.get_elided_page_range(
                    page.number, on_each_side=1, on_ends=1
                )
            ],
            "previous_page_url": (
                page_url(page.previous_page_number()) if page.has_previous() else ""
            ),
            "next_page_url": (
                page_url(page.next_page_number()) if page.has_next() else ""
            ),
            "form": form,
            "aggregate": aggregate,
            "query": query,
            "status": status,
            "sort_params": sort_params,
            "task_filters": task_filters,
            "general_count": general_counts["general"],
            "custom_count": general_counts["custom"],
            "ce_count": general_counts["ecrite"],
            "co_count": general_counts["orale"],
            "tab_url_prefix": tab_url_prefix,
            "status_filters": status_filters,
            "filters_reset_url": (
                request.path + "?" + urlencode({**sort_params, "tab": active_tab})
            ),
            "flashcard_url": flashcard_url,
            "study_queue_url": study_queue_url,
        },
    )


def task_notes(request, part_slug, task_slug):
    return _notes_scope(
        request,
        _route_task(part_slug, task_slug, request=request),
    )


def general_notes(request):
    return _notes_scope(request)


def custom_notes(request):
    return _notes_scope(request, custom=True)


def comprehension_notes(request, mode):
    if mode not in COMPREHENSION_NOTE_MODES:
        raise Http404
    return _notes_scope(request, comprehension=mode)


def _annotation_anchor(annotation):
    prefix = (
        "highlight"
        if annotation.kind == AnnotationKind.HIGHLIGHT
        else "note"
    )
    return f"{prefix}-{annotation.id}"


ANNOTATION_SEARCH_LIMIT = 100


@require_GET
def annotation_search(request):
    query = (request.GET.get("q") or "").strip()
    kind = (request.GET.get("kind") or "").strip()
    study_only = request.GET.get("study") == "1"
    task_id = (request.GET.get("task") or "").strip()

    annotations = accessible_annotations(request.user).select_related(
        "task__part"
    )
    if query:
        annotations = annotations.filter(
            Q(title__icontains=query)
            | Q(body__icontains=query)
            | Q(quote__icontains=query)
            | Q(source_title__icontains=query)
        )
    if kind in AnnotationKind.values:
        annotations = annotations.filter(kind=kind)
    if study_only:
        annotations = annotations.filter(study_later=True)
    if task_id:
        if (
            not task_id.isascii()
            or not task_id.isdigit()
            or len(task_id) > 19
            or not 0 < int(task_id) <= 2**63 - 1
        ):
            return HttpResponseBadRequest("Invalid task.")
        task_id = int(task_id)
        annotations = annotations.filter(task_id=task_id)
    else:
        task_id = None

    # One row past the limit tells us whether the result set was truncated, so
    # the exact total is only worth a scan when it actually was.
    results = list(
        annotations.order_by("-created_at", "-id")[:ANNOTATION_SEARCH_LIMIT + 1]
    )
    result_limit_reached = len(results) > ANNOTATION_SEARCH_LIMIT
    if result_limit_reached:
        del results[ANNOTATION_SEARCH_LIMIT:]
        result_count = annotations.count()
    else:
        result_count = len(results)
    for annotation in results:
        annotation.scope_label = _annotation_scope_label(annotation)
        annotation.notes_url = (
            _annotation_folder_url(annotation)
            + f"&locate={annotation.pk}#"
            + _annotation_anchor(annotation)
        )
    task_options = (
        Task.objects.filter(
            pk__in=accessible_annotations(request.user)
            .exclude(task_id=None)
            .order_by()
            .values("task_id")
        )
        .select_related("part")
        .order_by("part__order", "order", "name")
    )
    return render(
        request,
        "study/notes/annotation_search.html",
        {
            "query": query,
            "selected_kind": kind,
            "study_only": study_only,
            "selected_task_id": task_id,
            "task_options": task_options,
            "results": results,
            "result_count": result_count,
            "result_limit_reached": result_limit_reached,
        },
    )


@require_GET
def annotation_study(
    request,
    part_slug=None,
    task_slug=None,
    general_only=False,
    comprehension=None,
    custom_only=False,
):
    if "scope" in request.GET:
        raise Http404
    if comprehension is not None and comprehension not in COMPREHENSION_NOTE_MODES:
        raise Http404
    requested_mode = (request.GET.get("mode") or "").strip()
    if requested_mode not in {"", "all"} or "item" in request.GET:
        raise Http404
    task = (
        _route_task(part_slug, task_slug, request=request)
        if part_slug is not None and task_slug is not None
        else None
    )
    study_mode = "all" if requested_mode == "all" else "queue"
    aggregate = (
        not task
        and not comprehension
        and not general_only
        and not custom_only
    )
    annotations = accessible_annotations(request.user)
    if aggregate:
        # Only the all-notes deck mixes scopes, so it is the only one whose
        # cards need a task and a part to label themselves.
        annotations = annotations.select_related("task__part")
    annotations = _scope_annotations(
        annotations,
        task=task,
        aggregate=aggregate,
        comprehension=comprehension,
        custom=custom_only,
    )
    query = ""
    status = ""
    active_tab = ""
    if study_mode == "queue":
        annotations = annotations.filter(study_later=True)
    else:
        query = (request.GET.get("q") or "").strip()
        status = (
            request.GET.get("status")
            if request.GET.get("status") in {"todo", "done", "study"}
            else ""
        )
        active_tab = (
            request.GET.get("tab")
            if not custom_only
            and request.GET.get("tab") in {"notes", "highlights"}
            else "notes"
        )
        annotations = _filter_annotation_query(annotations, query)
        annotations = _filter_annotation_status(annotations, status)
        annotations = annotations.filter(
            kind=(
                AnnotationKind.HIGHLIGHT
                if active_tab == "highlights"
                else AnnotationKind.NOTE
            )
        )
    items = list(annotations.order_by("-updated_at", "-id"))
    _apply_scope_labels(
        items,
        task=task,
        aggregate=aggregate,
        comprehension=comprehension,
        custom=custom_only,
    )
    back_url = (
        _annotation_scope_url(task)
        if task
        else reverse(
            "study:comprehension_notes", args=[comprehension]
        )
        if comprehension
        else reverse("study:general_notes")
        if general_only
        else reverse("study:custom_notes")
        if custom_only
        else reverse("study:notes_overview")
    )
    if study_mode == "all":
        back_params = {"tab": active_tab}
        if query:
            back_params["q"] = query
        if status:
            back_params["status"] = status
        back_url += "?" + urlencode(back_params)
    back_url = _annotation_next_url(request) or back_url
    return render(
        request,
        "study/notes/annotation_study.html",
        {
            "part": task.part if task else None,
            "task": task,
            "practice_allowed": task and request.access.can_practice(task),
            "items": items,
            "study_mode": study_mode,
            "scope_title": (
                task.name
                if task
                else COMPREHENSION_NOTE_LABELS[comprehension]
                if comprehension
                else "Notes personnelles"
                if custom_only
                else "Notes générales"
                if general_only
                else "Toutes mes notes"
            ),
            "back_url": back_url,
        },
    )


def _safe_source_path(value):
    value = (value or "").strip()
    parsed = urlsplit(value)
    if (
        not value
        or parsed.scheme
        or parsed.netloc
        or not parsed.path.startswith("/")
    ):
        raise ValueError("Invalid source path.")
    path = parsed.path
    if parsed.query:
        path += "?" + parsed.query
    return path[:500]


def _annotation_task(value):
    if not value:
        return None
    try:
        task_id = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError("Invalid task.") from error
    return get_object_or_404(
        Task.objects.select_related("part"),
        pk=task_id,
        is_active=True,
    )


def _annotation_source_key(value):
    value = (value or "").strip()
    if not ANNOTATION_SOURCE_KEY_RE.fullmatch(value):
        raise ValueError("Invalid annotation source key.")
    return value


def _writing_sujet_progress_payload(user, source_key):
    """Refreshed EE Tâche 1 progress for a highlight's sujet, if it has one.

    Only ``writing-sujet:<id>`` source keys resolve, and the progress helper
    derives its answer from the learner's own rows, so the sujet itself never
    has to be fetched. A key can still carry an id no sujet can have — the
    pattern accepts ``writing-sujet:0:personal`` — so the lookup stays
    optional rather than assuming a row comes back.
    """
    sujet_id = writing_sujet_id_from_source_key(source_key)
    if sujet_id is None or sujet_id <= 0:
        return {}
    progress = writing_sujet_progress_by_id(user, [sujet_id]).get(sujet_id)
    if progress is None:
        return {}
    return {
        "writing_sujet_progress": {
            "sujet_id": sujet_id,
            "completed": progress.explicitly_completed,
            "sujet": {
                "status": progress.status,
                "label": progress.label,
            },
        }
    }


def _subject_progress_payload(user, source_path):
    match = SUBJECT_SOURCE_PATH_RE.fullmatch(source_path.split("?", 1)[0])
    if match is None:
        return {}
    prompt = (
        Prompt.objects.filter(
            pk=match.group("prompt_id"),
            is_active=True,
            response__is_active=True,
            theme__task__part__slug=EXPRESSION_PART_BY_PATH[match.group("part")],
            theme__task__slug=match.group("task"),
        )
        .values("response_id")
        .first()
    )
    if prompt is None:
        return {}
    response_id = prompt["response_id"]
    progress = subject_progress_by_response(user, {response_id})[response_id]
    return {
        "subject_progress": {
            "response_id": response_id,
            "completed": progress.explicitly_completed,
            "subject": {
                "status": progress.status,
                "label": progress.label,
            },
        }
    }


def _annotation_overlap_ids(value):
    if value is None:
        return None
    if not value:
        return []
    parts = value.split(",")
    if len(parts) > 100:
        raise ValueError("Too many overlapping highlights.")
    ids = [int(part) for part in parts]
    if any(pk <= 0 for pk in ids):
        raise ValueError("Invalid overlapping highlight.")
    return list(dict.fromkeys(ids))


def _annotation_overlap_revisions(value):
    if value is None:
        return None
    revisions = json.loads(value)
    if not isinstance(revisions, dict) or len(revisions) > 100:
        raise ValueError("Invalid highlight revisions.")
    parsed = {}
    for raw_id, revision in revisions.items():
        pk = int(raw_id)
        if pk <= 0 or not isinstance(revision, str) or len(revision) > 64:
            raise ValueError("Invalid highlight revision.")
        parsed[pk] = revision
    return parsed


def _annotation_prompt_scope(prompt):
    if prompt.response.semantic_group:
        path = prompt_detail_url(prompt)
        scope = Q(source_path=path) | Q(source_path__startswith=f"{path}?")
        if prompt.content_key.startswith("tache2:"):
            numeric_path = reverse(
                "study:response_detail", args=["eo", "tache-2", prompt.pk],
            )
            scope |= Q(source_path=numeric_path) | Q(
                source_path__startswith=f"{numeric_path}?",
            )
        return path, scope
    siblings = list(
        lean_prompt_rows(
            prompt.response.prompts.filter(
                is_active=True,
                theme__task__isnull=False,
            ).select_related("theme__task__part")
        )
    )
    canonical = next(
        (sibling for sibling in siblings if sibling.is_canonical),
        prompt,
    )
    canonical_path = prompt_detail_url(canonical)
    sibling_paths = [
        prompt_detail_url(sibling)
        for sibling in siblings
    ]
    source_filter = Q(source_path=canonical_path) | Q(
        source_path__startswith=f"{canonical_path}?"
    )
    for sibling_path in sibling_paths:
        source_filter |= Q(source_path=sibling_path)
        source_filter |= Q(
            source_path__startswith=f"{sibling_path}?"
        )
    return canonical_path, source_filter


def _annotation_writing_sujet_scope(sujet, tache, *, prefer_edit=False):
    canonical_by_slug = content_module.ee_writing_canonical_slug_by_slug(tache)
    canonical_slug = canonical_by_slug.get(sujet.slug, sujet.slug)
    sibling_slugs = {sujet.slug} | {
        slug
        for slug, target_slug in canonical_by_slug.items()
        if target_slug == canonical_slug
    }
    siblings = list(
        WritingSujet.objects.filter(
            task=sujet.task,
            slug__in=sibling_slugs,
            is_active=True,
        ).only("pk", "slug", "task_id").order_by("order", "pk")
    )
    canonical = next(
        (item for item in siblings if item.slug == canonical_slug),
        sujet,
    )
    canonical_path = reverse(
        (
            "study:writing_sujet_edit"
            if prefer_edit
            else "study:writing_sujet_detail"
        ),
        args=[sujet.task.part.slug, sujet.task.slug, canonical.pk],
    )
    source_filter = Q(source_path=canonical_path) | Q(
        source_path__startswith=f"{canonical_path}?"
    )
    for sibling in siblings:
        for route_name in (
            "study:writing_sujet_detail",
            "study:writing_sujet_edit",
        ):
            sibling_path = reverse(
                route_name,
                args=[sujet.task.part.slug, sujet.task.slug, sibling.pk],
            )
            source_filter |= Q(source_path=sibling_path)
            source_filter |= Q(source_path__startswith=f"{sibling_path}?")
    return canonical_path, source_filter


def _annotation_source_scope(source_path):
    base_path = source_path.split("?", 1)[0]
    if (
        LEARNING_LESSON_PATH_RE.fullmatch(base_path)
        or base_path == reverse("study:eo_tache_one_response")
    ):
        # Level/search navigation and save/edit notices do not create a
        # different annotation source.
        return base_path, Q(source_path=base_path) | Q(source_path__startswith=base_path + "?")
    match = SUBJECT_SOURCE_PATH_RE.fullmatch(base_path)
    if match:
        prompt = (
            lean_prompt_rows(
                Prompt.objects.filter(
                    pk=match.group("prompt_id"),
                    is_active=True,
                    response__is_active=True,
                    theme__task__part__slug=EXPRESSION_PART_BY_PATH[
                        match.group("part")
                    ],
                    theme__task__slug=match.group("task"),
                ).select_related("response", "theme__task__part"),
                with_response=True,
            )
            .first()
        )
        if prompt is not None:
            return _annotation_prompt_scope(prompt)
    writing_match = WRITING_SUJET_PATH_RE.fullmatch(base_path)
    if writing_match:
        part_slug = EXPRESSION_PART_BY_PATH[writing_match.group("part")]
        task_slug = writing_match.group("task")
        tache = {
            content_module.EE_TACHE_ONE_TASK: 1,
            content_module.EE_TACHE_TWO_TASK: 2,
        }.get((part_slug, task_slug))
        if tache is not None:
            sujet = (
                WritingSujet.objects.filter(
                    pk=writing_match.group("sujet_id"),
                    is_active=True,
                    task__part__slug=part_slug,
                    task__slug=task_slug,
                )
                .select_related("task__part")
                .defer("prompt", "versions")
                .first()
            )
            if sujet is not None:
                return _annotation_writing_sujet_scope(
                    sujet,
                    tache,
                    prefer_edit=bool(writing_match.group("edit")),
                )
    tache_two_match = TACHE_TWO_SUBJECT_PATH_RE.fullmatch(base_path)
    if tache_two_match:
        prompt = (
            lean_prompt_rows(
                Prompt.objects.filter(
                    content_key=content_module.tache_two_subject_content_key(
                        tache_two_match.group("month"),
                        int(tache_two_match.group("batch")),
                        int(tache_two_match.group("subject")),
                    ),
                    is_active=True,
                    response__is_active=True,
                    theme__task__part__slug=EXPRESSION_PART_BY_PATH[
                        tache_two_match.group("part")
                    ],
                    theme__task__slug=tache_two_match.group("task"),
                ).select_related("response", "theme__task__part"),
                with_response=True,
            )
            .first()
        )
        if prompt is not None:
            return _annotation_prompt_scope(prompt)
    return source_path, Q(source_path=source_path)


@require_GET
def annotations_for_source(request):
    try:
        source_path = _safe_source_path(request.GET.get("source_path"))
    except ValueError:
        return HttpResponseBadRequest("Invalid source path.")
    _check_source_access(request, source_path)
    canonical_path, source_filter = _annotation_source_scope(source_path)
    unresolved = set()
    subject = SUBJECT_SOURCE_PATH_RE.fullmatch(canonical_path.split("?", 1)[0])
    ee3 = subject and (subject["part"], subject["task"]) == ("ecrite", "tache-3")
    if not ee3 and not canonical_path.startswith(COMPREHENSION_PATH_PREFIX):
        from study.notes.anchors import recover_published_tache_two_highlights
        from study.expression.eo.annotations import preserve_public_response_annotations
        from study.expression.ee.annotations import preserve_writing_response_annotations

        recover_published_tache_two_highlights(request.user, source_filter)
        unresolved = preserve_public_response_annotations(request.user, source_filter)
        writing_match = WRITING_SUJET_PATH_RE.fullmatch(canonical_path.split("?", 1)[0])
        if writing_match and writing_match["part"] == "ecrite" and writing_match["task"] in {"tache-1", "tache-2"}:
            ee2_sujet_id = int(writing_match["sujet_id"]) if writing_match["task"] == "tache-2" else None
            unresolved.update(preserve_writing_response_annotations(
                request.user, source_filter, ee2_sujet_id=ee2_sujet_id,
            ))
    highlights = list(
        accessible_annotations(request.user).filter(
            source_filter,
            kind=AnnotationKind.HIGHLIGHT,
            hidden_on_source=False,
        ).exclude(pk__in=unresolved).values(
            "id",
            "quote",
            "source_key",
            "start_offset",
            "end_offset",
            "prefix",
            "suffix",
            "updated_at",
        )
    )
    for highlight in highlights:
        highlight["revision"] = highlight.pop("updated_at").isoformat()
        highlight["delete_url"] = reverse(
            "study:annotation_delete",
            args=[highlight["id"]],
        )
    return JsonResponse({"highlights": highlights})


class HighlightConflictError(Exception):
    pass


def _save_highlights(
    proposed, source_filter, overlap_ids, overlap_revisions, *,
    ensure=False, covered=False,
):
    from study.expression.eo.annotations import capture_public_response_anchor

    with transaction.atomic(), lock_ee2_personal_annotation_source(proposed):
        source_candidates = Annotation.objects.select_for_update().filter(
            source_filter,
            user=proposed.user,
            kind=AnnotationKind.HIGHLIGHT,
            hidden_on_source=False,
        )
        candidates = source_candidates.filter(source_key=proposed.source_key)
        if ensure:
            unchanged = candidates.filter(
                source_path=proposed.source_path,
                task=proposed.task,
                quote=proposed.quote,
                start_offset=proposed.start_offset,
                end_offset=proposed.end_offset,
                prefix=proposed.prefix,
                suffix=proposed.suffix,
            ).first()
            if unchanged is not None:
                # A completed merge may be retried with its original revisions.
                remaining_ids = set(
                    Annotation.objects.filter(
                        user=proposed.user, pk__in=overlap_ids or [],
                    ).values_list("pk", flat=True)
                )
                removed_ids = [
                    pk for pk in overlap_ids or [] if pk not in remaining_ids
                ]
                return [unchanged], False, removed_ids
        if overlap_ids is None:
            candidates = candidates.filter(
                start_offset__lt=proposed.end_offset,
                end_offset__gt=proposed.start_offset,
            )
            overlapping = list(candidates.order_by("-updated_at", "-id"))
        else:
            overlapping = list(
                source_candidates.filter(id__in=overlap_ids).order_by(
                    "-updated_at", "-id",
                )
            )
            if any(
                item.source_key != proposed.source_key
                and (
                    item.source_key.startswith("english:")
                    or proposed.source_key.startswith("english:")
                )
                for item in overlapping
            ):
                raise HighlightConflictError(
                    "Ces surlignages appartiennent à des textes différents. "
                    "Réessayez avec la sélection actualisée."
                )
            if overlap_revisions is not None and (
                len(overlapping) != len(overlap_ids)
                or any(
                    item.updated_at.isoformat() != overlap_revisions[item.id]
                    for item in overlapping
                )
            ):
                raise HighlightConflictError(
                    "Ce surlignage a changé dans un autre onglet. "
                    "Réessayez avec la version actualisée."
                )
            if ensure and covered and overlapping:
                return overlapping, False, []
            exact_retry = candidates.filter(
                start_offset=proposed.start_offset,
                end_offset=proposed.end_offset,
            ).exclude(id__in=overlap_ids).first()
            if exact_retry:
                overlapping.append(exact_retry)
        annotation = next(
            (
                item for item in overlapping
                if item.source_key == proposed.source_key
                and item.start_offset == proposed.start_offset
                and item.end_offset == proposed.end_offset
            ),
            None,
        )
        if annotation is None:
            annotation = next(
                (item for item in overlapping if item.source_key == proposed.source_key),
                None,
            )
        if annotation is None:
            annotation = next(
                (
                    item for item in overlapping
                    if item.start_offset == proposed.start_offset
                    and item.end_offset == proposed.end_offset
                ),
                overlapping[0] if overlapping else None,
            )
        created = annotation is None
        previous_anchor = (
            annotation.response_anchor
            if annotation is not None and (
                annotation.source_path == proposed.source_path
                and annotation.source_key == proposed.source_key
                and annotation.quote == proposed.quote
                and annotation.start_offset == proposed.start_offset
                and annotation.end_offset == proposed.end_offset
                and annotation.prefix == proposed.prefix
                and annotation.suffix == proposed.suffix
                and annotation.task_id == proposed.task_id
            )
            else {}
        )
        if created:
            annotation = proposed
        else:
            annotation.task = proposed.task
            annotation.source_path = proposed.source_path
            annotation.source_key = proposed.source_key
            annotation.quote = proposed.quote
            annotation.source_title = proposed.source_title
            annotation.prefix = proposed.prefix
            annotation.suffix = proposed.suffix
            annotation.body = proposed.body
            annotation.start_offset = proposed.start_offset
            annotation.end_offset = proposed.end_offset
            annotation.study_later = any(item.study_later for item in overlapping)
        annotation.response_anchor = previous_anchor or capture_public_response_anchor(annotation)
        annotation.full_clean(validate_constraints=False)
        try:
            with transaction.atomic():
                annotation.save()
        except IntegrityError:
            concurrent = candidates.filter(
                start_offset=proposed.start_offset,
                end_offset=proposed.end_offset,
            ).first()
            if (
                not created
                or overlapping
                or concurrent is None
                or concurrent.quote != proposed.quote
            ):
                raise HighlightConflictError(
                    "Les surlignages de cette page ont changé. "
                    "Actualisez la page puis réessayez."
                )
            annotation = concurrent
            created = False
        removed_ids = [item.id for item in overlapping if item.id != annotation.id]
        if removed_ids:
            Annotation.objects.filter(user=proposed.user, id__in=removed_ids).delete()
    return [annotation], created, removed_ids


def _translation_note_highlight(note, raw):
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Invalid highlight selection.")
    quote = data.get("quote")
    start = data.get("start")
    end = data.get("end")
    prefix = data.get("prefix", "")
    suffix = data.get("suffix", "")
    covered = data.get("fully_highlighted", False)
    if (
        not isinstance(quote, str)
        or not quote.strip()
        or len(quote) > MAX_ANNOTATION_QUOTE_LENGTH
        or type(start) is not int
        or type(end) is not int
        or start < 0
        or start > note.start_offset
        or end < note.end_offset
        or not isinstance(prefix, str)
        or not isinstance(suffix, str)
        or not isinstance(covered, bool)
    ):
        raise ValueError("Invalid highlight selection.")
    highlight = Annotation(
        user=note.user,
        task=note.task,
        kind=AnnotationKind.HIGHLIGHT,
        source_path=note.source_path,
        source_key=note.source_key,
        source_title=note.source_title,
        quote=quote,
        start_offset=start,
        end_offset=end,
        prefix=prefix[-160:],
        suffix=suffix[:160],
    )
    highlight.full_clean(validate_constraints=False)
    return highlight, covered


def _highlight_payload(highlight):
    return {
        "id": highlight.pk,
        "quote": highlight.quote,
        "start_offset": highlight.start_offset,
        "end_offset": highlight.end_offset,
        "prefix": highlight.prefix,
        "suffix": highlight.suffix,
        "source_key": highlight.source_key,
        "revision": highlight.updated_at.isoformat(),
        "delete_url": reverse("study:annotation_delete", args=[highlight.pk]),
    }


@require_POST
def annotation_create(request):
    kind = (request.POST.get("kind") or "").strip()
    if kind not in AnnotationKind.values:
        return HttpResponseBadRequest("Invalid annotation kind.")
    translate_with = (request.POST.get("translate_with") or "").strip()
    if translate_with not in ("", "deepl") or (
        translate_with and kind != AnnotationKind.NOTE
    ):
        return JsonResponse(
            {"error": "La traduction automatique est réservée aux nouvelles notes."},
            status=400,
        )
    quote = request.POST.get("quote") or ""
    body = (request.POST.get("body") or "").strip()
    if translate_with and body:
        return JsonResponse(
            {"error": "Cette action crée la note à partir de la traduction."},
            status=400,
        )
    highlight_selection = request.POST.get("highlight_selection")
    if highlight_selection is not None and not translate_with:
        return JsonResponse(
            {"error": "Le surlignage combiné est réservé aux notes traduites."},
            status=400,
        )
    if not quote.strip():
        return JsonResponse(
            {"error": "Sélectionnez du texte avant de continuer."},
            status=400,
        )
    if len(quote) > MAX_ANNOTATION_QUOTE_LENGTH:
        return JsonResponse(
            {"error": "La sélection est trop longue."},
            status=400,
        )
    if len(body) > MAX_ANNOTATION_BODY_LENGTH:
        return JsonResponse(
            {"error": "La note est trop longue."},
            status=400,
        )
    try:
        task = _annotation_task(request.POST.get("task_id"))
        source_path = _safe_source_path(request.POST.get("source_path"))
        _check_source_access(request, source_path, task)
        source_path, source_filter = _annotation_source_scope(source_path)
        source_key = _annotation_source_key(request.POST.get("source_key"))
        overlap_ids = _annotation_overlap_ids(request.POST.get("overlap_ids"))
        overlap_revisions = _annotation_overlap_revisions(
            request.POST.get("overlap_revisions")
        )
        start_offset = int(request.POST.get("start_offset", ""))
        end_offset = int(request.POST.get("end_offset", ""))
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Invalid annotation data.")
    if start_offset < 0 or end_offset <= start_offset:
        return HttpResponseBadRequest("Invalid annotation offsets.")
    if overlap_ids and (
        overlap_revisions is None
        or set(overlap_ids) != set(overlap_revisions)
    ):
        return HttpResponseBadRequest("Invalid highlight revisions.")

    values = {
        "task": task,
        "quote": quote,
        "source_title": (request.POST.get("source_title") or "")[:300],
        "prefix": (request.POST.get("prefix") or "")[-160:],
        "suffix": (request.POST.get("suffix") or "")[:160],
        "body": body,
    }
    from study.expression.eo.annotations import capture_public_response_anchor

    annotation = Annotation(
        user=request.user,
        kind=kind,
        source_path=source_path,
        source_key=source_key,
        start_offset=start_offset,
        end_offset=end_offset,
        **values,
    )
    requested_highlight = None
    highlight_covered = False
    if highlight_selection is not None:
        try:
            requested_highlight, highlight_covered = _translation_note_highlight(
                annotation, highlight_selection,
            )
            if (
                overlap_ids is None
                or overlap_revisions is None
                or set(overlap_ids) != set(overlap_revisions)
                or (highlight_covered and not overlap_ids)
            ):
                raise ValueError("Missing highlight revisions.")
        except (TypeError, ValueError, ValidationError):
            return JsonResponse(
                {"error": "Les données de surlignage sont invalides."},
                status=400,
            )
    removed_ids = []
    saved_highlights = []
    highlight_removed_ids = []
    highlight_error = None
    try:
        if kind == AnnotationKind.HIGHLIGHT:
            items, created, removed_ids = _save_highlights(
                annotation, source_filter, overlap_ids, overlap_revisions,
            )
            annotation = items[0]
        else:
            annotation.response_anchor = capture_public_response_anchor(annotation)
            annotation.full_clean()
            if translate_with:
                try:
                    translated = _selection_translation(quote.strip(), deepl_only=True)
                except SelectionTranslationError as error:
                    messages = {
                        "not_configured": "La traduction n’est pas configurée.",
                        "too_long": "Sélectionnez un passage de 2 000 caractères maximum.",
                        "upstream": "Le service de traduction est indisponible. Réessayez.",
                        "empty": "Le service de traduction a renvoyé une réponse vide.",
                    }
                    return JsonResponse(
                        {
                            "error": messages[error.code] + " Aucune note n’a été enregistrée.",
                            "code": error.code,
                        },
                        status=error.status,
                    )
                annotation.body = translated["translation"]
                if len(annotation.body) > MAX_ANNOTATION_BODY_LENGTH:
                    return JsonResponse(
                        {"error": "La traduction est trop longue. Aucune note n’a été enregistrée."},
                        status=400,
                    )
                with transaction.atomic():
                    # Serialize exact retries without deduplicating ordinary notes.
                    owner = get_user_model().objects.select_for_update(no_key=True).only(
                        "pk",
                    ).filter(pk=request.user.pk, is_active=True).first()
                    if owner is None:
                        return JsonResponse(
                            {"error": "Votre session a expiré. Reconnectez-vous."},
                            status=401,
                        )
                    with lock_ee2_personal_annotation_source(annotation):
                        existing = Annotation.objects.filter(
                            user=request.user,
                            kind=kind,
                            task=task,
                            source_path=source_path,
                            source_key=source_key,
                            start_offset=start_offset,
                            end_offset=end_offset,
                            quote=quote,
                            prefix=annotation.prefix,
                            suffix=annotation.suffix,
                            body=annotation.body,
                        ).first()
                        created = existing is None
                        if created:
                            annotation.save()
                        else:
                            annotation = existing
                if requested_highlight is not None:
                    try:
                        saved_highlights, _, highlight_removed_ids = _save_highlights(
                            requested_highlight, source_filter,
                            overlap_ids, overlap_revisions,
                            ensure=True, covered=highlight_covered,
                        )
                    except (HighlightConflictError, WritingSourceChanged) as error:
                        highlight_error = str(error)
                    except ValidationError as error:
                        highlight_error = " ".join(error.messages)
            else:
                with lock_ee2_personal_annotation_source(annotation):
                    annotation.save()
                created = True
    except (HighlightConflictError, WritingSourceChanged) as error:
        return JsonResponse({"error": str(error)}, status=409)
    except ValidationError as error:
        return JsonResponse(
            {"error": " ".join(error.messages)},
            status=400,
        )
    payload = {
        "id": annotation.id,
        "created": created,
        "removed_ids": removed_ids,
        "revision": annotation.updated_at.isoformat(),
        "delete_url": reverse(
            "study:annotation_delete",
            args=[annotation.id],
        ),
        "notes_url": (
            _annotation_folder_url(annotation)
            + "#"
            + _annotation_anchor(annotation)
        ),
    }
    if translate_with:
        payload["provider"] = "deepl"
    if requested_highlight is not None:
        payload["highlight"] = {
            "items": [_highlight_payload(item) for item in saved_highlights],
            "removed_ids": highlight_removed_ids,
            "error": highlight_error,
        }
    payload.update(
        formulation_annotation_progress_payload(
            request.user,
            annotation.source_key,
            annotation.source_path,
        )
    )
    if annotation.kind == AnnotationKind.HIGHLIGHT or saved_highlights:
        payload.update(
            _writing_sujet_progress_payload(
                request.user,
                annotation.source_key,
            )
        )
        payload.update(
            _subject_progress_payload(
                request.user,
                annotation.source_path,
            )
        )
    return JsonResponse(payload, status=201 if created else 200)


def _is_fetch(request):
    return request.headers.get("X-Requested-With") == "fetch"


def _annotation_next_url(request):
    """The caller-supplied return URL, when it is safe to follow."""
    params = request.POST if request.method == "POST" else request.GET
    candidate = params.get("next")
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return None


def _annotation_redirect(request, annotation):
    return _annotation_next_url(request) or _annotation_folder_url(annotation)


def _annotation_action_queryset(request):
    """The learner's annotations, joined only when the response needs it.

    A card action answers JSON, or redirects to the URL the form carried;
    neither walks to the task. It is only the bare fallback redirect that
    rebuilds a folder URL, and there one compact join beats lazily loading the
    task and its part one round trip at a time.
    """
    annotations = accessible_annotations(request.user)
    if _is_fetch(request) or _annotation_next_url(request) is not None:
        return annotations
    return annotations.select_related("task__part")


@require_POST
def annotation_update(request, pk):
    annotation = get_object_or_404(
        _annotation_action_queryset(request),
        pk=pk,
        kind=AnnotationKind.NOTE,
    )
    form = NoteForm(request.POST, instance=annotation)
    if not form.is_valid():
        return JsonResponse(
            {"error": "Corrigez la note avant de l'enregistrer."},
            status=400,
        )
    annotation = form.save(commit=False)
    annotation.save(update_fields=["title", "body", "updated_at"])
    redirect_url = _annotation_redirect(request, annotation) + f"#note-{pk}"
    if _is_fetch(request):
        # The rendered body lets callers such as the study deck refresh a
        # single card instead of reloading and losing their place.
        return JsonResponse(
            {
                "redirect_url": redirect_url,
                "id": annotation.pk,
                "title": annotation.title,
                "body": annotation.body,
                "body_html": render_markdown(annotation.body),
                "title_html": render_to_string(
                    "study/notes/partials/annotation_speech_title.html",
                    {"title": annotation.title}, request=request,
                ),
            }
        )
    return redirect(redirect_url)


@require_POST
def annotation_pin_toggle(request, pk):
    annotation = get_object_or_404(
        _annotation_action_queryset(request), pk=pk, kind=AnnotationKind.NOTE
    )
    value = request.POST.get("is_pinned")
    if value not in {"0", "1"}:
        return HttpResponseBadRequest("Invalid pin status.")
    annotation.is_pinned = value == "1"
    annotation.save(update_fields=["is_pinned"])
    if _is_fetch(request):
        return JsonResponse({"id": annotation.pk, "is_pinned": annotation.is_pinned})
    target = urlsplit(_annotation_redirect(request, annotation))
    params = parse_qs(target.query)
    params.pop("page", None)
    params["locate"] = [str(pk)]
    redirect_url = target._replace(
        query=urlencode(params, doseq=True), fragment=f"note-{pk}"
    ).geturl()
    return redirect(redirect_url)


@require_POST
def annotation_study_toggle(request, pk):
    annotation = get_object_or_404(
        _annotation_action_queryset(request),
        pk=pk,
    )
    value = request.POST.get("study_later")
    if value not in {"0", "1"}:
        return HttpResponseBadRequest("Invalid study status.")
    annotation.study_later = value == "1"
    annotation.save(update_fields=["study_later", "updated_at"])
    if _is_fetch(request):
        return JsonResponse(
            {
                "study_later": annotation.study_later,
                "id": annotation.pk,
                "kind": annotation.kind,
            }
        )
    return redirect(_annotation_redirect(request, annotation))


@require_POST
def annotation_complete_toggle(request, pk):
    annotation = get_object_or_404(
        _annotation_action_queryset(request),
        pk=pk,
    )
    value = request.POST.get("completed")
    if value not in {"0", "1"}:
        return HttpResponseBadRequest("Invalid completion status.")
    annotation.completed_at = timezone.now() if value == "1" else None
    annotation.save(update_fields=["completed_at", "updated_at"])
    if _is_fetch(request):
        return JsonResponse(
            {
                "completed": annotation.completed,
                "id": annotation.pk,
                "kind": annotation.kind,
            }
        )
    return redirect(_annotation_redirect(request, annotation))


@require_POST
def annotation_delete(request, pk):
    annotation = get_object_or_404(
        _annotation_action_queryset(request),
        pk=pk,
    )
    is_fetch = _is_fetch(request)
    # Resolved before the row goes away, and only for the caller that follows
    # it: a fetch response never redirects.
    target = None if is_fetch else _annotation_redirect(request, annotation)
    payload = {
        "deleted": True,
        "id": annotation.pk,
        "kind": annotation.kind,
        "was_study": annotation.study_later,
        "scope": _annotation_scope_key(annotation),
    }
    source_key = annotation.source_key
    source_path = annotation.source_path
    kind = annotation.kind
    annotation.delete()
    payload.update(
        formulation_annotation_progress_payload(
            request.user,
            source_key,
            source_path,
        )
    )
    if kind == AnnotationKind.HIGHLIGHT:
        payload.update(
            _writing_sujet_progress_payload(request.user, source_key)
        )
        payload.update(
            _subject_progress_payload(request.user, source_path)
        )
    if is_fetch:
        return JsonResponse(payload)
    return redirect(target)


TRANSLATION_MAX_LENGTH = 2000


class SelectionTranslationError(Exception):
    def __init__(self, code, status):
        super().__init__(code)
        self.code = code
        self.status = status


def _deepl_translation(text, api_key):
    try:
        return deepl_translate([text], api_key)[0]
    except DeepLResponseError:
        return None


def _libretranslate_translation(text, endpoint):
    payload = {
        "q": text,
        "source": "fr",
        "target": "en",
        "format": "text",
    }
    api_key = getattr(settings, "TRANSLATION_API_KEY", "")
    if api_key:
        payload["api_key"] = api_key
    body = _post_json(endpoint, payload)
    if not isinstance(body, dict):
        return None
    translation = body.get("translatedText", "")
    if isinstance(translation, list):
        if len(translation) != 1:
            return None
        translation = translation[0]
    return translation if isinstance(translation, str) else None


def _selection_translation(text, *, deepl_only=False):
    deepl_key = getattr(settings, "DEEPL_API_KEY", "")
    endpoint = getattr(settings, "TRANSLATION_API_URL", "")
    if not deepl_key and (deepl_only or not endpoint):
        raise SelectionTranslationError("not_configured", 503)

    if not text:
        raise SelectionTranslationError("no_text", 400)
    if len(text) > TRANSLATION_MAX_LENGTH:
        raise SelectionTranslationError("too_long", 413)

    provider = "deepl" if deepl_key else "libretranslate"
    target = settings.DEEPL_TARGET_LANG if deepl_key else "en"
    cache_key = f"translation:{provider}:fr:{target}:" + hashlib.sha256(
        text.encode("utf-8")
    ).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return {"translation": cached, "provider": provider, "cached": True}

    try:
        if deepl_key:
            translation = _deepl_translation(text, deepl_key)
        else:
            translation = _libretranslate_translation(text, endpoint)
    except (OSError, HTTPException, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SelectionTranslationError("upstream", 502) from error

    if translation is None:
        raise SelectionTranslationError("upstream", 502)
    translation = translation.strip()
    if not translation:
        raise SelectionTranslationError("empty", 502)

    cache.set(cache_key, translation, 60 * 60 * 24 * 30)
    return {"translation": translation, "provider": provider}


@require_POST
def translate_selection(request):
    """Translate through configured DeepL or a LibreTranslate-compatible service."""
    text = (request.POST.get("text") or "").strip()
    try:
        translated = _selection_translation(text)
    except SelectionTranslationError as error:
        if error.code == "no_text":
            return HttpResponseBadRequest("Aucun texte à traduire.")
        return JsonResponse({"error": error.code}, status=error.status)
    return JsonResponse(translated)
