import logging
import time
import uuid
from datetime import timedelta

from django.db import connections, transaction
from django.db.models import Min, Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from study.audio.pins import generation_authorization_available
from study.models import LiveSimulation, OralEvaluationJob, Task
from study.simulation import copilot_runtime, oral_evaluation
from study.simulation.evaluation import (
    DEADLINE_SECONDS, REFRESH_FAILED, EvaluationError, available_providers, is_older_report, timed_phase,
)
from study.simulation.job_queue import JobQueue, save_result

EO3_KEY_PREFIX = "eo3:"
LEASE_DURATION = timedelta(seconds=DEADLINE_SECONDS + 30)
MAX_EXECUTIONS = 2
FAILED = "Le bilan a échoué. Votre transcription reste disponible."
LATE = "Le bilan n’est pas arrivé à temps. Votre transcription reste disponible."
logger = logging.getLogger(__name__)


def pending_jobs():
    return OralEvaluationJob.objects.filter(error_status=0)


def lock_simulations(sessions):
    # Enqueue, successful completion and cascading deletion all lock the transcript first.
    return list(sessions.order_by("pk").select_for_update().values_list("pk", flat=True))


def _claim(*, copilot=None):
    jobs = pending_jobs()
    if copilot is not None:
        linked = Q(provider__in=copilot_runtime.MODELS)
        jobs = jobs.filter(linked if copilot else ~linked)
    while True:
        now = timezone.now()
        with transaction.atomic():
            job = jobs.select_for_update().filter(
                Q(lease_until__isnull=True) | Q(lease_until__lte=now),
            ).order_by("queued_at", "pk").first()
            if job is None:
                return None, jobs.aggregate(earliest=Min("lease_until"))["earliest"]
            if job.executions >= (1 if job.provider in copilot_runtime.MODELS else MAX_EXECUTIONS):
                OralEvaluationJob.objects.filter(pk=job.pk).update(error_status=504, error=LATE)
                continue
            job.lease_id = uuid.uuid4()
            job.lease_until = now + LEASE_DURATION
            job.executions += 1
            job.save(update_fields=["lease_id", "lease_until", "executions"])
            return job, None


def _source(job):
    session = LiveSimulation.objects.filter(
        pk=job.simulation_id, user__is_active=True,
    ).select_related("user").only(
        "snapshot", "rows", "subject_key",
        "user__username", "user__is_active", "user__is_staff", "user__is_superuser",
    ).first()
    if session is None or not generation_authorization_available(session.user):
        return None
    if job.provider not in copilot_runtime.MODELS and job.provider not in available_providers():
        return None
    monologue = session.subject_key.startswith(EO3_KEY_PREFIX)
    if not session.snapshot.get("prompt") or not Task.objects.filter(
        part__slug="eo", part__available=True, slug="tache-3" if monologue else "tache-2", available=True,
    ).exists():
        return None
    rows = [{"speaker": row["speaker"], "text": row["text"]} for row in session.rows]
    return session.snapshot["prompt"], rows, monologue, session.user_id


@sensitive_variables()
def _evaluate(job, source, *, timings=None):
    if source is None:
        return {"error": "Le bilan n’est pas disponible."}, 403
    if job.refresh_version is not None and oral_evaluation.GRADER_VERSION < job.refresh_version:
        return {"error": REFRESH_FAILED}, 503
    prompt, rows, monologue, user_id = source
    try:
        options = {}
        if job.provider in copilot_runtime.MODELS:
            try:
                options["request_report"] = copilot_runtime.linked_report_transport(
                    user_id, job.provider, job.copilot_link_id, timings=timings,
                )
            finally:
                connections.close_all()
        return oral_evaluation.score(
            prompt, rows, monologue=monologue, provider=job.provider, timings=timings, **options,
        ), 200
    except EvaluationError as exc:
        return {"error": str(exc)}, exc.status
    except Exception as exc:
        logger.error("Oral evaluation failed job=%s error=%s", job.pk, type(exc).__name__)
        return {"error": FAILED}, 500


@transaction.atomic
def _finish(job, body, status):
    leased = pending_jobs().filter(pk=job.pk, lease_id=job.lease_id)
    if status != 200:
        return status if leased.update(error_status=status, error=body["error"]) else None
    field = "report" if job.provider == "groq" else "provider_reports"
    session = LiveSimulation.objects.select_for_update(of=("self",)).only(field).filter(
        pk=job.simulation_id, user__is_active=True,
    ).first()
    current = leased.select_for_update().first()
    if current is None:
        return None
    if session is not None:
        previous = session.report if job.provider == "groq" else session.provider_reports.get(job.provider)
        replace = not previous or (
            previous and previous.get("scoreStatus") == "incomplete" and body.get("scoreStatus") == "scored"
            and not is_older_report(body, previous.get("graderVersion"))
        )
        if current.refresh_version is not None:
            version = body.get("graderVersion")
            score_status = body.get("scoreStatus")
            if not (
                type(version) is int and version >= current.refresh_version and is_older_report(previous, version)
                and (score_status == "scored" or (score_status == "insufficient" and previous.get("score") is None))
            ):
                current.error_status = 502
                current.error = REFRESH_FAILED
                current.save(update_fields=["error_status", "error"])
                return current.error_status
            replace = True
        if replace:
            if job.provider == "groq":
                session.report = body
            else:
                session.provider_reports[job.provider] = body
            session.save(update_fields=[field])
    current.delete()
    return status if session is not None else None


@sensitive_variables()
def _run(job):
    started = time.perf_counter()
    queue_ms = max(0, int((timezone.now() - job.queued_at).total_seconds() * 1000))
    timings = {}
    persisted_status = None
    try:
        with timed_phase(timings, "load"):
            source = _source(job)
            connections.close_all()
        with timed_phase(timings, "grading"):
            body, status = _evaluate(job, source, timings=timings)
        with timed_phase(timings, "save"):
            persisted_status = save_result(_finish, job, body, status)
    finally:
        provider = job.provider if job.provider in oral_evaluation.PROVIDER_LABELS else "unknown"
        logger.info(
            "oral evaluation provider=%s attempt=%s status=%s elapsed_ms=%d queue_ms=%d phases_ms=%s",
            provider, job.simulation_id, persisted_status or "not_saved",
            (time.perf_counter() - started) * 1000, queue_ms, timings,
        )


def _expire(job):
    pending_jobs().filter(pk=job.pk, lease_id=job.lease_id).update(lease_until=timezone.now())


queue = JobQueue("oral", _claim, _run, _expire)
wake = queue.wake
release = queue.stop
