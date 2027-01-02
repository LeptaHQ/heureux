"""A learner's EO2 simulation checklist and topic-specific history."""

from dataclasses import dataclass
from functools import lru_cache

from django.core.paginator import Paginator
from django.db.models import Count, Max
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.vary import vary_on_headers

from study.catalogue import registry as catalogue
from study.catalogue.loader import tache_two_subject_content_key
from study.expression.subject_retries import subject_retry_ids
from study.models import EO2PracticeAttempt, EO2TopicStatus, Prompt
from study.navigation.routing import subject_selection_url

from .helpers import _route_task
from .simulation import PickerSubject, picker_rows, render_subject_picker, subject_picker_context


@dataclass(frozen=True)
class Topic:
    key: str
    title: str
    args: tuple
    source: str
    theme: str
    theme_slug: str

    @property
    def simulation_url(self):
        return reverse("study:eo_tache_two_live", args=self.args)


PHOTO = Topic("", "Choisir un atelier photo", (), "Sujet d’entraînement", "Loisirs, clubs & jeux", "loisirs-clubs-jeux")
PHOTO_TOKEN = "atelier-photo"


@lru_cache(maxsize=1)
def practice_topics():
    # Only publication metadata is shared; visibility and practice are read per request.
    themes, mapping = catalogue.tache_two_subject_themes(include_2026=True)
    names = {theme.slug: theme.name for theme in themes}
    topics = {}
    for month in catalogue.tache_two_subject_months(include_2026=True):
        for batch in month.batches:
            for subject in batch.subjects:
                args = (month.slug, batch.number, subject.number)
                key = tache_two_subject_content_key(*args)
                topics[key] = Topic(key, subject.title, args,
                                    f"{month.name} · Lot {batch.number} · Sujet {subject.number}",
                                    names[mapping[key]], mapping[key])
    return topics


def _task(request):
    task = _route_task("eo", "tache-2", request=request)
    if not (task.available and task.part.available):
        raise Http404
    return task


def topic_prompts(task):
    return Prompt.objects.filter(theme__task=task, theme__is_active=True,
                                 is_active=True, response__is_active=True)


def write_topic_completion(user, task, subject_key, *, done):
    keys = [subject_key]
    if subject_key:
        prompts = Prompt.objects.filter(theme__task=task, content_key__startswith="tache2:")
        group = prompts.filter(content_key=subject_key).values("response_id")
        # A signed session can finish after its publication has been removed.
        equivalents = prompts.filter(response_id__in=group).order_by("content_key").values_list("content_key", flat=True)
        keys = list(equivalents) or keys
    EO2TopicStatus.objects.bulk_create(
        [EO2TopicStatus(user=user, subject_key=key, done=done) for key in keys],
        update_conflicts=True, unique_fields=["user", "subject_key"], update_fields=["done"],
    )


def resolve_topic(request, token):
    task = _task(request)
    if token == PHOTO_TOKEN:
        return task, PHOTO
    if not token or len(token) > 18 or not token.isascii() or not token.isdecimal():
        raise Http404
    key = get_object_or_404(topic_prompts(task).only("content_key"), pk=int(token)).content_key
    topic = practice_topics().get(key)
    if not topic:
        raise Http404
    return task, topic


@require_GET
@vary_on_headers("X-Requested-With")
def picker(request):
    task = _task(request)
    publications = {
        key: (pk, response_id)
        for key, pk, response_id in topic_prompts(task).order_by().values_list("content_key", "pk", "response_id")
    }
    publications[""] = (PHOTO_TOKEN, PHOTO_TOKEN)
    done_groups = {
        publications[key][1]
        for key in EO2TopicStatus.objects.filter(user=request.user, done=True).values_list("subject_key", flat=True)
        if key in publications
    }
    practice = task.slug in request.access.task_slugs("eo")
    retries = subject_retry_ids(request, task, "response") if practice else set()
    if task.pk in subject_retry_ids(request, task, "training"):
        retries = retries | {PHOTO_TOKEN}
    attempts = {
        row["subject_key"]: row for row in EO2PracticeAttempt.objects.filter(user=request.user)
        .values("subject_key").annotate(count=Count("pk"), latest=Max("created_at"))
    }
    topics = practice_topics()
    subjects = (
        PickerSubject(topic.key, topic.title, topic.theme_slug, topic.theme, topic.source,
                      publications[topic.key][1])
        for topic in (PHOTO, *topics.values()) if topic.key in publications
    )
    context = subject_picker_context(request, subjects, attempts, done_groups=done_groups, retry_groups=retries)

    def row_for(subject):
        key = subject.key
        topic, token = (topics[key] if key else PHOTO), publications[key][0]
        return {
            "topic": topic, "token": token, "row_id": f"topic-{token}", "url": topic.simulation_url,
            "status_url": reverse("study:eo2_topic_status", args=[token]),
            "response_id": subject.group if key else None, "training": not key,
            "completion_key": subject.group, "done": subject.group in done_groups,
        }

    picker_rows(context, attempts, row_for)
    return render_subject_picker(request, {
        **context, "task": task,
        "picker": {
            "kicker": "Simulation · EO Tâche 2",
            "title": "Choisir un sujet",
            "heading_id": "eo2-title",
            "tone": "sim-tone--eo",
            "icon": "microphone",
            "topic_markers": True,
            "retry_markers": practice,
            "results_id": "eo2-topic-results",
            "show_status_summary": True,
        },
    })


@require_POST
def set_completion(request, token):
    task, topic = resolve_topic(request, token)
    background = request.headers.get("X-Requested-With") == "fetch"
    values = request.POST.getlist("value")
    if request.POST.getlist("field") != ["done"] or values not in (["0"], ["1"]):
        if background:
            return JsonResponse({"error": "Statut non reconnu."}, status=400)
        return HttpResponseBadRequest("Statut non reconnu.")
    done = values == ["1"]
    write_topic_completion(request.user, task, topic.key, done=done)
    if background:
        return JsonResponse({"field": "done", "value": done})
    # Keep only picker filters rather than accepting an arbitrary return URL.
    url = reverse("study:eo2_topic_picker")
    params = request.GET.copy()
    return redirect((url + "?" + params.urlencode() if params else url) + f"#topic-{token}")


@require_GET
def legacy_rehearsal(request, prompt_id):
    _, topic = resolve_topic(request, str(prompt_id))
    return redirect(subject_selection_url(topic.simulation_url, request))


@require_GET
def history(request, token):
    task, topic = resolve_topic(request, token)
    rows = EO2PracticeAttempt.objects.filter(user=request.user, subject_key=topic.key).order_by(
        "-created_at", "-pk").values("created_at", "vocal", "live_simulation_id")
    page = Paginator(rows, 20).get_page(request.GET.get("page"))
    url = topic.simulation_url
    for row in page:
        if row["live_simulation_id"]:
            row["simulation_url"] = f'{url}?simulation={row["live_simulation_id"]}'
    return render(request, "study/simulation/eo2_history.html", {
        "task": task, "topic": topic, "page": page,
    })
