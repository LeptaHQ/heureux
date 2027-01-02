"""Shared timed simulation views for the three writing tasks."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.contrib import messages
from django.db import DatabaseError, InterfaceError, connections, transaction
from django.db.models import Count, Exists, F, Max, Min, OuterRef, Q
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods, require_POST, require_safe
from django.views.decorators.vary import vary_on_headers

from study.accounts import github_copilot
from study.catalogue import loader as content_module
from study.catalogue import registry as catalogue
from study.catalogue.loader import _ee_word_count
from study.db.querysets import published_writing_sujets
from study.expression.ee.prompts import display_writing_prompt
from study.expression.subject_retries import subject_retry_ids
from study.models import (
    Prompt,
    Task,
    WritingSimulationAttempt,
    WritingSimulationAttemptStatus,
    WritingSimulationEvaluationStatus,
    WritingSujetCompletion,
    WrittenResponseCompletion,
)
from study.navigation.routing import subject_selection_url
from study.review.progress import writing_sujet_progress_by_id
from study.simulation import copilot_runtime, writing_evaluation
from study.simulation.evaluation import (
    PROVIDER_LABELS, REFRESH_FAILED, EvaluationError, available_providers, is_older_report, timed_phase,
)
from study.simulation.job_queue import JobQueue, save_result
from study.templatetags.study_markdown import render_markdown_prose
from .simulation import (
    PickerSubject,
    picker_rows,
    prompt_themes,
    render_subject_picker,
    saved_session_context,
    studio_navigation,
    subject_picker_context,
)

logger = logging.getLogger(__name__)

MAX_BODY_LENGTH = 20_000
EVALUATION_STALE_AFTER = timedelta(minutes=5)
EVALUATION_LEASE = timedelta(seconds=45)
_EVALUATION_HEARTBEAT_SECONDS = 15
_FINISHED_FIELDS = ("status", "submitted_at", "word_count")
_DRAFT_CONFLICT = (
    "Un autre onglet a enregistré un brouillon plus récent. Votre texte est affiché ci-dessous, "
    "mais n’a pas été enregistré. Rechargez le brouillon enregistré ou relisez votre texte avant de l’enregistrer à nouveau."
)
_EVALUATION_FIELDS = (
    "status", "evaluation_status", "evaluation", "evaluation_started_at", "evaluation_lease_until", "evaluation_error",
    "evaluation_queued_at", "proposal_edits",
)
_WRITING_LABELS = {**PROVIDER_LABELS, **copilot_runtime.LABELS}
_EVALUATION_SEND_LABELS = {**_WRITING_LABELS, "groq": "Groq (Qwen 3.8 27B)"}


@dataclass(frozen=True)
class WritingSimulationSpec:
    number: int
    minutes_setting: str
    response_label: str
    response_placeholder: str

    @property
    def task_slug(self):
        return f"tache-{self.number}"

    @property
    def task_label(self):
        return f"EE Tâche {self.number}"

    @property
    def word_min(self):
        return content_module.EE_WRITING_PRACTICE_WORD_LIMITS[self.number][0]

    @property
    def word_max(self):
        return content_module.EE_WRITING_PRACTICE_WORD_LIMITS[self.number][1]

    @property
    def word_range(self):
        return f"{self.word_min}–{self.word_max} mots"

    @property
    def route_prefix(self):
        return f"ee{self.number}_simulation"

    @property
    def minutes(self):
        return getattr(settings, self.minutes_setting)

    @property
    def route_names(self):
        prefix = self.route_prefix
        return {
            "picker": f"study:ee{self.number}_subject_picker",
            "setup": f"study:{prefix}",
            "start": f"study:{prefix}_start",
            "delete": f"study:{prefix}_delete",
            "attempt": f"study:{prefix}_attempt",
            "timer": f"study:{prefix}_timer",
            "evaluate": f"study:{prefix}_evaluate",
        }

    @property
    def context(self):
        return {
            "number": self.number,
            "code": f"EE{self.number}",
            "label": self.task_label,
            "word_min": self.word_min,
            "word_max": self.word_max,
            "minutes": self.minutes,
            "response_label": self.response_label,
            "response_placeholder": self.response_placeholder,
        }


SPECS = {
    1: WritingSimulationSpec(
        number=1,
        minutes_setting="EE1_SIMULATION_MINUTES",
        response_label="Votre message",
        response_placeholder="Rédigez votre message ici…",
    ),
    2: WritingSimulationSpec(
        number=2,
        minutes_setting="EE2_SIMULATION_MINUTES",
        response_label="Votre production",
        response_placeholder="Rédigez votre production ici…",
    ),
    3: WritingSimulationSpec(
        number=3,
        minutes_setting="EE3_SIMULATION_MINUTES",
        response_label="Votre production",
        response_placeholder="Reformulez les deux points de vue sans donner votre avis…",
    ),
}


def task_for(spec):
    return get_object_or_404(
        Task.objects.select_related("part"),
        part__slug="ee",
        part__is_active=True,
        part__available=True,
        slug=spec.task_slug,
        is_active=True,
        available=True,
    )


def _single_post_value(request, key):
    values = request.POST.getlist(key)
    if len(values) != 1:
        raise ValueError(f"Le champ {key} est invalide.")
    return values[0]


def _subjects(task, spec):
    if spec.number != 3:
        return published_writing_sujets().filter(task=task)
    return Prompt.objects.filter(
        theme__task=task, theme__is_active=True, is_active=True, response__is_active=True,
        content_key__in=[
            key for key, (_, source) in catalogue.ee_tache_three_sources_by_key().items()
            if source.has_usable_documents
        ],
    )


def _subject_id(value):
    return int(value) if 0 < len(value) <= 18 and value.isascii() and value.isdecimal() else None


def _attempt_url(request, spec, attempt_id):
    return subject_selection_url(
        reverse(spec.route_names["attempt"], args=[attempt_id]),
        request,
    )


def _saved_sessions_url(request, spec):
    return subject_selection_url(reverse(spec.route_names["setup"], fragment="lv-saved-title"), request)


def _writing_navigation(request, spec, task, subject_id, *, theme="", label="", frozen_title=""):
    picker = spec.route_names["picker"]
    if not subject_id:
        return studio_navigation(request, picker)
    subjects = _subjects(task, spec)
    if not theme:
        fields = ("theme__slug", "theme__display_name") if spec.number == 3 else ("category", "category_label")
        category = subjects.filter(pk=subject_id).values_list(*fields).first()
        if not category:
            return studio_navigation(request, picker)
        theme, label = category
    if spec.number == 3:
        themes = prompt_themes(subjects)
        publications = subjects.order_by("number", "pk").values_list("pk", "text", "response_id")
        canonical = {}
    else:
        # Writing publications are numbered continuously in catalogue order.
        themes = subjects.values("category", "category_label").annotate(
            first_order=Min("order"), first_pk=Min("pk"),
        ).order_by("first_order", "first_pk").values_list("category", "category_label")
        publications = subjects.order_by("order", "pk").values_list("pk", "prompt", "slug")
        canonical = content_module.ee_writing_canonical_slug_by_slug(spec.number)
    setup_url = reverse(spec.route_names["setup"])

    def writing_subjects(slug):
        rows = publications.filter(theme__slug=slug) if spec.number == 3 else publications.filter(category=slug)
        if slug != theme:
            rows = rows[:1]
        for pk, text, group in rows:
            title = frozen_title if pk == subject_id and frozen_title else text
            yield pk, canonical.get(group, group), display_writing_prompt(title), f"{setup_url}?sujet_id={pk}"

    return studio_navigation(
        request, picker, theme=theme, label=label, selected=subject_id,
        themes=themes, subjects_for_theme=writing_subjects,
    )


def _session_steps(minutes):
    return [
        {
            "key": "reading",
            "name": "Consigne",
            "meta": "",
        },
        {
            "key": "live",
            "name": "Rédaction",
            "meta": f"{minutes} min",
        },
        {
            "key": "done",
            "name": "Bilan",
            "meta": "",
        },
    ]


def _session_context(
    spec,
    *,
    step,
    prompt="",
    minutes=None,
):
    minutes = spec.minutes if minutes is None else minutes
    steps = _session_steps(minutes)
    return {
        "simulation": spec.context,
        **spec.context,
        "route_names": spec.route_names,
        "session_brand_icon": "pen-line",
        "session_brand": f"Studio écrit · {spec.task_label}",
        "session_kicker": next(item["name"] for item in steps if item["key"] == step),
        "session_step": step,
        "session_debrief_prompt": content_module.ee_tache_three_instruction(prompt) if spec.number == 3 and prompt else display_writing_prompt(prompt),
        "session_steps": steps,
        "session_section_limits": " · ".join(
            f"{minimum}–{maximum} mots" for minimum, maximum in content_module.EE_TACHE_THREE_SECTION_LIMITS
        ) if spec.number == 3 else "",
    }


@require_GET
@never_cache
@vary_on_headers("X-Requested-With")
def subject_picker(request, spec):
    task = task_for(spec)
    subjects = _subjects(task, spec)
    comparison = spec.number == 3
    subject_field = "prompt_id" if comparison else "sujet_id"
    attempts = {
        row[subject_field]: row
        for row in WritingSimulationAttempt.objects.filter(user=request.user, task=task)
        .values(subject_field)
        .annotate(count=Count("pk"), latest=Max("started_at"))
    }
    if comparison:
        sources = catalogue.ee_tache_three_sources_by_key()
        publications = subjects.order_by("theme__name", "number", "pk").values_list(
            "pk", "text", "theme__slug", "theme__display_name", "content_key", "response_id",
        )

        def comparison_subjects():
            for pk, title, theme, label, content_key, group in publications.iterator():
                month, source = sources[content_key]
                edition = f"{month.name} {month.year}" if month.year == 2026 else month.name
                yield PickerSubject(pk, title, theme, label, f"{label} · {edition} · {source.combinaison}", group)

        entries = comparison_subjects()
    else:
        canonical_slugs = content_module.ee_writing_canonical_slug_by_slug(spec.number)
        publications = list(subjects.order_by("category_label", "order", "pk").values_list(
            "pk", "prompt", "category", "category_label", "slug",
        ))
        ids_by_slug = {slug: pk for pk, _, _, _, slug in publications}
        entries = (
            PickerSubject(
                pk, display_writing_prompt(title), theme, label,
                f"{label} · Série 2026" if spec.number == 2 and slug.startswith("2026-") else label,
                ids_by_slug.get(canonical_slugs.get(slug, slug), pk),
            )
            for pk, title, theme, label, slug in publications
        )
    setup_url = reverse(spec.route_names["setup"])
    practice = task.slug in request.access.task_slugs("ee")
    retries = subject_retry_ids(request, task, "response" if comparison else "writing-sujet") if practice else None
    context = subject_picker_context(request, entries, attempts, retry_groups=retries)
    picker_rows(context, attempts, lambda entry: {
        "row_id": f"sujet-{entry.key}", "url": f"{setup_url}?sujet_id={entry.key}", "subject_id": entry.key,
        "response_id" if comparison else "progress_sujet_id": entry.group,
    })
    page_rows = context["page"].object_list
    if practice and comparison and page_rows:
        completed = set(WrittenResponseCompletion.objects.filter(
            user=request.user, response_id__in={row["response_id"] for row in page_rows},
        ).values_list("response_id", flat=True))
        for row in page_rows:
            row["explicitly_completed"] = row["response_id"] in completed
    elif practice and page_rows:
        visible = subjects.only("prompt", "slug").in_bulk([row["subject_id"] for row in page_rows])
        for row in page_rows:
            if row["subject_id"] in visible:
                row["sujet"] = visible[row["subject_id"]]
        progress = writing_sujet_progress_by_id(
            request.user, {row["progress_sujet_id"] for row in page_rows if "sujet" in row}, task_id=task.pk,
        )
        for row in page_rows:
            if "sujet" in row:
                row["progress"] = progress[row["progress_sujet_id"]]
    context["task"] = task
    context["picker"] = {
        "kicker": f"Simulation · {spec.task_label}",
        "title": "Choisir un sujet",
        "heading_id": f"ee{spec.number}-title",
        "format": spec.word_range,
        "tone": "sim-tone--ee",
        "icon": "pen-line",
        "results_id": f"ee{spec.number}-topic-results",
        "writing_progress": practice,
        "retry_markers": practice,
        "show_practice_summary": True,
        "history_url": _saved_sessions_url(request, spec) if spec.number in (2, 3) and attempts else "",
    }
    return render_subject_picker(request, context)


def _setup_context(request, spec, task):
    selected_sujet_id = request.GET.get("sujet_id", "")
    selected_sujet = None
    category = {}
    prompt, documents = "", ()
    subject_field = "prompt_id" if spec.number == 3 else "sujet_id"
    attempts = WritingSimulationAttempt.objects.filter(user=request.user, task=task)
    if selected_sujet_id:
        selected_id = _subject_id(selected_sujet_id)
        subjects = _subjects(task, spec)
        if spec.number == 3:
            subjects = subjects.select_related("theme").only("text", "content_key", "theme__slug", "theme__display_name")
        else:
            subjects = subjects.only("prompt", "category", "category_label")
        selected_sujet = subjects.filter(pk=selected_id).first()
        if spec.number in (2, 3) and selected_sujet is None:
            if selected_id and attempts.filter(**{subject_field: selected_id}).exists():
                return None
            raise Http404
        if selected_sujet:
            category = (
                {"theme": selected_sujet.theme.slug, "label": selected_sujet.theme.display_name}
                if spec.number == 3 else {"theme": selected_sujet.category, "label": selected_sujet.category_label}
            )
            if spec.number == 3:
                _, source = catalogue.ee_tache_three_sources_by_key()[selected_sujet.content_key]
                prompt, documents = selected_sujet.text, (source.document1, source.document2)
            else:
                prompt = selected_sujet.prompt
    if selected_sujet:
        attempts = attempts.filter(**{subject_field: selected_sujet.pk})
    elif spec.number == 3:
        attempts = attempts.annotate(saved_prompt=F("snapshot__prompt"))
    attempts = (
        attempts.only("status", "started_at", "evaluation_status")
        .annotate(has_saved_report=Q(evaluation__reports__has_any_keys=list(_WRITING_LABELS)))
        .order_by("-started_at", "-id")
    )

    def saved_row(item):
        if item.status in {WritingSimulationAttemptStatus.ABANDONED, WritingSimulationAttemptStatus.ACTIVE}:
            summary = item.get_status_display()
        else:
            has_report = item.evaluation_status == WritingSimulationEvaluationStatus.READY or item.has_saved_report
            summary = "Bilan disponible" if has_report else "Sans bilan"
        return {
            "id": item.pk,
            "subject": getattr(item, "saved_prompt", ""),
            "created_at": item.started_at,
            "url": _attempt_url(request, spec, item.pk),
            "summary": summary,
        }
    delete_query = {"sujet_id": selected_sujet.pk} if selected_sujet else {}
    if "seances" in request.GET:
        delete_query["seances"] = request.GET["seances"]
    return {
        **_session_context(spec, step="reading", prompt=prompt),
        **_writing_navigation(request, spec, task, selected_sujet.pk if selected_sujet else None, **category),
        "task": task,
        "documents": documents,
        "documents_expanded": True,
        "start_disabled": spec.number == 3 and not selected_sujet and not _subjects(task, spec).exists(),
        "session_subject_label": category.get("label", ""),
        **saved_session_context(request, attempts, saved_row),
        "selected_sujet_id": selected_sujet_id,
        "start_url": subject_selection_url(reverse(spec.route_names["start"]), request),
        "delete_url": subject_selection_url(reverse(spec.route_names["delete"], query=delete_query), request),
    }


@never_cache
@require_safe
def setup(request, spec):
    task = task_for(spec)
    context = _setup_context(request, spec, task)
    if context is None:
        return redirect(_saved_sessions_url(request, spec))
    return render(request, "study/simulation/writing_simulation_setup.html", context)


@never_cache
@require_POST
@transaction.atomic
def start(request, spec):
    task = task_for(spec)
    try:
        subject_value = _single_post_value(request, "sujet_id").strip()
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))

    subjects = _subjects(task, spec)
    if subject_value:
        pk = _subject_id(subject_value)
        if pk is None:
            return HttpResponseBadRequest("Sujet invalide.")
        sujet = get_object_or_404(subjects, pk=pk)
    else:
        sujet = subjects.order_by("?").first()
        if sujet is None:
            return HttpResponseBadRequest(f"Aucun sujet {spec.task_label} n'est disponible.")

    if spec.number == 3:
        _, source = catalogue.ee_tache_three_sources_by_key()[sujet.content_key]
        identity = {"prompt": sujet}
        snapshot = {
            "prompt": sujet.text, "prompt_key": sujet.content_key,
            "category": sujet.theme.slug,
            "category_label": sujet.theme.display_name,
            "documents": [source.document1, source.document2],
        }
    else:
        identity = {"sujet": sujet}
        snapshot = {
            "prompt": sujet.prompt, "category": sujet.category,
            "category_label": sujet.category_label, "sujet_slug": sujet.slug,
        }
    now = timezone.now()
    attempt = WritingSimulationAttempt.objects.create(
        user=request.user,
        task=task,
        **identity,
        snapshot={
            **snapshot,
            "word_min": spec.word_min,
            "word_max": spec.word_max,
            "simulation_minutes": spec.minutes,
        },
        started_at=now,
        deadline_at=now + timedelta(minutes=spec.minutes),
    )
    return redirect(_attempt_url(request, spec, attempt.pk))


def _response_parts(attempt, spec):
    word_min, word_max = _attempt_limits(attempt, spec)
    if spec.number == 3:
        labels = ("Synthèse neutre", "Point de vue argumenté")
        placeholders = (spec.response_placeholder, "Présentez et justifiez votre point de vue…")
        fields = ("body", "position_body")
        limits = content_module.EE_TACHE_THREE_SECTION_LIMITS
    else:
        labels, placeholders, fields = (spec.response_label,), (spec.response_placeholder,), ("body",)
        limits = ((word_min, word_max),)
    parts = [
        {
            "field": field, "id": "writing-body" if field == "body" else "writing-position",
            "label": label, "placeholder": placeholder, "text": getattr(attempt, field),
            "min": minimum, "max": maximum, "count": _ee_word_count(getattr(attempt, field)),
        }
        for field, label, placeholder, (minimum, maximum) in zip(fields, labels, placeholders, limits)
    ]
    if spec.number == 3:
        parts.insert(0, {
            "field": "title", "id": "writing-title", "label": "Titre", "optional": True,
            "text": attempt.title, "count": _ee_word_count(attempt.title),
        })
    return parts


def _draft_fields(request, spec):
    body = _single_post_value(request, "body")
    fields = {"body": body}
    if spec.number == 3:
        if "title" in request.POST:
            fields["title"] = _single_post_value(request, "title").strip()
        fields["position_body"] = _single_post_value(request, "position_body")
    return fields


def _draft_revision(attempt):
    fields = [attempt.body, attempt.position_body]
    if attempt.title:
        fields.append(attempt.title)
    text = json.dumps(fields, ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()


def _apply_draft(attempt, draft, submitted_revision):
    revision = _draft_revision(attempt)
    conflict = submitted_revision != revision and any(getattr(attempt, field) != value for field, value in draft.items())
    for field, value in draft.items():
        setattr(attempt, field, value)
    return revision, conflict


def _draft_too_long(attempt):
    return len(attempt.title) + len(attempt.body) + len(attempt.position_body) > MAX_BODY_LENGTH


def _has_response(attempt):
    return bool(attempt.body.strip() or attempt.position_body.strip())


def _word_count(attempt):
    return _ee_word_count(attempt.title) + _ee_word_count(attempt.body) + _ee_word_count(attempt.position_body)


def _attempt_navigation(request, attempt, spec):
    theme = attempt.snapshot.get("category", "")
    label = attempt.snapshot.get("category_label", "")
    if spec.number == 2:
        source = catalogue.ee_writing_sources_by_slug(2).get(attempt.snapshot.get("sujet_slug"))
        if source is not None:
            theme, label = source.category, source.category_label
    return {
        **_writing_navigation(
            request, spec, attempt.task, attempt.prompt_id if spec.number == 3 else attempt.sujet_id,
            theme=theme, label=label, frozen_title=attempt.snapshot.get("prompt", ""),
        ),
        "session_subject_label": label,
    }


def _attempt_context(request, attempt, spec, *, error="", now=None, revision=None, draft_conflict=False):
    now = now or timezone.now()
    remaining = math.ceil((attempt.deadline_at - now).total_seconds())
    minutes, seconds = divmod(max(0, remaining), 60)
    word_min, word_max = _attempt_limits(attempt, spec)
    provider, link_id = _automatic_evaluation_for(request, spec)
    context = _session_context(
        spec,
        step="live",
        prompt=attempt.snapshot.get("prompt", ""),
        minutes=attempt.snapshot.get("simulation_minutes", spec.minutes),
    )
    context.update(
        {
            **_attempt_navigation(request, attempt, spec),
            "attempt": attempt,
            "task": attempt.task,
            "remaining_seconds": remaining,
            "remaining_minutes": minutes,
            "remaining_second_remainder": seconds,
            "word_count": _word_count(attempt),
            "response_parts": _response_parts(attempt, spec),
            "documents": attempt.snapshot.get("documents", ()),
            "documents_expanded": True,
            "word_min": word_min,
            "word_max": word_max,
            "max_body_length": MAX_BODY_LENGTH,
            "error": error,
            "draft_revision": _draft_revision(attempt) if revision is None else revision,
            "draft_conflict": draft_conflict,
            "timer_url": subject_selection_url(reverse(spec.route_names["timer"], args=[attempt.pk]), request),
            "auto_evaluation": provider,
            "auto_evaluation_label": _EVALUATION_SEND_LABELS.get(provider, ""),
            "auto_evaluation_link_id": str(link_id) if link_id is not None else "",
        }
    )
    return context


@never_cache
@require_POST
@transaction.atomic
def update_timer(request, spec, attempt_id):
    try:
        minutes = int(_single_post_value(request, "timer_minutes"))
        seconds = int(_single_post_value(request, "timer_seconds"))
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Durée invalide.")
    if not 0 <= minutes <= 1440 or not 0 <= seconds <= 59:
        return HttpResponseBadRequest("Durée invalide.")
    try:
        draft = _draft_fields(request, spec) if {"title", "body", "position_body"} & request.POST.keys() else {}
        submitted_revision = _single_post_value(request, "draft_revision") if draft else ""
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))

    attempt = get_object_or_404(
        _owned_attempts(request, spec).select_for_update(of=("self",)).select_related("task__part"),
        pk=attempt_id,
    )
    now = timezone.now()
    if attempt.status != WritingSimulationAttemptStatus.ACTIVE:
        return _finished_attempt_response(request, attempt, spec, draft)
    fields = list(draft)
    if draft:
        revision, conflict = _apply_draft(attempt, draft, submitted_revision)
        if _draft_too_long(attempt):
            return HttpResponseBadRequest("Votre réponse est trop longue pour être enregistrée.")
        if conflict:
            return _render_draft_conflict(request, attempt, spec, revision)
        attempt.last_saved_at = now
        fields.append("last_saved_at")
    attempt.deadline_at = now + timedelta(minutes=minutes, seconds=seconds)
    fields.append("deadline_at")
    attempt.save(update_fields=fields)
    return redirect(_attempt_url(request, spec, attempt.pk))


def _render_draft_conflict(request, attempt, spec, revision):
    return render(request, "study/simulation/writing_simulation_attempt.html", _attempt_context(
        request, attempt, spec, error=_DRAFT_CONFLICT, revision=revision, draft_conflict=True,
    ), status=409)


def _finished_attempt_response(request, attempt, spec, draft):
    if not any(getattr(attempt, field) != value for field, value in draft.items()):
        return redirect(_attempt_url(request, spec, attempt.pk))
    if sum(map(len, draft.values())) > MAX_BODY_LENGTH:
        return HttpResponseBadRequest("Votre réponse est trop longue pour être enregistrée.")
    context = _result_context(request, attempt, spec)
    if context["session_saved"]:
        context.update(session_saved=False, session_notice="Une réponse est déjà enregistrée pour cette séance.")
    context["unsaved_parts"] = [
        {**part, "text": draft[part["field"]]} for part in _response_parts(attempt, spec)
        if part["field"] in draft and (not part.get("optional") or draft[part["field"]])
    ]
    return render(request, "study/simulation/writing_simulation_result.html", context, status=409)


def _result_subject_markers(request, attempt, spec):
    subject_id = attempt.prompt_id if spec.number == 3 else attempt.sujet_id
    if not subject_id:
        return None
    subjects = _subjects(attempt.task, spec)
    if spec.number == 3:
        return subjects.filter(pk=subject_id).annotate(
            explicitly_completed=Exists(WrittenResponseCompletion.objects.filter(
                user=request.user, response_id=OuterRef("response_id"),
            )),
        ).values("response_id", "explicitly_completed").first()
    key = subjects.filter(pk=subject_id).values_list("slug", flat=True).first()
    if key is None:
        return None
    slug = content_module.ee_writing_canonical_slug_by_slug(spec.number).get(key, key)
    canonical = subjects.filter(slug=slug).only("id").annotate(
        explicitly_completed=Exists(WritingSujetCompletion.objects.filter(user=request.user, sujet_id=OuterRef("pk"))),
    ).first()
    return {"sujet_id": canonical.pk, "completion_sujet": canonical} if canonical else None


def _result_context(request, attempt, spec):
    word_min, word_max = _attempt_limits(attempt, spec)
    copilot_connected = bool(github_copilot.active_link_id(request))
    configured = _writing_providers(spec, copilot_connected=copilot_connected)
    providers, provider = _evaluation_options(attempt, spec, configured=configured)
    providers = tuple(copilot_runtime.MODELS) if copilot_connected else tuple(key for key in providers if key != "gemini")
    force_model_picker = len(providers) == 1 and provider not in providers
    practice = attempt.task.slug in request.access.task_slugs("ee")
    markers = _result_subject_markers(request, attempt, spec) if practice else None
    subject_url = ""
    if practice and attempt.sujet_id and (spec.number != 2 or markers):
        subject_url = reverse("study:writing_sujet_detail", args=["ee", attempt.task.slug, attempt.sujet_id])
    elif attempt.prompt_id and markers:
        subject_url = reverse("study:response_detail", args=["ee", attempt.task.slug, attempt.prompt_id])
    prompt = attempt.snapshot.get("prompt", "")
    context = _session_context(
        spec,
        step="done",
        prompt=prompt,
        minutes=attempt.snapshot.get("simulation_minutes", spec.minutes),
    )
    submitted = attempt.status == WritingSimulationAttemptStatus.SUBMITTED
    can_assess = submitted and _has_response(attempt)
    can_load_evaluation = bool(configured) or attempt.evaluation_status in (
        WritingSimulationEvaluationStatus.PROCESSING,
        WritingSimulationEvaluationStatus.READY,
        WritingSimulationEvaluationStatus.UNAVAILABLE,
    ) or bool(_evaluation_reports(attempt))
    response_parts = [part for part in _response_parts(attempt, spec) if not part.get("optional") or part["text"]]
    context.update({
        **_attempt_navigation(request, attempt, spec),
        "attempt": attempt,
        "task": attempt.task,
        "session_is_debrief": True,
        "session_markers": markers,
        "session_marker_label": prompt if spec.number == 3 else context["session_debrief_prompt"],
        "session_saved": submitted,
        "session_notice": "Cette session a été abandonnée et reste privée dans votre historique."
        if attempt.status == WritingSimulationAttemptStatus.ABANDONED else "",
        "word_min": word_min,
        "word_max": word_max,
        "show_evaluation": can_assess,
        "can_load_evaluation": can_load_evaluation,
        "session_title_assessment": can_assess and (bool(configured) or len(providers) > 1 or force_model_picker),
        "assessment_force_model_picker": force_model_picker,
        "evaluation_provider": provider,
        "evaluation_provider_label": _EVALUATION_SEND_LABELS[provider],
        "evaluation_providers": [(key, _WRITING_LABELS[key]) for key in providers],
        "evaluation_refresh_providers": sorted(configured) if prompt else (),
        "evaluation_refresh_inputs": "réponse, consigne et documents" if spec.number == 3 else "réponse, consigne",
        "grader_version": writing_evaluation.GRADER_VERSION,
        "assessment_form_id": "writing-evaluation-form",
        "subject_url": subject_selection_url(subject_url, request) if subject_url else "",
        "response_parts": response_parts,
        "response_copy": "\n\n".join(part["text"] for part in response_parts if part["text"].strip()),
        "max_body_length": MAX_BODY_LENGTH,
        "documents": attempt.snapshot.get("documents", ()),
    })
    if can_assess and provider in _evaluation_reports(attempt):
        context["saved_evaluation"] = _evaluation_payload(attempt, spec, provider)
    return context


def _has_legacy_ee2_limits(attempt, spec):
    return (
        spec.number == 2
        and attempt.status == WritingSimulationAttemptStatus.ACTIVE
        and attempt.snapshot.get("word_min") == 120
        and attempt.snapshot.get("word_max") == 150
    )


def _freeze_legacy_ee2_limits(attempt, spec):
    if _has_legacy_ee2_limits(attempt, spec):
        # The attempt is locked; update only the obsolete bounds before finalizing it.
        snapshot = {**attempt.snapshot, "word_min": spec.word_min, "word_max": spec.word_max}
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(snapshot=snapshot)
        attempt.snapshot = snapshot


def _attempt_limits(attempt, spec):
    if _has_legacy_ee2_limits(attempt, spec):
        return spec.word_min, spec.word_max
    snapshot = attempt.snapshot or {}
    minimum = snapshot.get("word_min", spec.word_min)
    maximum = snapshot.get("word_max", spec.word_max)
    if (
        type(minimum) is not int
        or type(maximum) is not int
        or minimum < 1
        or maximum < minimum
    ):
        return spec.word_min, spec.word_max
    return minimum, maximum


def _owned_attempts(request, spec):
    return WritingSimulationAttempt.objects.filter(
        user=request.user, task__part__slug="ee", task__slug=spec.task_slug,
    )


@never_cache
@require_POST
@csrf_protect
def delete(request, spec):
    try:
        attempt_id = UUID(_single_post_value(request, "simulation"))
    except ValueError:
        raise Http404 from None
    deleted, _ = _owned_attempts(request, spec).filter(pk=attempt_id).delete()
    if not deleted:
        raise Http404
    query = {
        key: request.GET[key] for key in ("sujet_id", "seances")
        if request.GET.get(key, "").isdecimal()
    }
    return redirect(subject_selection_url(reverse(spec.route_names["setup"], query=query), request))


@never_cache
@require_http_methods(["GET", "POST"])
def attempt(request, spec, attempt_id):
    if request.method == "GET":
        attempt = get_object_or_404(_owned_attempts(request, spec).select_related("task__part"), pk=attempt_id)
        if attempt.status != WritingSimulationAttemptStatus.ACTIVE:
            return render(
                request,
                "study/simulation/writing_simulation_result.html",
                _result_context(request, attempt, spec),
            )
        return render(
            request,
            "study/simulation/writing_simulation_attempt.html",
            _attempt_context(request, attempt, spec),
        )

    try:
        action = _single_post_value(request, "action")
        draft = _draft_fields(request, spec)
        submitted_revision = (
            "" if action == "expire" and "draft_revision" not in request.POST
            else _single_post_value(request, "draft_revision")
        )
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    if action not in {"save", "submit", "abandon", "expire"}:
        return HttpResponseBadRequest("Action invalide.")
    with transaction.atomic():
        attempt = get_object_or_404(
            _owned_attempts(request, spec).select_for_update(of=("self",)).select_related("task__part"),
            pk=attempt_id,
        )
        if attempt.status != WritingSimulationAttemptStatus.ACTIVE:
            return _finished_attempt_response(request, attempt, spec, draft)
        # Older timers sent no revision. Accept their drafts only if they cannot overwrite a saved one.
        if action == "expire" and not submitted_revision and not (attempt.title or attempt.body or attempt.position_body):
            submitted_revision = _draft_revision(attempt)
        revision, conflict = _apply_draft(attempt, draft, submitted_revision)
        if conflict:
            return _render_draft_conflict(request, attempt, spec, revision)
        if _draft_too_long(attempt):
            return render(
                request,
                "study/simulation/writing_simulation_attempt.html",
                _attempt_context(
                    request,
                    attempt,
                    spec,
                    error="Votre réponse est trop longue pour être enregistrée.",
                    revision=revision,
                ),
                status=400,
            )

        now = timezone.now()
        attempt.last_saved_at = now
        fields = [*draft, "last_saved_at"]
        if action in {"save", "expire"}:
            attempt.save(update_fields=fields)
            messages.success(request, "Brouillon enregistré.")
            return redirect(_attempt_url(request, spec, attempt.pk))

        if action == "abandon":
            _freeze_legacy_ee2_limits(attempt, spec)
            attempt.status = WritingSimulationAttemptStatus.ABANDONED
            attempt.submitted_at = now
            attempt.word_count = _word_count(attempt)
            attempt.save(update_fields=[*fields, *_FINISHED_FIELDS])
            return redirect(_attempt_url(request, spec, attempt.pk))

        error = ""
        if spec.number != 3 and not attempt.body.strip():
            error = f"Rédigez {spec.response_label.lower()} avant de le remettre."
        else:
            for part in _response_parts(attempt, spec):
                if not part.get("optional") and not part["min"] <= part["count"] <= part["max"]:
                    error = f"{part['label']} doit compter entre {part['min']} et {part['max']} mots."
                    break
        word_count = _word_count(attempt)
        if spec.number == 3 and not error:
            minimum, maximum = _attempt_limits(attempt, spec)
            if not minimum <= word_count <= maximum:
                error = f"Votre production doit compter entre {minimum} et {maximum} mots, titre compris."
        if not error:
            _freeze_legacy_ee2_limits(attempt, spec)
            attempt.status = WritingSimulationAttemptStatus.SUBMITTED
            attempt.submitted_at = now
            attempt.word_count = word_count
            fields.extend(_FINISHED_FIELDS)
            provider, link_id = _automatic_evaluation_for(request, spec)
            if (
                provider and request.POST.getlist("evaluation_consent") == [provider]
                and request.POST.getlist("evaluation_link") == ([str(link_id)] if link_id is not None else [])
            ):
                _queue_evaluation(
                    attempt, provider, now, update_fields=fields, copilot_link_id=link_id,
                )
            else:
                attempt.save(update_fields=fields)
            return redirect(_attempt_url(request, spec, attempt.pk))

        return render(
            request,
            "study/simulation/writing_simulation_attempt.html",
            _attempt_context(request, attempt, spec, error=error, now=now, revision=revision),
            status=400,
        )


def _evaluation_reports(attempt):
    if "reports" in attempt.evaluation:
        return attempt.evaluation["reports"]
    # All writing reports saved before the model picker used Groq.
    return {"groq": attempt.evaluation} if attempt.evaluation_status == WritingSimulationEvaluationStatus.READY else {}


def _evaluation_job_provider(attempt):
    provider = attempt.evaluation.get("provider", "groq")
    if provider in _WRITING_LABELS and attempt.evaluation_status in (
        WritingSimulationEvaluationStatus.PROCESSING, WritingSimulationEvaluationStatus.UNAVAILABLE,
    ):
        return provider


def _evaluation_options(attempt, spec, *, configured):
    reports = _evaluation_reports(attempt)
    available = configured | reports.keys()
    providers = tuple(key for key in _WRITING_LABELS if key in available)
    last_provider = attempt.evaluation.get("provider")
    # A previous job's status remains readable even when its model can't be selected.
    if job_provider := _evaluation_job_provider(attempt):
        return providers, job_provider
    if last_provider in copilot_runtime.MODELS and last_provider in reports:
        return providers, last_provider
    if "groq" in reports:
        return providers, "groq"
    if reports:
        return providers, last_provider if last_provider in reports else next(iter(reports))
    return providers, _auto_evaluation_provider(spec, configured=configured) or writing_evaluation.provider_for(spec.number)


def _writing_providers(spec, *, copilot_connected=False):
    if copilot_connected:
        return set(copilot_runtime.MODELS)
    configured = available_providers()
    if spec.number != 1:
        return configured & {"groq"}
    if writing_evaluation.provider_for(1) != "gemini":
        configured.discard("gemini")
    return configured


def _auto_evaluation_provider(spec, *, configured=None):
    if configured is None:
        configured = _writing_providers(spec)
    preferred = writing_evaluation.provider_for(spec.number)
    return next((provider for provider in (copilot_runtime.DEFAULT, preferred, "groq", "cloudflare")
                 if provider in configured), "")


def _automatic_evaluation_for(request, spec):
    link_id = github_copilot.active_link_id(request)
    if link_id is not None:
        return copilot_runtime.DEFAULT, link_id
    return _auto_evaluation_provider(spec), None


def _evaluation_in_progress(attempt, now):
    if attempt.evaluation_status != WritingSimulationEvaluationStatus.PROCESSING:
        return False
    started = attempt.evaluation_started_at or attempt.evaluation_queued_at
    return (
        started is not None and now - started < EVALUATION_STALE_AFTER
        and (attempt.evaluation_lease_until is None or attempt.evaluation_lease_until > now)
    )


def _report_with_proposal(attempt, spec, provider):
    report = _evaluation_reports(attempt).get(provider)
    if (
        report and report.get("corrections") and "proposalFromCorrections" not in report
        and not (report.get("improvedResponse") or report.get("improvedParts"))
    ):
        fields = {"title", "body", "position_body"} if spec.number == 3 else {"body"}
        deferred = fields & attempt.get_deferred_fields()
        if deferred:
            try:
                attempt.refresh_from_db(fields=deferred)
            except WritingSimulationAttempt.DoesNotExist as exc:
                raise Http404 from exc
        proposal = writing_evaluation.proposal_from_corrections(
            report["corrections"], attempt.body,
            title=attempt.title if spec.number == 3 else "",
            position=attempt.position_body if spec.number == 3 else None,
        )
        report = {**report, **proposal}
    return report


def _proposal_edit_payload(edit):
    return {
        **edit,
        "renderedParts": [
            render_markdown_prose(part, pasted_pipe_tables=True) for part in edit["parts"]
        ],
    }


def _evaluation_payload(attempt, spec, provider):
    status = attempt.evaluation_status
    report = _report_with_proposal(attempt, spec, provider)
    if provider != _evaluation_job_provider(attempt):
        status = (WritingSimulationEvaluationStatus.READY if report is not None
                  else WritingSimulationEvaluationStatus.NOT_REQUESTED)
    stale = (
        status == WritingSimulationEvaluationStatus.PROCESSING
        and not _evaluation_in_progress(attempt, timezone.now())
    )
    payload = {
        "status": (
            WritingSimulationEvaluationStatus.UNAVAILABLE
            if stale
            else status
        ),
        "report": report,
        "error": (
            "Le bilan précédent n’a pas abouti. Vous pouvez relancer l’évaluation."
            if stale
            else attempt.evaluation_error
            if status == WritingSimulationEvaluationStatus.UNAVAILABLE
            else ""
        ),
        "retryable": stale
        or status == WritingSimulationEvaluationStatus.UNAVAILABLE,
    }
    if report and (edit := attempt.proposal_edits.get(provider)):
        payload["proposalEdit"] = _proposal_edit_payload(edit)
    if payload["status"] == WritingSimulationEvaluationStatus.PROCESSING and attempt.evaluation_queued_at:
        payload["queued"] = True
    return payload


@dataclass(frozen=True)
class WritingClaim:
    attempt_id: UUID
    started_at: datetime
    spec: WritingSimulationSpec
    provider: str
    copilot_link_id: int | None
    queued_at: datetime

    def run(self):
        run_evaluation(
            self.attempt_id, self.started_at, self.spec, self.provider,
            copilot_link_id=self.copilot_link_id, queued_at=self.queued_at,
        )

    def expire(self):
        # Even a heartbeat that read the clock just before shutdown cannot revive this claim.
        WritingSimulationAttempt.objects.filter(
            pk=self.attempt_id, evaluation_started_at=self.started_at, evaluation__provider=self.provider,
            evaluation_status=WritingSimulationEvaluationStatus.PROCESSING,
        ).update(evaluation_lease_until=self.started_at)


def _claim_evaluation(*, copilot):
    linked = Q(evaluation__provider__in=copilot_runtime.MODELS)
    queued = WritingSimulationAttempt.objects.filter(
        linked if copilot else ~linked,
        evaluation_status=WritingSimulationEvaluationStatus.PROCESSING, evaluation_queued_at__isnull=False,
        evaluation_started_at__isnull=True,
    )
    while True:
        with transaction.atomic():
            job = queued.select_for_update(of=("self",)).order_by("evaluation_queued_at", "pk").values(
                "pk", "status", "task__slug", "task__available", "task__part__slug", "task__part__available",
                "user__is_active", "evaluation__provider",
                "evaluation_queued_at", "evaluation_copilot_link_id",
            ).first()
            if job is None:
                return None, None
            now = timezone.now()
            provider, link_id = job["evaluation__provider"], job["evaluation_copilot_link_id"]
            spec = next((item for item in SPECS.values() if item.task_slug == job["task__slug"]), None)
            # Only a never-started request can be recovered. Expiring a running
            # lease must never cause another automatic charge.
            claim = queued.filter(pk=job["pk"], evaluation_queued_at=job["evaluation_queued_at"])
            if (
                now - job["evaluation_queued_at"] >= EVALUATION_STALE_AFTER
                or not job["user__is_active"] or job["status"] != WritingSimulationAttemptStatus.SUBMITTED
                or job["task__part__slug"] != "ee" or not job["task__available"] or not job["task__part__available"]
                or spec is None or provider not in _writing_providers(spec, copilot_connected=link_id is not None)
            ):
                claim.update(
                    evaluation_queued_at=None, evaluation_copilot_link_id=None,
                    evaluation_status=WritingSimulationEvaluationStatus.UNAVAILABLE,
                    evaluation_error="Le bilan n’a pas pu démarrer. Votre réponse reste disponible.",
                )
                continue
            if claim.update(
                evaluation_queued_at=None, evaluation_copilot_link_id=None,
                evaluation_started_at=now, evaluation_lease_until=now + EVALUATION_LEASE,
            ):
                return WritingClaim(job["pk"], now, spec, provider, link_id, job["evaluation_queued_at"]), None


evaluations = JobQueue("writing", _claim_evaluation, WritingClaim.run, WritingClaim.expire)


def _renew_evaluation_lease(claim, finished):
    try:
        while not finished.wait(_EVALUATION_HEARTBEAT_SECONDS):
            now = timezone.now()
            if now - claim["evaluation_started_at"] >= EVALUATION_STALE_AFTER:
                break
            try:
                if not WritingSimulationAttempt.objects.filter(**claim, evaluation_lease_until__gt=now).update(
                    evaluation_lease_until=now + EVALUATION_LEASE,
                ):
                    break
            except (DatabaseError, InterfaceError) as exc:
                logger.warning("Writing evaluation heartbeat failed attempt=%s error_type=%s", claim["pk"], type(exc).__name__)
                connections.close_all()
    finally:
        connections.close_all()


@transaction.atomic
def _save_evaluation(claim, status, error, report):
    attempts = WritingSimulationAttempt.objects.filter(**claim)
    fields = {}
    provider = claim.get("evaluation__provider")
    if not provider:
        fields["evaluation"] = report
    elif status == WritingSimulationEvaluationStatus.READY:
        current = attempts.select_for_update().values_list("evaluation", flat=True).first()
        if current is None:
            return "not_saved"
        previous = current["reports"].get(provider)
        if previous is not None and not is_older_report(previous, report.get("graderVersion")):
            status, error = WritingSimulationEvaluationStatus.UNAVAILABLE, REFRESH_FAILED
        else:
            current["reports"][provider] = report
            fields["evaluation"] = current
    # Updating only grading metadata avoids reloading every deferred immutable
    # answer field in WritingSimulationAttempt.save().
    saved = attempts.update(
        evaluation_status=status, evaluation_lease_until=None, evaluation_error=error,
        evaluated_at=timezone.now(), **fields,
    )
    return status if saved else "not_saved"


@sensitive_variables()
def run_evaluation(attempt_id, started_at, spec, provider=None, *, copilot_link_id=None, queued_at=None):
    worker_started = time.perf_counter()
    queue_ms = max(0, int((timezone.now() - (queued_at or started_at)).total_seconds() * 1000))
    claim = {
        "pk": attempt_id,
        "evaluation_status": WritingSimulationEvaluationStatus.PROCESSING,
        "evaluation_started_at": started_at,
    }
    if provider:
        claim["evaluation__provider"] = provider
    finished = threading.Event()
    timings = {}
    log_context = None
    persisted_status = "not_saved"
    try:
        with timed_phase(timings, "load"):
            attempt = (
                WritingSimulationAttempt.objects.filter(**claim)
                .only(
                    "snapshot", "title", "body", "position_body", "word_count", "user_id",
                    "evaluation_status", "evaluation_started_at", "evaluation_lease_until",
                )
                .first()
            )
        if attempt is None or not _evaluation_in_progress(attempt, timezone.now()):
            return
        provider_name = provider or writing_evaluation.provider_for(spec.number)
        if provider_name not in _WRITING_LABELS:
            provider_name = "unknown"
        log_context = f"task=ee{spec.number} provider={provider_name} attempt={attempt.pk}"
        logger.info("writing evaluation started %s", log_context)
        started = time.monotonic()
        try:
            if attempt.evaluation_lease_until is not None:
                threading.Thread(target=_renew_evaluation_lease, args=(claim, finished), daemon=True).start()
            word_min, word_max = _attempt_limits(attempt, spec)
            with timed_phase(timings, "grading"):
                options = {}
                if spec.number == 3 and attempt.title:
                    options["title"] = attempt.title
                if provider in copilot_runtime.MODELS:
                    options["request_report"] = copilot_runtime.linked_report_transport(
                        attempt.user_id, provider, copilot_link_id, timings=timings,
                    )
                # Grading uses the loaded snapshot and can wait minutes on the provider.
                connections.close_all()
                report = writing_evaluation.score(
                    task_number=spec.number,
                    subject=attempt.snapshot.get("prompt", ""),
                    response=attempt.body,
                    word_count=attempt.word_count or _word_count(attempt),
                    word_min=word_min,
                    word_max=word_max,
                    timings=timings,
                    **({"provider": provider} if provider else {}),
                    **options,
                    **(
                        {"position": attempt.position_body, "documents": attempt.snapshot.get("documents", ())}
                        if spec.number == 3 else {}
                    ),
                )
        except EvaluationError as exc:
            status = WritingSimulationEvaluationStatus.UNAVAILABLE
            error = str(exc)
            report = {}
            if isinstance(exc, writing_evaluation.UnverifiedReport):
                logger.warning(
                    "writing evaluation rejected %s field=%s reason=%s passages=%d elapsed_ms=%d",
                    log_context, exc.field, exc.reason,
                    exc.passage_count, (time.monotonic() - started) * 1000,
                )
            else:
                logger.warning(
                    "writing evaluation failed %s error_status=%d elapsed_ms=%d",
                    log_context, exc.status, (time.monotonic() - started) * 1000,
                )
        except Exception as exc:
            logger.error(
                "writing evaluation worker failed %s error_type=%s elapsed_ms=%d",
                log_context, type(exc).__name__, (time.monotonic() - started) * 1000,
            )
            status = WritingSimulationEvaluationStatus.UNAVAILABLE
            error = "Le bilan est temporairement indisponible. Votre réponse reste disponible."
            report = {}
        else:
            status = WritingSimulationEvaluationStatus.READY
            error = ""
        with timed_phase(timings, "save"):
            persisted_status = save_result(_save_evaluation, claim, status, error, report)
    finally:
        finished.set()
        connections.close_all()
        if log_context:
            logger.info(
                "writing evaluation %s %s elapsed_ms=%d queue_ms=%d phases_ms=%s",
                persisted_status, log_context, (time.perf_counter() - worker_started) * 1000,
                queue_ms, timings,
            )


def _valid_evaluation_provider(spec, provider):
    return isinstance(provider, str) and (
        provider in _WRITING_LABELS if spec.number == 1 else provider == "groq" or provider in copilot_runtime.MODELS
    )


@sensitive_variables()
def _save_proposal_edit(request, spec, attempts, attempt_id):
    invalid = "Le texte de la proposition est invalide."
    try:
        data = json.loads(request.body) if request.content_type == "application/json" else None
        if not isinstance(data, dict) or data.keys() != {"provider", "parts"}:
            raise ValueError
        provider, parts = data["provider"], data["parts"]
        if not _valid_evaluation_provider(spec, provider):
            raise ValueError
        if (
            not isinstance(parts, list) or len(parts) not in ((2, 3) if spec.number == 3 else (1,))
            or any(not isinstance(part, str) or not part.strip() or "\0" in part for part in parts)
        ):
            raise ValueError
        for part in parts:
            part.encode("utf-8")
    except ValueError:
        return JsonResponse({"error": invalid}, status=400)
    if sum(map(len, parts)) > MAX_BODY_LENGTH:
        return JsonResponse({"error": "La proposition est trop longue pour être enregistrée."}, status=400)

    with transaction.atomic():
        attempt = get_object_or_404(attempts.select_for_update(of=("self",)).only(*_EVALUATION_FIELDS, "title"), pk=attempt_id)
        if spec.number == 3 and len(parts) != (3 if attempt.title else 2):
            return JsonResponse({"error": invalid}, status=400)
        report = (
            _report_with_proposal(attempt, spec, provider)
            if attempt.status == WritingSimulationAttemptStatus.SUBMITTED else None
        )
        proposal_field = "improvedParts" if spec.number == 3 else "improvedResponse"
        if not report or not (attempt.proposal_edits.get(provider) or report.get(proposal_field)):
            return JsonResponse({"error": "Aucune proposition à modifier pour ce modèle."}, status=409)
        edit = {"parts": parts, "wordCount": sum(map(_ee_word_count, parts))}
        attempt.proposal_edits[provider] = edit
        attempts.filter(pk=attempt.pk).update(proposal_edits=attempt.proposal_edits)
    return JsonResponse({"proposalEdit": _proposal_edit_payload(edit)})


@never_cache
@require_http_methods(["GET", "POST", "PATCH"])
@csrf_protect
def evaluate(request, spec, attempt_id):
    attempts = _owned_attempts(request, spec).only(*_EVALUATION_FIELDS)
    if request.method == "PATCH":
        return _save_proposal_edit(request, spec, attempts, attempt_id)
    if request.method == "GET":
        attempt = get_object_or_404(attempts, pk=attempt_id)
        if attempt.status != WritingSimulationAttemptStatus.SUBMITTED:
            return HttpResponseBadRequest("Cette réponse ne peut pas encore être évaluée.")
        provider = request.GET.get("provider")
        if provider is not None and not _valid_evaluation_provider(spec, provider):
            return JsonResponse({"error": "Modèle d’évaluation invalide."}, status=400)
        if provider is None or (
            provider != _evaluation_job_provider(attempt) and provider not in _evaluation_reports(attempt)
        ):
            configured = _writing_providers(spec, copilot_connected=bool(github_copilot.active_link_id(request)))
            providers, default = _evaluation_options(attempt, spec, configured=configured)
            if provider is None:
                provider = default
            elif provider != default and provider not in providers:
                return JsonResponse({"error": "Modèle d’évaluation invalide."}, status=400)
        if attempt.evaluation_queued_at and provider == _evaluation_job_provider(attempt):
            transaction.on_commit(lambda: evaluations.wake(provider), robust=True)
        return evaluation_json(attempt, spec, provider=provider)

    if request.content_type != "application/json":
        return HttpResponseBadRequest("Un consentement explicite est requis.")
    try:
        data = json.loads(request.body or b"{}")
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Un consentement explicite est requis.")
    if (
        not isinstance(data, dict) or data.get("consent") is not True
        or data.keys() - {"consent", "provider", "refresh"}
        or ("refresh" in data and data["refresh"] is not True)
    ):
        return HttpResponseBadRequest("Un consentement explicite est requis.")
    refresh = data.get("refresh", False)

    with transaction.atomic():
        attempt = get_object_or_404(
            attempts.select_for_update(of=("self",)).only(*_EVALUATION_FIELDS, "body", "position_body"),
            pk=attempt_id,
        )
        now = timezone.now()
        if attempt.status != WritingSimulationAttemptStatus.SUBMITTED:
            return HttpResponseBadRequest("Cette réponse ne peut pas encore être évaluée.")
        if not _has_response(attempt):
            return HttpResponseBadRequest("Aucune réponse à évaluer.")
        provider = data.get("provider")
        if provider is None and spec.number != 1 and not refresh:
            provider = "groq"  # Legacy EE2 and EE3 requests did not need to name Groq.
        if not _valid_evaluation_provider(spec, provider):
            return JsonResponse({"error": "Choisissez un modèle disponible avant de lancer l’évaluation."},
                                status=409 if spec.number == 1 else 400)
        saved = _evaluation_reports(attempt).get(provider)
        if refresh and saved is None:
            return JsonResponse({"error": "Aucun bilan à actualiser pour ce modèle."}, status=409)
        if saved is not None and not (refresh and is_older_report(saved, writing_evaluation.GRADER_VERSION)):
            return evaluation_json(attempt, spec, provider=provider)
        link_id = github_copilot.active_link_id(request)
        if provider not in _writing_providers(spec, copilot_connected=bool(link_id)):
            return JsonResponse(
                {"error": "Ce modèle n’est pas disponible pour une nouvelle évaluation."},
                status=409,
            )
        if _evaluation_in_progress(attempt, now):
            if provider != _evaluation_job_provider(attempt):
                return JsonResponse({"error": "Un autre bilan est déjà en cours."}, status=409)
            return evaluation_json(attempt, spec, status=202, provider=provider)
        if refresh and not attempt.snapshot.get("prompt"):
            return JsonResponse({"error": "La consigne d’origine n’a pas été conservée."}, status=409)
        _queue_evaluation(attempt, provider, now, copilot_link_id=link_id)
        return evaluation_json(attempt, spec, status=202, provider=provider)


def _queue_evaluation(attempt, provider, now, *, update_fields=(), copilot_link_id=None):
    fields = {
        "evaluation": {"provider": provider, "reports": _evaluation_reports(attempt)},
        "evaluation_status": WritingSimulationEvaluationStatus.PROCESSING,
        "evaluation_error": "", "evaluation_queued_at": now, "evaluation_copilot_link_id": copilot_link_id,
        "evaluation_started_at": None, "evaluation_lease_until": None, "evaluated_at": None,
    }
    for key, value in fields.items():
        setattr(attempt, key, value)
    if update_fields:
        attempt.save(update_fields=[*update_fields, *fields])
    else:
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(**fields)
    transaction.on_commit(lambda: evaluations.wake(provider), robust=True)


def evaluation_json(attempt, spec, *, provider, status=200):
    return JsonResponse(_evaluation_payload(attempt, spec, provider), status=status)
