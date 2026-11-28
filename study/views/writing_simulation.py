"""Shared timed simulation views for the three writing tasks."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.db import DatabaseError, close_old_connections, connections, transaction
from django.db.models import Count, Exists, Max, OuterRef, Q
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
from study.models import (
    Prompt,
    Task,
    WritingSimulationAttempt,
    WritingSimulationAttemptStatus,
    WritingSimulationEvaluationStatus,
    WritingSimulationRetry,
    WritingSujetCompletion,
)
from study.navigation.routing import subject_directory_filters, subject_selection_url
from study.review.progress import writing_sujet_progress_by_id
from study.simulation import copilot_runtime, writing_evaluation
from study.simulation.evaluation import (
    PROVIDER_LABELS, REFRESH_FAILED, EvaluationError, available_providers, is_older_report, timed_phase,
)
from .simulation import (
    PickerSubject,
    picker_rows,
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
_active_claims = {}
_claims_lock = threading.Lock()
_FINISHED_FIELDS = ("status", "submitted_at", "word_count")
_DRAFT_CONFLICT = (
    "Un autre onglet a enregistré un brouillon plus récent. Votre texte est affiché ci-dessous, "
    "mais n’a pas été enregistré. Rechargez le brouillon enregistré ou relisez votre texte avant de l’enregistrer à nouveau."
)
_EVALUATION_FIELDS = (
    "status", "evaluation_status", "evaluation", "evaluation_started_at", "evaluation_lease_until", "evaluation_error",
    "proposal_edits",
)
_WRITING_LABELS = {**PROVIDER_LABELS, **copilot_runtime.LABELS}
_EVALUATION_SEND_LABELS = {**_WRITING_LABELS, "groq": "Groq (Qwen 3.8 27B)"}


@dataclass(frozen=True)
class WritingSimulationSpec:
    number: int
    word_min: int
    word_max: int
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
            "retry": f"study:ee{self.number}_subject_retry",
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
        word_min=60,
        word_max=120,
        minutes_setting="EE1_SIMULATION_MINUTES",
        response_label="Votre message",
        response_placeholder="Rédigez votre message ici…",
    ),
    2: WritingSimulationSpec(
        number=2,
        word_min=120,
        word_max=150,
        minutes_setting="EE2_SIMULATION_MINUTES",
        response_label="Votre production",
        response_placeholder="Rédigez votre production ici…",
    ),
    3: WritingSimulationSpec(
        number=3,
        word_min=content_module.EE_TACHE_THREE_WORD_LIMIT[0],
        word_max=content_module.EE_TACHE_THREE_WORD_LIMIT[1],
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


def _subject_retry_group(task, spec, subject_id):
    group_field = "response__content_key" if spec.number == 3 else "slug"
    key = _subjects(task, spec).filter(pk=subject_id).values_list(group_field, flat=True).first()
    if key is None or spec.number == 3:
        return key
    return content_module.ee_writing_canonical_slug_by_slug(spec.number).get(key, key)


def _attempt_url(request, spec, attempt_id, *, saved=False):
    return subject_selection_url(
        reverse(spec.route_names["attempt"], args=[attempt_id], query={"saved": 1} if saved else None),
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
        siblings = subjects.filter(theme__slug=theme).order_by("number", "pk").values_list("pk", "text", "response_id")
        canonical = {}
    else:
        siblings = subjects.filter(category=theme).order_by("order", "pk").values_list("pk", "prompt", "slug")
        canonical = content_module.ee_writing_canonical_slug_by_slug(spec.number)
    setup_url = reverse(spec.route_names["setup"])
    return studio_navigation(
        request, picker, theme=theme, label=label, selected=subject_id,
        subjects=(
            (pk, canonical.get(group, group), frozen_title if pk == subject_id and frozen_title else text,
             f"{setup_url}?sujet_id={pk}")
            for pk, text, group in siblings
        ),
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
        "session_debrief_prompt": content_module.ee_tache_three_instruction(prompt) if spec.number == 3 and prompt else prompt,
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
            "pk", "text", "theme__slug", "theme__display_name", "content_key", "response__content_key",
        )

        def comparison_subjects():
            for pk, title, theme, label, content_key, group in publications.iterator():
                month, source = sources[content_key]
                yield PickerSubject(pk, title, theme, label, f"{label} · {month.name} · {source.combinaison}", group)

        entries = comparison_subjects()
    else:
        canonical_slugs = content_module.ee_writing_canonical_slug_by_slug(spec.number)
        publications = subjects.order_by("category_label", "order", "pk").values_list(
            "pk", "prompt", "category", "category_label", "slug",
        )
        entries = (
            PickerSubject(pk, title, theme, label, label, canonical_slugs.get(slug, slug))
            for pk, title, theme, label, slug in publications.iterator()
        )
    setup_url = reverse(spec.route_names["setup"])
    retries = set(
        WritingSimulationRetry.objects.filter(user=request.user, task=task).values_list("subject_key", flat=True)
    )
    context = subject_picker_context(request, entries, attempts, retry_groups=retries)
    picker_rows(context, attempts, lambda entry: {
        "row_id": f"sujet-{entry.key}", "url": f"{setup_url}?sujet_id={entry.key}", "subject_id": entry.key,
        "status_url": reverse(spec.route_names["retry"], args=[entry.key]), "retry": entry.group in retries,
    })
    page_rows = context["page"].object_list
    if not comparison and page_rows:
        visible = subjects.only("prompt", "slug").in_bulk([row["subject_id"] for row in page_rows])
        ids_by_slug = dict(subjects.filter(
            slug__in={canonical_slugs.get(sujet.slug) for sujet in visible.values()},
        ).values_list("slug", "pk"))
        for row in page_rows:
            sujet = visible.get(row["subject_id"])
            if sujet is None:
                continue
            row["sujet"] = sujet
            row["progress_sujet_id"] = ids_by_slug.get(canonical_slugs.get(sujet.slug), sujet.pk)
        progress = writing_sujet_progress_by_id(
            request.user, {row["progress_sujet_id"] for row in page_rows if "sujet" in row}, task_id=task.pk,
        )
        for row in page_rows:
            if "sujet" in row:
                row["progress"] = progress[row["progress_sujet_id"]]
    context["task"] = task
    context["picker"] = {
        "back_url": reverse("study:simulation_track", args=["ee"]),
        "back_label": "Expression écrite",
        "kicker": f"Simulation · {spec.task_label}",
        "title": "Choisir un sujet",
        "heading_id": f"ee{spec.number}-title",
        "format": spec.word_range,
        "tone": "sim-tone--ee",
        "icon": "pen-line",
        "results_id": f"ee{spec.number}-topic-results",
        "writing_progress": not comparison,
        "retry_markers": True,
        "show_practice_summary": True,
        "history_url": _saved_sessions_url(request, spec) if spec.number == 2 and attempts else "",
    }
    return render_subject_picker(request, context)


@require_POST
@csrf_protect
def set_subject_retry(request, spec, subject_id):
    task = task_for(spec)
    background = request.headers.get("X-Requested-With") == "fetch"
    values = request.POST.getlist("value")
    if request.POST.getlist("field") != ["retry"] or values not in (["0"], ["1"]):
        message = "Statut non reconnu."
        return JsonResponse({"error": message}, status=400) if background else HttpResponseBadRequest(message)

    key = _subject_retry_group(task, spec, subject_id)
    if key is None:
        raise Http404
    marker = {"user": request.user, "task": task, "subject_key": key}
    retry = values == ["1"]
    if retry:
        WritingSimulationRetry.objects.get_or_create(**marker)
    else:
        WritingSimulationRetry.objects.filter(**marker).delete()
    if background:
        return JsonResponse({"field": "retry", "value": retry})
    if spec.number in (2, 3) and request.GET.get("retour") == "sujets":
        return redirect(reverse(
            "study:task_browse", args=["ee", spec.task_slug],
            query=subject_directory_filters(request.GET, retry=True), fragment=f"sujet-{subject_id}",
        ))
    return redirect(reverse(spec.route_names["picker"], query=request.GET, fragment=f"sujet-{subject_id}"))


def _setup_context(request, spec, task):
    selected_sujet_id = request.GET.get("sujet_id", "")
    selected_sujet = None
    category = {}
    prompt, documents = "", ()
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
            if spec.number == 2 and selected_id and attempts.filter(sujet_id=selected_id).exists():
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
        field = "prompt_id" if spec.number == 3 else "sujet_id"
        attempts = attempts.filter(**{field: selected_sujet.pk})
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
    return [
        {
            "field": field, "id": "writing-body" if field == "body" else "writing-position",
            "label": label, "placeholder": placeholder, "text": getattr(attempt, field),
            "min": minimum, "max": maximum, "count": _ee_word_count(getattr(attempt, field)),
        }
        for field, label, placeholder, (minimum, maximum) in zip(fields, labels, placeholders, limits)
    ]


def _draft_fields(request, spec):
    body = _single_post_value(request, "body")
    fields = {"body": body}
    if spec.number == 3:
        fields["position_body"] = _single_post_value(request, "position_body")
    return fields


def _draft_revision(attempt):
    text = json.dumps([attempt.body, attempt.position_body], ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()


def _apply_draft(attempt, draft, submitted_revision):
    revision = _draft_revision(attempt)
    conflict = submitted_revision != revision and any(getattr(attempt, field) != value for field, value in draft.items())
    for field, value in draft.items():
        setattr(attempt, field, value)
    return revision, conflict


def _has_response(attempt):
    return bool(attempt.body.strip() or attempt.position_body.strip())


def _word_count(attempt):
    return _ee_word_count(attempt.body) + _ee_word_count(attempt.position_body)


def _attempt_navigation(request, attempt, spec):
    return _writing_navigation(
        request, spec, attempt.task, attempt.prompt_id if spec.number == 3 else attempt.sujet_id,
        theme=attempt.snapshot.get("category", ""), label=attempt.snapshot.get("category_label", ""),
        frozen_title=attempt.snapshot.get("prompt", ""),
    )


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
            "session_subject_label": attempt.snapshot.get("category_label", ""),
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
        draft = _draft_fields(request, spec) if "body" in request.POST or "position_body" in request.POST else {}
        submitted_revision = _single_post_value(request, "draft_revision") if draft else ""
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    if sum(map(len, draft.values())) > MAX_BODY_LENGTH:
        return HttpResponseBadRequest("Votre réponse est trop longue pour être enregistrée.")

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
        {**part, "text": draft[part["field"]]} for part in context["response_parts"] if part["field"] in draft
    ]
    return render(request, "study/simulation/writing_simulation_result.html", context, status=409)


def _result_subject_markers(request, attempt, spec):
    subject_id = attempt.prompt_id if spec.number == 3 else attempt.sujet_id
    if not subject_id:
        return None
    key = _subject_retry_group(attempt.task, spec, subject_id)
    if key is None:
        return None
    markers = {
        "retry_url": reverse(spec.route_names["retry"], args=[subject_id]),
        "retry": WritingSimulationRetry.objects.filter(
            user=request.user, task=attempt.task, subject_key=key,
        ).exists(),
    }
    if spec.number != 3:
        markers["completion_sujet"] = _subjects(attempt.task, spec).filter(slug=key).only("id").annotate(
            explicitly_completed=Exists(WritingSujetCompletion.objects.filter(user=request.user, sujet_id=OuterRef("pk"))),
        ).first()
    return markers


def _result_context(request, attempt, spec):
    word_min, word_max = _attempt_limits(attempt, spec)
    copilot_connected = bool(github_copilot.active_link_id(request))
    configured = _writing_providers(spec, copilot_connected=copilot_connected)
    providers, provider = _evaluation_options(attempt, spec, configured=configured)
    providers = tuple(copilot_runtime.MODELS) if copilot_connected else tuple(key for key in providers if key != "gemini")
    force_model_picker = len(providers) == 1 and provider not in providers
    markers = _result_subject_markers(request, attempt, spec)
    subject_url = ""
    if attempt.sujet_id and (spec.number != 2 or markers):
        subject_url = reverse("study:writing_sujet_detail", args=["ee", attempt.task.slug, attempt.sujet_id])
    elif attempt.prompt_id:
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
    response_parts = _response_parts(attempt, spec)
    context.update({
        **_attempt_navigation(request, attempt, spec),
        "attempt": attempt,
        "task": attempt.task,
        "session_is_debrief": True,
        "session_markers": markers,
        "session_subject_label": attempt.snapshot.get("category_label", ""),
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


def _attempt_limits(attempt, spec):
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
        if action == "expire" and not submitted_revision and not (attempt.body or attempt.position_body):
            submitted_revision = _draft_revision(attempt)
        revision, conflict = _apply_draft(attempt, draft, submitted_revision)
        if conflict:
            return _render_draft_conflict(request, attempt, spec, revision)
        if sum(map(len, draft.values())) > MAX_BODY_LENGTH:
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
            return redirect(_attempt_url(request, spec, attempt.pk, saved=True))

        if action == "abandon":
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
                if not part["min"] <= part["count"] <= part["max"]:
                    error = f"{part['label']} doit compter entre {part['min']} et {part['max']} mots."
                    break
        if not error:
            attempt.status = WritingSimulationAttemptStatus.SUBMITTED
            attempt.submitted_at = now
            attempt.word_count = _word_count(attempt)
            fields.extend(_FINISHED_FIELDS)
            provider, link_id = _automatic_evaluation_for(request, spec)
            if (
                provider and request.POST.getlist("evaluation_consent") == [provider]
                and request.POST.getlist("evaluation_link") == ([str(link_id)] if link_id is not None else [])
            ):
                _queue_evaluation(
                    attempt, spec, provider, now, update_fields=fields, copilot_link_id=link_id,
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
    return (
        attempt.evaluation_status == WritingSimulationEvaluationStatus.PROCESSING
        and attempt.evaluation_started_at is not None
        and now - attempt.evaluation_started_at < EVALUATION_STALE_AFTER
        and (attempt.evaluation_lease_until is None or attempt.evaluation_lease_until > now)
    )


def _evaluation_payload(attempt, spec, provider):
    status = attempt.evaluation_status
    report = _evaluation_reports(attempt).get(provider)
    if provider != _evaluation_job_provider(attempt):
        status = (WritingSimulationEvaluationStatus.READY if report is not None
                  else WritingSimulationEvaluationStatus.NOT_REQUESTED)
    stale = (
        status == WritingSimulationEvaluationStatus.PROCESSING
        and not _evaluation_in_progress(attempt, timezone.now())
    )
    if (
        report and report.get("corrections") and "proposalFromCorrections" not in report
        and not (report.get("improvedResponse") or report.get("improvedParts"))
    ):
        fields = {"body", "position_body"} if spec.number == 3 else {"body"}
        deferred = fields & attempt.get_deferred_fields()
        if deferred:
            try:
                attempt.refresh_from_db(fields=deferred)
            except WritingSimulationAttempt.DoesNotExist as exc:
                raise Http404 from exc
        proposal = writing_evaluation.proposal_from_corrections(
            report["corrections"], attempt.body,
            position=attempt.position_body if spec.number == 3 else None,
        )
        report = {**report, **proposal}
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
        payload["proposalEdit"] = edit
    return payload


def _renew_evaluation_lease(claim, finished):
    try:
        while not finished.wait(_EVALUATION_HEARTBEAT_SECONDS):
            now = timezone.now()
            if now - claim["evaluation_started_at"] >= EVALUATION_STALE_AFTER:
                break
            if not WritingSimulationAttempt.objects.filter(**claim, evaluation_lease_until__gt=now).update(
                evaluation_lease_until=now + EVALUATION_LEASE,
            ):
                break
    except DatabaseError as exc:
        logger.warning("Writing evaluation heartbeat stopped attempt=%s error_type=%s", claim["pk"], type(exc).__name__)
    finally:
        connections.close_all()


def run_evaluation(attempt_id, started_at, spec, provider=None, *, copilot_link_id=None):
    worker_started = time.perf_counter()
    queue_ms = max(0, int((timezone.now() - started_at).total_seconds() * 1000))
    claim = {
        "pk": attempt_id,
        "evaluation_status": WritingSimulationEvaluationStatus.PROCESSING,
        "evaluation_started_at": started_at,
    }
    if provider:
        claim["evaluation__provider"] = provider
    finished = threading.Event()
    with _claims_lock:
        _active_claims[finished] = claim
    timings = {}
    log_context = None
    persisted_status = "not_saved"
    try:
        with timed_phase(timings, "load"):
            close_old_connections()
            attempt = (
                WritingSimulationAttempt.objects.filter(**claim)
                .only(
                    "snapshot", "body", "position_body", "word_count", "user_id",
                    "evaluation_status", "evaluation_started_at", "evaluation_lease_until",
                )
                .first()
            )
        if attempt is None or not _evaluation_in_progress(attempt, timezone.now()):
            return
        if attempt.evaluation_lease_until is not None:
            threading.Thread(target=_renew_evaluation_lease, args=(claim, finished), daemon=True).start()
        word_min, word_max = _attempt_limits(attempt, spec)
        provider_name = provider or writing_evaluation.provider_for(spec.number)
        if provider_name not in _WRITING_LABELS:
            provider_name = "unknown"
        log_context = f"task=ee{spec.number} provider={provider_name} attempt={attempt.pk}"
        logger.info("writing evaluation started %s", log_context)
        started = time.monotonic()
        try:
            with timed_phase(timings, "grading"):
                options = {}
                if provider in copilot_runtime.MODELS:
                    options["request_report"] = copilot_runtime.linked_report_transport(
                        attempt.user_id, provider, copilot_link_id, timings=timings,
                    )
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
        with timed_phase(timings, "save"), transaction.atomic():
            current = WritingSimulationAttempt.objects.select_for_update().filter(**claim).only("evaluation").first()
            if current is None:
                return
            if provider:
                if status == WritingSimulationEvaluationStatus.READY:
                    reports = current.evaluation["reports"]
                    previous = reports.get(provider)
                    if previous is not None and not is_older_report(previous, report.get("graderVersion")):
                        status, error = WritingSimulationEvaluationStatus.UNAVAILABLE, REFRESH_FAILED
                    else:
                        reports[provider] = report
            else:
                current.evaluation = report
            current.evaluation_status = status
            current.evaluation_lease_until = None
            current.evaluation_error = error
            current.evaluated_at = timezone.now()
            current.save(
                update_fields=[
                    "evaluation_status",
                    "evaluation_lease_until",
                    "evaluation",
                    "evaluation_error",
                    "evaluated_at",
                ]
            )
        persisted_status = status
    finally:
        finished.set()
        with _claims_lock:
            _active_claims.pop(finished, None)
        close_old_connections()
        if log_context:
            logger.info(
                "writing evaluation %s %s elapsed_ms=%d queue_ms=%d phases_ms=%s",
                persisted_status, log_context, (time.perf_counter() - worker_started) * 1000,
                queue_ms, timings,
            )


def release_evaluations():
    # A stopping worker hands its reports back at once instead of after the lease.
    with _claims_lock:
        claims = list(_active_claims.items())
    if not claims:
        return
    close_old_connections()
    try:
        for finished, claim in claims:
            finished.set()
            # Expiring at the start time keeps a heartbeat that already read the clock from renewing it.
            WritingSimulationAttempt.objects.filter(**claim).update(
                evaluation_lease_until=claim["evaluation_started_at"],
            )
    except DatabaseError as exc:
        logger.warning("Writing evaluation release failed error_type=%s", type(exc).__name__)
    finally:
        connections.close_all()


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
            not isinstance(parts, list) or len(parts) != (2 if spec.number == 3 else 1)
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
        attempt = get_object_or_404(attempts.select_for_update(of=("self",)), pk=attempt_id)
        report = (
            _evaluation_payload(attempt, spec, provider)["report"]
            if attempt.status == WritingSimulationAttemptStatus.SUBMITTED else None
        )
        proposal_field = "improvedParts" if spec.number == 3 else "improvedResponse"
        if not report or not (attempt.proposal_edits.get(provider) or report.get(proposal_field)):
            return JsonResponse({"error": "Aucune proposition à modifier pour ce modèle."}, status=409)
        edit = {"parts": parts, "wordCount": sum(map(_ee_word_count, parts))}
        attempt.proposal_edits[provider] = edit
        attempts.filter(pk=attempt.pk).update(proposal_edits=attempt.proposal_edits)
    return JsonResponse({"proposalEdit": edit})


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
        _queue_evaluation(attempt, spec, provider, now, copilot_link_id=link_id)
        return evaluation_json(attempt, spec, status=202, provider=provider)


def _queue_evaluation(attempt, spec, provider, now, *, update_fields=(), copilot_link_id=None):
    attempt.evaluation = {"provider": provider, "reports": _evaluation_reports(attempt)}
    attempt.evaluation_status = WritingSimulationEvaluationStatus.PROCESSING
    attempt.evaluation_error = ""
    attempt.evaluation_started_at = now
    attempt.evaluation_lease_until = now + EVALUATION_LEASE
    attempt.evaluated_at = None
    attempt.save(update_fields=[
        *update_fields, "evaluation_status", "evaluation", "evaluation_error",
        "evaluation_started_at", "evaluation_lease_until", "evaluated_at",
    ])
    transaction.on_commit(
        lambda attempt_id=attempt.pk: threading.Thread(
            target=run_evaluation,
            args=(attempt_id, now, spec, provider),
            **({"kwargs": {"copilot_link_id": copilot_link_id}} if copilot_link_id is not None else {}),
            daemon=True,
        ).start()
    )


def evaluation_json(attempt, spec, *, provider, status=200):
    return JsonResponse(_evaluation_payload(attempt, spec, provider), status=status)
