"""Isolated GitHub Copilot inference for simulation bilans."""

import asyncio
import fcntl
import json
import logging
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from django.views.decorators.debug import sensitive_variables

from study.accounts import github_copilot

from . import evaluation

logger = logging.getLogger(__name__)

MODELS = {
    "copilot-astra": ("Astra", "gpt-6.2-astra"),
    "copilot-mai": ("MAI", "mai-code-2-flash"),
    "copilot-opus": ("Opus", "claude-opus-5.5"),
}
LABELS = {key: label for key, (label, _) in MODELS.items()}
DEFAULT = "copilot-mai"
RECONNECT = "Reconnectez votre compte GitHub pour utiliser Copilot."

# Each spawned runtime needs ~100 MB, so gunicorn workers share one slot per instance.
_SLOT_PATH = Path(gettempdir()) / "heureux-copilot-runtime.lock"
_SLOT_POLL_SECONDS = 0.25
_SLOT_HELD = ContextVar("copilot_runtime_slot", default=False)

_REPLY_MILESTONES = {
    "user.message": "sdk_message_at",
    "assistant.turn_start": "turn_start_at",
    "model.call_start": "model_start_at",
    "model.call_finished": "model_finish_at",
    "model.call_failure": "model_failure_at",
    "assistant.turn_retry": "turn_retry_at",
    "assistant.message_delta": "first_output_at",
    "assistant.message": "message_at",
    "assistant.turn_end": "turn_end_at",
    "session.idle": "idle_at",
    "session.error": "error_at",
}


@sensitive_variables()
def linked_report_transport(user_id, provider, link_id, *, timings=None):
    try:
        with evaluation.timed_phase(timings, "copilot_auth"):
            token = github_copilot.access_token(user_id, link_id)
    except github_copilot.ReconnectRequired:
        raise evaluation.EvaluationError(403, RECONNECT) from None
    except github_copilot.ConnectionError:
        raise evaluation.EvaluationError(502, "La connexion à GitHub est temporairement indisponible.") from None
    return report_transport(token, MODELS[provider][1], timings=timings)


@contextmanager
def runtime_slot(deadline=None, timings=None):
    # Queue consumers reserve capacity before claiming. Standalone grading (e.g.
    # calibration) still takes the same lock, within its caller's deadline.
    if _SLOT_HELD.get():
        yield
        return
    # The kernel drops the lock when the file closes, including when a worker is killed.
    with open(_SLOT_PATH, "a") as slot:
        waiting = None
        if deadline is None:
            fcntl.flock(slot, fcntl.LOCK_EX)
        while deadline is not None:
            try:
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                waiting = waiting or time.monotonic()
                if time.monotonic() + _SLOT_POLL_SECONDS >= deadline:
                    raise TimeoutError from None
                time.sleep(_SLOT_POLL_SECONDS)
        if timings is not None and waiting is not None:
            timings["runtime_wait"] = int((time.monotonic() - waiting) * 1000)
        held = _SLOT_HELD.set(True)
        try:
            yield
        finally:
            _SLOT_HELD.reset(held)


@contextmanager
def _trace_reply(session, timings, started):
    if timings is None:
        yield
        return

    def observe(event):
        milestone = _REPLY_MILESTONES.get(event.type.value)
        if milestone and not event.agent_id and milestone not in timings:
            elapsed = int((time.perf_counter() - started) * 1000)
            timings[milestone] = elapsed
            if milestone == "message_at":
                timings.setdefault("first_output_at", elapsed)

    unsubscribe = session.on(observe)
    try:
        yield
    finally:
        unsubscribe()


@sensitive_variables()
async def _request_report(token, model, instruction, packet, schema, deadline, *, measure, timings):
    started = time.perf_counter()
    from copilot import JsonRpcError, RuntimeConnection
    from copilot.rpc import PermissionDecisionReject
    from copilot.session_events import AssistantMessageData

    from .copilot_stdio import StdioCopilotClient

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    session_ready = reply_received = None
    with TemporaryDirectory(prefix="heureux-copilot-") as directory:
        runtime = RuntimeConnection.for_spawned_stdio(
            base_directory=directory,
            working_directory=directory,
            env={"PATH": os.defpath, "HOME": directory, "COPILOT_TELEMETRY_DISABLED": "true"},
        )
        client = StdioCopilotClient(
            mode="empty", runtime=runtime, github={"token": token, "use_logged_in_user": False},
        )
        try:
            async with asyncio.timeout(remaining):
                if timings is not None:
                    with evaluation.timed_phase(timings, "runtime_start"):
                        await client.start()
                with evaluation.timed_phase(timings, "session_create"):
                    session = await client.create_session(
                        model=model,
                        system_message={"mode": "append", "content": instruction},
                        enable_config_discovery=False,
                        instructions={"skip_custom_instructions": True},
                        git={"enable_host_git_operations": False},
                        state={
                            "infinite_sessions": {"enabled": False},
                            "memory": {"enabled": False},
                            "enable_cross_session_store": False,
                            "skip_embedding_retrieval": True,
                        },
                        tools={"available_tools": []},
                        permissions={"on_request": lambda *_: PermissionDecisionReject()},
                        github={"telemetry_enabled": False},
                    )
                session_ready = time.perf_counter()
                with _trace_reply(session, timings, session_ready):
                    reply = await session.send_and_wait(
                        json.dumps(packet, ensure_ascii=False, separators=(",", ":")),
                        response_schema=schema,
                        timeout=max(0, deadline - time.monotonic()),
                    )
                    reply_received = time.perf_counter()
                if reply is None or not isinstance(reply.data, AssistantMessageData):
                    raise ValueError
                content = reply.data.content
                if len(content.encode()) > evaluation._MAX_RESPONSE:
                    raise ValueError
                report = json.loads(content, object_pairs_hook=evaluation.unique_fields)
                if not isinstance(report, dict):
                    raise ValueError
                credits = None
                if measure and deadline - time.monotonic() > 1:
                    try:
                        credits = (await session.rpc.usage.get_metrics(timeout=1)).total_nano_aiu
                    except (JsonRpcError, TimeoutError):
                        pass
                return report, credits
        finally:
            stopping = time.perf_counter()
            try:
                await client.force_stop()
            finally:
                stopped = time.perf_counter()
                session_ready = session_ready if session_ready is not None else stopping
                reply_received = reply_received if reply_received is not None else stopping
                session_ms = int((session_ready - started) * 1000)
                reply_ms = int((reply_received - session_ready) * 1000)
                cleanup_ms = int((stopped - stopping) * 1000)
                if timings is not None:
                    timings.update(
                        session=session_ms, reply=reply_ms,
                        decode=int((stopping - reply_received) * 1000), cleanup=cleanup_ms,
                    )
                if stopped - started >= evaluation._SLOW_SECONDS:
                    logger.warning(
                        "Slow Copilot evaluation model=%s session_ms=%d reply_ms=%d cleanup_ms=%d",
                        model, session_ms, reply_ms, cleanup_ms,
                    )


@sensitive_variables()
def report_transport(token, model, *, measure=False, timings=None):
    @sensitive_variables()
    def request_report(provider, instruction, packet, schema, *, name, deadline, **_):
        started = time.monotonic()
        try:
            with runtime_slot(deadline, timings):
                if time.monotonic() >= deadline:
                    raise TimeoutError
                with evaluation.timed_phase(timings, "sdk_import"):
                    from copilot import JsonRpcError
                try:
                    report, nano_credits = asyncio.run(
                        _request_report(
                            token, model, instruction, packet, schema, deadline, measure=measure, timings=timings,
                        ),
                    )
                except JsonRpcError:
                    raise RuntimeError from None
        except TimeoutError:
            raise evaluation.EvaluationError(504, "Le bilan Copilot n’est pas arrivé à temps.") from None
        except (ValueError, RecursionError):
            raise evaluation.EvaluationError(502, "Le bilan Copilot est illisible.") from None
        except (ImportError, OSError, RuntimeError):
            raise evaluation.EvaluationError(
                502, "Ce modèle Copilot n’a pas répondu. Vérifiez la connexion GitHub et l’accès au modèle.",
            ) from None
        if measure:
            usage = "credits not reported" if nano_credits is None else f"{nano_credits / 1e9:.4f} AI credits"
            print(f"{provider} {name}: {time.monotonic() - started:.1f} s · {usage}")
        return report

    return request_report
