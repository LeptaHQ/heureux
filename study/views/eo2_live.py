import json
import uuid
from dataclasses import dataclass, replace
from itertools import chain

from django.core import signing
from django.db import transaction
from django.db.models import Count, FilteredRelation, Max, Q
from django.db.models.fields.json import KT
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.views.decorators.vary import vary_on_headers

from study.audio.pins import AudioPinError
from study.catalogue import registry as catalogue
from study.catalogue.loader import tache_two_subject_content_key
from study.expression.subject_retries import subject_retry_ids
from study.models import EO2PracticeAttempt, LiveSimulation, Prompt
from study.navigation.routing import subject_selection_url
from study.simulation import copilot_runtime, live_conversation, oral_evaluation, oral_jobs
from study.simulation.evaluation import EvaluationError, is_older_report
from study.simulation.oral_evaluation import PROVIDER_LABELS
from study.simulation.oral_jobs import EO3_KEY_PREFIX
from .eo2_practice import practice_topics, topic_prompts, write_topic_completion
from .helpers import _eo3_display_groups, _route_task, tache_two_publication
from .simulation import (
    PickerSubject,
    picker_rows,
    render_subject_picker,
    saved_session_context,
    studio_navigation,
    subject_picker_context,
)


DEFAULT_CONSIGNE = (
    "Je travaille à l’accueil d’un centre culturel. Vous souhaitez participer à un atelier de photographie. "
    "Demandez-moi des renseignements pour choisir une formule qui vous convient."
)
OPINION_CONSIGNE = "Est-il préférable de découvrir une ville à pied plutôt qu’en voiture ? Pourquoi ?"
ORAL_ALTERNATE_PROVIDERS = tuple(provider for provider in PROVIDER_LABELS if provider != "groq")
ORAL_AUTOMATIC_PROVIDERS = (copilot_runtime.DEFAULT, "cloudflare", "groq")
# Each learner keeps their most recent exchanges, across subjects; older ones are deleted on save.
SAVED_SIMULATIONS = 30

@dataclass(frozen=True)
class LiveSubject:
    key: str
    title: str
    prompt: str
    detail_url: str = ""
    role: object = None
    response_id: int | None = None


def _opinion_prompts(task):
    return Prompt.objects.filter(theme__task=task, theme__is_active=True, is_active=True, response__is_active=True)


def _opinion_subjects(task):
    prompts = list(_opinion_prompts(task).select_related("theme", "family").only(
        "text", "response_id", "content_key", "theme__slug", "theme__display_name",
        "theme__order", "theme__icon", "family__name", "family__order", "family__slug", "family__content_key",
    ).order_by("number", "pk"))
    themes = _eo3_display_groups(
        {prompt.theme_id: prompt.theme for prompt in prompts}, prompts, catalogue.eo_tache_three_taxonomy(),
    )
    return [
        PickerSubject(
            prompt.pk, prompt.text, theme["slug"], theme["name"], "", prompt.response_id,
            family["slug"], family["name"], theme["icon"],
        )
        for theme in themes for family in theme["families"]
        for prompt in (row["prompt"] for row in family["subjects"])
    ]


@require_GET
@vary_on_headers("X-Requested-With")
def opinion_picker(request):
    task = _route_task("eo", "tache-3", request=request)
    if not (task.available and task.part.available):
        raise Http404
    counts = {
        row["subject_key"]: row for row in LiveSimulation.objects.filter(
            user=request.user, subject_key__startswith=EO3_KEY_PREFIX,
        ).values("subject_key").annotate(count=Count("pk"), latest=Max("created_at"))
    }

    training = PickerSubject(f"{EO3_KEY_PREFIX}default", OPINION_CONSIGNE, "entrainement",
                             "Sujet d’entraînement", "", "default")
    subjects = chain((
        replace(subject, key=f"{EO3_KEY_PREFIX}{subject.key}") for subject in _opinion_subjects(task)
    ), (training,))
    practice = task.slug in request.access.task_slugs("eo")
    retries = subject_retry_ids(request, task, "response") if practice else set()
    if task.pk in subject_retry_ids(request, task, "training"):
        retries = retries | {training.group}
    context = subject_picker_context(request, subjects, counts, retry_groups=retries, full_catalogue=True)

    def row_for(subject):
        token = subject.key.removeprefix(EO3_KEY_PREFIX)
        return {
            "row_id": f"topic-{token}",
            "url": reverse("study:eo_tache_three_live", args=() if token == "default" else (token,)),
            "response_id": subject.group if token != "default" else None,
            "training": token == "default",
        }

    picker_rows(context, counts, row_for)
    context["task"] = task
    context["picker"] = {
        "kicker": "Simulation · EO Tâche 3",
        "title": "Choisir un sujet", "heading_id": "eo3-title",
        "format": "4 min 30 · sans préparation",
        "tone": "sim-tone--eo", "icon": "microphone", "results_id": "eo3-topic-results",
        "retry_markers": practice,
        "show_practice_summary": True,
    }
    return render_subject_picker(request, context)


def _live_subject(task, publication):
    if task.slug == "tache-3":
        if not publication:
            return LiveSubject(EO3_KEY_PREFIX + "default", "Découvrir une ville", OPINION_CONSIGNE)
        prompt = get_object_or_404(
            _opinion_prompts(task).only("text", "response_id"), pk=publication["prompt_id"],
        )
        return LiveSubject(f"{EO3_KEY_PREFIX}{prompt.pk}", " ".join(prompt.text.split()), prompt.text,
                           reverse("study:response_detail", args=["eo", task.slug, prompt.pk]),
                           response_id=prompt.response_id)
    if not publication:
        return LiveSubject("", "Choisir un atelier photo", DEFAULT_CONSIGNE)
    month_slug, batch_number, subject_number = (publication[k] for k in ("month_slug", "batch_number", "subject_number"))
    _, _, subject = tache_two_publication(month_slug, batch_number, subject_number)
    key = tache_two_subject_content_key(month_slug, batch_number, subject_number)
    response_id = topic_prompts(task).filter(content_key=key).values_list("response_id", flat=True).first()
    if response_id is None:
        raise Http404
    return LiveSubject(key, subject.title, subject.prompt, reverse("study:task_subject_detail", kwargs={
        "part_slug": "eo", "task_slug": task.slug, **publication,
    }), subject, response_id)


def _route_name(task):
    return "study:eo_tache_three_live" if task.slug == "tache-3" else "study:eo_tache_two_live"


def _subject_key(task_slug, publication):
    if task_slug == "tache-3":
        return f"{EO3_KEY_PREFIX}{publication.get('prompt_id', 'default')}"
    if publication:
        return tache_two_subject_content_key(
            publication["month_slug"], publication["batch_number"], publication["subject_number"],
        )
    return ""


def _studio_navigation(request, task, subject, publication):
    if task.slug == "tache-3":
        picker = "study:eo3_topic_picker"
        selected = publication.get("prompt_id")
        if not selected:
            return studio_navigation(request, picker)
        subjects = _opinion_subjects(task)
        current = next((item for item in subjects if item.key == selected), None)
        if current is None:
            return studio_navigation(request, picker)

        def opinion_subjects(slug):
            for item in subjects:
                if item.theme == slug:
                    yield item.key, item.group, item.title, reverse(_route_name(task), args=[item.key])

        return studio_navigation(
            request, picker, theme=current.theme, label=current.theme_label, selected=selected,
            themes={item.theme: item.theme_label for item in subjects}.items(),
            subjects_for_theme=opinion_subjects,
        )
    picker = "study:eo2_topic_picker"
    topics = practice_topics() if publication else {}
    topic = topics.get(subject.key)
    if not topic:
        return studio_navigation(request, picker)
    themes, _ = catalogue.tache_two_subject_themes()
    active = dict(topic_prompts(task).order_by().values_list("content_key", "response_id"))

    def interaction_subjects(slug):
        for item in topics.values():
            if item.theme_slug == slug and item.key in active:
                yield item.key, active[item.key], item.title, item.simulation_url

    return studio_navigation(
        request, picker, theme=topic.theme_slug, label=topic.theme, selected=topic.key,
        themes=((theme.slug, theme.name) for theme in themes), subjects_for_theme=interaction_subjects,
    )


def _oral_history_url(request, route, publication, **query):
    if "seances" in request.GET:
        query["seances"] = request.GET["seances"]
    return subject_selection_url(reverse(route, kwargs=publication, query=query), request)


@never_cache
@require_GET
@ensure_csrf_cookie
def oral_live(request, task_slug, **publication):
    task = _route_task("eo", task_slug, request=request)
    key = _subject_key(task_slug, publication)
    simulations = LiveSimulation.objects.filter(user=request.user, subject_key=key)
    try:
        pk = uuid.UUID(request.GET.get("simulation", ""))
    except ValueError:
        pk = None
    reopened = None
    pending_provider = None
    if pk:
        selected = simulations.filter(pk=pk)
        pending_provider = oral_jobs.pending_jobs().filter(simulation__in=selected).order_by("queued_at").values_list(
            "provider", flat=True,
        ).first()
        reopened = selected.values(
            "id", "rows", "elapsed_ms", "report", "snapshot",
            **{f"has_{provider}": Q(provider_reports__has_key=provider) for provider in ORAL_ALTERNATE_PROVIDERS},
        ).first()
    try:
        subject = _live_subject(task, publication)
    except Http404:
        if not reopened:
            raise
        subject = LiveSubject(key, "Sujet enregistré", "")
        available = False
    else:
        available = live_conversation.available_to(request.user, task)
    route = _route_name(task)
    monologue = task.slug == "tache-3"
    subject_url = subject_selection_url(subject.detail_url, request) if subject.detail_url else ""
    configured, link_id = (
        oral_evaluation.providers_for(request)
        if live_conversation.authorization_available_to(request.user, task) else (set(), None)
    )
    auto_provider = next((provider for provider in ORAL_AUTOMATIC_PROVIDERS if provider in configured), "")
    selected_provider = auto_provider or next((provider for provider in PROVIDER_LABELS if provider in configured), "groq")
    can_assess = bool(configured) and (not reopened or bool(reopened["snapshot"].get("prompt")))
    providers = set(configured) if can_assess else set()
    if reopened:
        cached = {provider for provider in ORAL_ALTERNATE_PROVIDERS if reopened[f"has_{provider}"]}
        if reopened["report"]:
            cached.add("groq")
        providers.update(cached)
        selected_provider = next(
            (provider for provider in (copilot_runtime.DEFAULT, *PROVIDER_LABELS) if provider in cached), selected_provider,
        )
        if selected_provider in cached and selected_provider != "groq":
            reopened["report"] = selected.values_list(_oral_report_field(selected_provider), flat=True).first()
        saved_prompt = reopened["snapshot"].get("prompt") or "Consigne d’origine non enregistrée."
        subject = replace(subject, title=reopened["snapshot"].get("title", subject.title), prompt=saved_prompt)

    def saved_row(item):
        if item["status"] == "scored":
            item["summary"] = f'{item["score"]}/20 · NCLC {item["nclc"]}'
        elif item["has_alternate"]:
            item["summary"] = "Bilan disponible"
        else:
            item["summary"] = "Bilan sans note" if item["status"] else "Sans bilan"
        item["url"] = _oral_history_url(request, route, publication, simulation=item["id"])
        return item

    history = saved_session_context(request, simulations.values(
        "id", "created_at", score=KT("report__score"), nclc=KT("report__nclc"), status=KT("report__scoreStatus"),
        has_alternate=Q(provider_reports__has_any_keys=ORAL_ALTERNATE_PROVIDERS),
    ), saved_row)
    if monologue:
        session_kicker = "Expression d’un point de vue"
        session_steps = [
            {"key": "reading", "name": "Consigne", "meta": "sans préparation"},
            {"key": "live", "name": "Point de vue", "meta": "4 min 30"},
            {"key": "done", "name": "Bilan", "meta": ""},
        ]
    else:
        session_kicker = "Interaction"
        session_steps = [
            {"key": "prep", "name": "Préparation", "meta": "2 min"},
            {"key": "live", "name": "Échange", "meta": "3 min 30"},
            {"key": "done", "name": "Bilan", "meta": ""},
        ]
    navigation = _studio_navigation(request, task, subject, publication)
    return TemplateResponse(request, "study/simulation/oral_session.html", {
        **navigation,
        "part": task.part,
        "task": task,
        "gemini_live_available": available,
        "monologue": task.slug == "tache-3",
        "token_url": reverse(route + "_token", kwargs=publication),
        "save_url": reverse(route + "_save", kwargs=publication),
        "evaluation_url": reverse(route + "_evaluation", kwargs=publication),
        "evaluation_provider": selected_provider,
        "evaluation_provider_label": PROVIDER_LABELS[selected_provider],
        "evaluation_providers": [(key, label) for key, label in PROVIDER_LABELS.items() if key in providers],
        "evaluation_refresh_providers": sorted(configured) if can_assess else (),
        "grader_version": oral_evaluation.GRADER_VERSION,
        "evaluation_enabled": can_assess,
        "auto_evaluation": auto_provider,
        "auto_evaluation_label": "MAI via GitHub Copilot" if link_id is not None else PROVIDER_LABELS.get(auto_provider, ""),
        "auto_evaluation_link_id": link_id,
        "session_title_assessment": bool(available or reopened) and len(providers) > 1,
        "assessment_action_hidden": True,
        "delete_url": _oral_history_url(request, route + "_delete", publication),
        **history,
        "saved_simulation": reopened and {
            "id": reopened["id"], "rows": reopened["rows"], "elapsed": reopened["elapsed_ms"], "report": reopened["report"],
            **({"pendingProvider": pending_provider} if pending_provider else {}),
        },
        "scenario_prompt": subject.prompt,
        "subject": subject,
        "subject_url": subject_url if task.slug in request.access.task_slugs("eo") else "",
        "session_training_subject": not publication,
        "debrief_back_url": navigation["session_task_url"],
        "debrief_back_label": "Choisir un autre sujet",
        "session_brand_icon": "headphones",
        "session_brand": f"Studio oral · {task.short_label}",
        "session_kicker": session_kicker,
        "session_prompt": "" if available else "La simulation est indisponible pour le moment.",
        "session_debrief_prompt": subject.prompt,
        "session_selected_subject": subject.title if subject_url and not monologue else "",
        "session_steps": session_steps,
        "session_step": "done" if reopened else session_steps[0]["key"],
        "session_show_clock": True,
    })


@sensitive_variables()
def _session_request(request):
    # Only small authorization payloads, never learner content.
    body = request.read(16_385)
    if len(body) > 16_384:
        return None
    try:
        pairs = json.loads(body, object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        return None
    if not isinstance(pairs, tuple):
        return None
    data = dict(pairs)
    if (len(data) != len(pairs)
            or data.keys() - {"consent", "pin", "purpose", "exchangeGrant", "reviewProvider", "reviewLink"}
            or data.get("consent") is not True
            or ("purpose" in data and data["purpose"] not in ("attempt", "exchange", "read_prompt"))):
        return None
    if "reviewProvider" in data and (data.get("purpose") != "attempt" or data["reviewProvider"] not in ORAL_AUTOMATIC_PROVIDERS):
        return None
    if "reviewLink" in data and (
        data.get("reviewProvider") != copilot_runtime.DEFAULT or not isinstance(data["reviewLink"], str)
    ):
        return None
    if data.get("purpose") == "exchange":
        grant = data.get("exchangeGrant")
        if "pin" in data or not isinstance(grant, str) or not grant.isascii() or not 1 <= len(grant) <= 12_000:
            return None
    elif "exchangeGrant" in data or len(body) > 2048:
        return None
    if "pin" in data:
        if not isinstance(data["pin"], str):
            return None
        try:
            data["pin"].encode("utf-8")
        except UnicodeEncodeError:
            return None
    return data


def _dialogue_instruction(subject):
    return (live_conversation.subject_instruction(subject.role, catalogue.tache_two_dialogues(include_2026=True)[subject.key])
            if subject.role else None)


def _opinion_instruction(prompt):
    return ("Vous écoutez une prise de position en français, en continu. Gardez le silence, "
            "même pendant les pauses. Ne posez pas de questions et ne corrigez pas le candidat.\n"
            "Question posée : " + prompt)


@never_cache
@require_POST
@csrf_protect
@sensitive_post_parameters("pin")
@sensitive_variables()
def oral_live_token(request, task_slug, **publication):
    if request.content_type != "application/json":
        return JsonResponse({"error": "Un objet JSON est requis."}, status=415)
    data = _session_request(request)
    if data is None:
        return JsonResponse({"error": "Un consentement explicite est requis."}, status=400)
    task = _route_task("eo", task_slug, request=request)
    key = _subject_key(task_slug, publication)
    purpose = data.get("purpose")
    monologue = task_slug == "tache-3"
    exchange = {}
    try:
        if purpose == "exchange":
            exchange = live_conversation.grant_signer(request, key, purpose="exchange").unsign_object(
                data["exchangeGrant"], max_age=600,
            )
            if monologue:
                instruction = _opinion_instruction(exchange["prompt"])
            else:
                try:
                    instruction = _dialogue_instruction(_live_subject(task, publication))
                except Http404:
                    instruction = None
                if exchange["version"] != live_conversation.instruction_version(instruction):
                    return JsonResponse({"error": "La consigne a changé. Relancez la simulation."}, status=409)
        else:
            subject = _live_subject(task, publication)
            if purpose in ("attempt", "read_prompt"):
                instruction = (
                    "Vous êtes le lecteur d’une consigne de français, pas l’interlocuteur. "
                    "À la demande de lecture, lisez uniquement le passage suivant en français, "
                    "mot pour mot, sans introduction, commentaire, réponse ni suggestion. Puis taisez-vous.\n"
                    + subject.prompt
                )
            else:
                instruction = _opinion_instruction(subject.prompt) if monologue else _dialogue_instruction(subject)
        token = live_conversation.mint_token(
            request, task, data.get("pin"), instruction=instruction, exchange_nonce=exchange.get("nonce"),
        )
    except (signing.BadSignature, ValueError, KeyError):
        if purpose != "exchange":
            raise
        return JsonResponse({"error": "L’autorisation de cet échange n’est plus valide. Relancez la simulation."}, status=403)
    except AudioPinError as exc:
        return JsonResponse({"error": exc.code, "message": str(exc)}, status=exc.status)
    except live_conversation.LiveTokenError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    result = {"token": token, "model": live_conversation.MODEL}
    if purpose == "attempt":
        requested_provider = data.get("reviewProvider", "")
        configured, link_id = oral_evaluation.providers_for(request) if requested_provider else ((), None)
        authorized = requested_provider in configured and (link_id is None or data.get("reviewLink") == str(link_id))
        nonce = str(uuid.uuid4())
        exchange = {"nonce": nonce, "provider": requested_provider if authorized else ""}
        snapshot_review = {}
        if authorized and link_id is not None:
            exchange["reviewLink"] = link_id
            snapshot_review["review_attempt"] = nonce
        if monologue:
            exchange["prompt"] = subject.prompt
        else:
            exchange["version"] = live_conversation.instruction_version(_dialogue_instruction(subject))
        result["exchangeGrant"] = live_conversation.grant_signer(request, key, purpose="exchange").sign_object(
            exchange, compress=True,
        )
        result["snapshot"] = {"prompt": subject.prompt, "title": subject.title}
        result["snapshotGrant"] = live_conversation.grant_signer(request, key, purpose="snapshot").sign_object(
            {**result["snapshot"], "attempt": nonce, **snapshot_review}, compress=True,
        )
    elif exchange.get("provider"):
        purpose = oral_evaluation.review_purpose(
            exchange["provider"], link_id=exchange.get("reviewLink"), attempt=exchange["nonce"],
        )
        result["reviewGrant"] = live_conversation.issue_grant(request, key, purpose=purpose)
    return JsonResponse(result)


@never_cache
@require_POST
@csrf_protect
@sensitive_post_parameters()
@sensitive_variables()
@transaction.atomic
def oral_live_save(request, task_slug, **publication):
    if request.content_type != "application/json":
        return JsonResponse({"error": "Un objet JSON est requis."}, status=415)
    task = _route_task("eo", task_slug, request=request)
    key = _subject_key(task_slug, publication)
    monologue = task_slug == "tache-3"
    try:
        data = oral_evaluation.simulation_data(request.read(oral_evaluation.MAX_BODY + 1), monologue=monologue)
        snapshot = live_conversation.grant_signer(request, key, purpose="snapshot").unsign_object(
            data["snapshotGrant"], max_age=3600,
        )
        signed_attempt = uuid.UUID(snapshot.pop("attempt")) if "attempt" in snapshot else None
    except EvaluationError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    except signing.BadSignature:
        return JsonResponse({"error": "L’autorisation de cette séance n’est plus valide."}, status=403)
    if not monologue:
        idempotency_key = request.headers.get("Idempotency-Key")
        try:
            if snapshot.get("review_attempt") and signed_attempt:
                attempt_id = signed_attempt
            else:
                attempt_id = uuid.uuid4() if idempotency_key is None else uuid.UUID(idempotency_key)
        except ValueError:
            return JsonResponse({"error": "Identifiant de séance invalide."}, status=400)
        attempt, created = EO2PracticeAttempt.objects.get_or_create(
            user=request.user, attempt=attempt_id, defaults={"subject_key": key, "vocal": True},
        )
        if not created:
            if not attempt.vocal or attempt.subject_key != key:
                return JsonResponse({"error": "Cette séance appartient à un autre exercice."}, status=409)
            if not attempt.live_simulation_id:
                return JsonResponse({"error": "Cette transcription n’est plus conservée."}, status=410)
            return JsonResponse({"id": str(attempt.live_simulation_id)}, status=201)
    fields = dict(user=request.user, subject_key=key, snapshot=snapshot, rows=data["rows"], elapsed_ms=data["elapsed"])
    if monologue and signed_attempt:
        simulation, created = LiveSimulation.objects.get_or_create(pk=signed_attempt, defaults=fields)
        if not created:
            if simulation.user_id != request.user.pk or simulation.subject_key != key:
                raise Http404
            if (simulation.rows, simulation.elapsed_ms) != (data["rows"], data["elapsed"]):
                return JsonResponse({"error": "Cette séance est déjà enregistrée avec une autre transcription."}, status=409)
            return JsonResponse({"id": str(simulation.pk)}, status=201)
    else:
        simulation = LiveSimulation.objects.create(**fields)
    if not monologue:
        attempt.live_simulation = simulation
        attempt.save(update_fields=["live_simulation"])
        write_topic_completion(request.user, task, key, done=True)
    history = LiveSimulation.objects.filter(user=request.user)
    scope = {"subject_key__startswith": EO3_KEY_PREFIX}
    history = history.filter(**scope) if monologue else history.exclude(**scope)
    stale = list(history.values_list("pk", flat=True)[SAVED_SIMULATIONS:])
    if stale:
        expired = LiveSimulation.objects.filter(pk__in=stale)
        oral_jobs.lock_simulations(expired)
        expired.delete()
    return JsonResponse({"id": str(simulation.pk)}, status=201)


@never_cache
@require_POST
@csrf_protect
@transaction.atomic
def oral_live_delete(request, task_slug, **publication):
    task = _route_task("eo", task_slug, request=request)
    key = _subject_key(task_slug, publication)
    try:
        pk = uuid.UUID(request.POST.get("simulation", ""))
    except ValueError:
        raise Http404
    selected = LiveSimulation.objects.filter(pk=pk, user=request.user, subject_key=key)
    if not oral_jobs.lock_simulations(selected):
        raise Http404
    # Explicit deletion also forgets the occurrence; automatic transcript expiry does not.
    EO2PracticeAttempt.objects.filter(user=request.user, subject_key=key, live_simulation_id=pk).delete()
    selected.delete()
    return redirect(_oral_history_url(request, _route_name(task), publication))


@never_cache
@require_http_methods(["GET", "POST"])
@csrf_protect
@sensitive_post_parameters()
@sensitive_variables()
def oral_live_evaluation(request, task_slug, **publication):
    task = _route_task("eo", task_slug, request=request)
    key = _subject_key(task_slug, publication)
    sessions = LiveSimulation.objects.filter(user=request.user, subject_key=key)
    if request.method == "GET":
        provider = request.GET.get("provider", "groq")
        try:
            pk = uuid.UUID(request.GET.get("simulation", ""))
        except ValueError:
            return JsonResponse({"error": "Identifiant de séance invalide."}, status=400)
        if provider not in PROVIDER_LABELS:
            return JsonResponse({"error": "Modèle d’évaluation invalide."}, status=400)
        # Read the report and job together so a finishing retry cannot pair a new report with an earlier error.
        saved = sessions.filter(pk=pk).annotate(
            job=FilteredRelation("evaluation_jobs", condition=Q(evaluation_jobs__provider=provider)),
        ).values_list(
            _oral_report_field(provider), "job__error_status", "job__error", "job__lease_until", "job__refresh_version",
        ).first()
        if saved is not None:
            report, error_status, error, lease_until, refresh_version = saved
            if error_status == 0:
                if lease_until is None or lease_until <= timezone.now():
                    oral_jobs.wake(provider)
                return JsonResponse({"status": "processing"}, status=202)
            if error_status:
                if refresh_version is None or not report:
                    return JsonResponse({"status": "unavailable", "error": error}, status=error_status)
                if is_older_report(report, refresh_version):
                    return JsonResponse({**report, "refreshError": error})
            if report is not None:
                return JsonResponse(report)
        return JsonResponse({"error": "Aucun bilan enregistré pour ce modèle."}, status=404)
    if request.content_type != "application/json":
        return JsonResponse({"error": "Un objet JSON est requis."}, status=415)
    try:
        data = oral_evaluation.request_data(
            request.read(oral_evaluation.MAX_BODY + 1), monologue=task_slug == "tache-3",
        )
        provider = data.get("provider", "groq")
    except EvaluationError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    if "simulation" not in data:
        return JsonResponse({"error": "Enregistrez la transcription avant de demander un bilan."}, status=400)
    with transaction.atomic():
        session = get_object_or_404(sessions.select_for_update(), pk=data["simulation"])
        original = [{"speaker": row["speaker"], "text": row["text"]} for row in session.rows]
        if original != data["rows"]:
            return JsonResponse({"error": "Cette transcription ne correspond pas à la séance enregistrée."}, status=400)
        previous = _stored_report(session, provider)
        refresh_version = oral_evaluation.GRADER_VERSION if data.get("refresh") else None
        if refresh_version is not None:
            if not previous:
                return JsonResponse({"error": "Aucun bilan à actualiser pour ce modèle."}, status=409)
            if not is_older_report(previous, refresh_version):
                return JsonResponse(previous)
        elif previous and previous.get("scoreStatus") != "incomplete":
            return JsonResponse(previous)
        job = session.evaluation_jobs.filter(provider=provider).first()
        if job and not job.error_status:
            if job.lease_until is None or job.lease_until <= timezone.now():
                transaction.on_commit(lambda: oral_jobs.wake(provider), robust=True)
            return JsonResponse({"status": "processing"}, status=202)
        if not session.snapshot.get("prompt"):
            return JsonResponse({"error": "La consigne d’origine n’a pas été conservée."}, status=409)
        try:
            link_id = oral_evaluation.authorize(
                request, task, data.get("pin"), grant=data.get("reviewGrant"), subject_key=key, provider=provider,
                attempt=session.snapshot.get("review_attempt"),
            )
        except AudioPinError as exc:
            return JsonResponse({"error": exc.code, "message": str(exc)}, status=exc.status)
        except EvaluationError as exc:
            return JsonResponse({"error": str(exc)}, status=exc.status)
        if job:
            job.delete()
        session.evaluation_jobs.create(provider=provider, copilot_link_id=link_id, refresh_version=refresh_version)
        transaction.on_commit(lambda: oral_jobs.wake(provider), robust=True)
    return JsonResponse({"status": "processing"}, status=202)


def _oral_report_field(provider):
    return "report" if provider == "groq" else f"provider_reports__{provider}"


def _stored_report(session, provider):
    return session.report if provider == "groq" else session.provider_reports.get(provider)
