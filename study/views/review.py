"""Spaced-repetition review flow views."""

from __future__ import annotations

import json
import secrets
from urllib.parse import urlencode

from django.db import transaction
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from study.accounts.access import access_for
from study.catalogue.loader import QUESTION_BANK_TASK
from study.review import queue as queue_module
from study.review.presentation import (
    card_payload,
    scope_from_request,
    scope_label,
    scope_title_segments,
)
from ..models import (
    Card,
    ComprehensionTest,
    ExamPart,
    PhraseTier,
    Prompt,
    Rating,
    Response,
    ReviewSession,
    Theme,
)
from study.review.progress import mark_card_started, subject_progress_by_response
from study.db.querysets import lean_prompt_rows
from study.catalogue.retirement import (
    is_retired_vocabulary_scope, is_retired_vocabulary_task, is_written_review_scope,
)
from study.navigation.routing import (
    comprehension_vocabulary_url,
    prompt_detail_url,
    response_detail_url,
    review_url,
    theme_detail_url,
)
from study.review.scheduling import ProjectionUndoError, review as apply_review, undo_last

from .helpers import (
    _deck_stat_aggregates,
    _deck_stats_from_counts,
    _review_batches,
    _route_task,
    _task_scope,
    empty_deck_stats,
)

REVIEW_SCOPE_KEYS = (
    "kind",
    "content",
    "part",
    "task",
    "theme",
    "family",
    "category",
    "response",
    "test",
    "batch",
    "prompt",
)


FOCUSED_REVIEW_KINDS = {"revisit", "weak"}


def _retired_review_response(scope):
    if is_written_review_scope(scope):
        return JsonResponse({"error": "Cette révision n’existe plus."}, status=404)
    if is_retired_vocabulary_scope(scope):
        return JsonResponse(
            {"error": "Ce vocabulaire n’existe plus."},
            status=404,
        )
    return None


def _eligible_session_cards(scope, user, *, previous=False):
    eligibility_scope = scope
    if previous and scope.get("kind") in FOCUSED_REVIEW_KINDS:
        # A successful grade changes focus membership and its batch positions.
        eligibility_scope = {key: value for key, value in scope.items() if key != "batch"}
    eligible = queue_module.scoped_cards(
        eligibility_scope, user=user, include_completed_focus=previous,
    )
    # Keep DISTINCT/related joins inside a subquery so row locking works on PostgreSQL.
    return Card.objects.filter(pk__in=queue_module.narrow(eligible).values("pk"))


def _review_card_payload(card, user, scope=None):
    scope = scope or {}
    prompt = None
    response = card.response if card.response_id else None
    if response is not None and response.semantic_group:
        if scope.get("prompt"):
            prompt = get_object_or_404(
                Prompt.objects.select_related("theme__task__part"),
                pk=scope["prompt"], response_id=card.response_id, is_active=True,
            )
        elif scope.get("theme") or scope.get("family"):
            lookups = {
                f"{name}__slug": scope[name]
                for name in ("theme", "family") if scope.get(name)
            }
            prompt = Prompt.objects.filter(
                response_id=card.response_id, is_active=True, **lookups,
            ).select_related("theme__task__part").order_by(
                "theme__order", "number", "pk",
            ).first()
            if prompt is None:
                raise Http404
    payload = card_payload(card, prompt=prompt)
    if card.response_id:
        payload["subject_progress"] = subject_progress_by_response(
            user,
            {card.response_id},
        )[card.response_id]
    else:
        # A phrase can belong to several tasks or tests with different grants.
        access = access_for(user)
        if access.restricted_practice:
            payload["sources"] = [source for source in payload["sources"] if access.can_practice(source.theme.task)]
            payload["question_sources"] = [
                source for source in payload["question_sources"] if source.test.mode in access.modes
            ]
    return payload


def _batch_index_url(scope: dict) -> str | None:
    """Return the category/theme page that owns a batch scope."""
    if scope.get("kind") == "theme_vocab":
        theme_slug = scope.get("theme", "")
        if theme_slug:
            theme_query = Theme.objects.select_related("task__part").filter(
                slug=theme_slug,
                task__isnull=False,
                is_active=True,
            )
            if scope.get("part"):
                theme_query = theme_query.filter(
                    task__part__slug=scope["part"]
                )
            if scope.get("task"):
                theme_query = theme_query.filter(task__slug=scope["task"])
            theme = get_object_or_404(theme_query)
            return reverse(
                "study:task_vocabulary_theme",
                args=[
                    theme.task.part.slug,
                    theme.task.slug,
                    theme.slug,
                ],
            )
        if scope.get("part") and scope.get("task"):
            return reverse(
                "study:task_phrases",
                args=[scope["part"], scope["task"]],
            )
        return None
    if scope.get("response"):
        response = get_object_or_404(Response, pk=scope["response"])
        return response_detail_url(response)
    if scope.get("category"):
        if scope.get("part") and scope.get("task"):
            return reverse(
                "study:task_vocabulary_category",
                args=[scope["part"], scope["task"], scope["category"]],
            )
        return reverse("study:vocabulary_category", args=[scope["category"]])
    if scope.get("test"):
        test = get_object_or_404(
            ComprehensionTest,
            slug=scope["test"],
            is_active=True,
        )
        return comprehension_vocabulary_url(test=test)
    if scope.get("theme"):
        theme = get_object_or_404(
            Theme.objects.select_related("task__part"),
            slug=scope["theme"],
            task__isnull=False,
        )
        if scope.get("kind") == "vocab":
            if (theme.task.part.slug, theme.task.slug) == QUESTION_BANK_TASK:
                return reverse(
                    "study:task_browse", args=QUESTION_BANK_TASK,
                    fragment="theme-" + theme.slug.removeprefix("tache-2-"),
                )
            return reverse(
                "study:task_vocabulary_theme",
                args=[
                    theme.task.part.slug,
                    theme.task.slug,
                    theme.slug,
                ],
            )
        return theme_detail_url(theme)
    return None


def _locked_review_session(user) -> ReviewSession:
    session, _ = ReviewSession.objects.select_for_update().get_or_create(
        user=user
    )
    return session


def _resolved_review_scope(
    request,
    session: ReviewSession,
    route_scope: dict | None = None,
) -> tuple[dict, bool]:
    """Use an explicit request scope, otherwise resume the saved one."""
    data = request.POST if request.method == "POST" else request.GET
    scope = scope_from_request(request)
    if request.method == "GET" and data.get("reset") == "1":
        return {"kind": "spine", **(route_scope or {})}, True
    if route_scope:
        scope.update(route_scope)
    explicit = any(key in data for key in REVIEW_SCOPE_KEYS)
    explicit = explicit or bool(route_scope)
    if explicit:
        return scope, True
    saved = session.scope
    if isinstance(saved, dict) and (saved or session.current_card_id):
        current = {key: value for key, value in saved.items() if key not in {"model", "personal"}}
        if is_written_review_scope(current) or is_retired_vocabulary_scope(current):
            return {"kind": "spine"}, True
        if request.access.restricted_practice:
            part, task = current.get("part"), current.get("task")
            if part and (part not in request.access.parts or task and task not in request.access.task_slugs(part)):
                return {"kind": "spine"}, True
            if current.get("test") and not ComprehensionTest.objects.filter(
                slug=current["test"], mode__in=request.access.modes,
            ).exists():
                return {"kind": "spine"}, True
        return current, current != saved
    return {"kind": "spine"}, True


def _save_review_session(
    session: ReviewSession,
    scope: dict,
    card=None,
    *,
    clear_pass=False,
    rotate_token=False,
) -> str:
    scope_changed = session.scope != scope
    same_focused_pass = (
        session.scope == scope
        and scope.get("kind") in FOCUSED_REVIEW_KINDS
    )
    same_presentation = (
        card is not None
        and session.scope == scope
        and session.current_card_id == card.id
        and session.presentation_token
    )
    if clear_pass or not same_focused_pass:
        session.revisit_seen_card_ids = []
    if clear_pass or scope_changed:
        session.previous_card = None
        session.previous_review = None
    session.scope = scope
    session.current_card = card
    if card is None:
        session.presentation_token = ""
    elif rotate_token or not same_presentation:
        session.presentation_token = secrets.token_urlsafe(24)
    session.save(
        update_fields=[
            "scope",
            "current_card",
            "previous_card",
            "previous_review",
            "revisit_seen_card_ids",
            "presentation_token",
            "updated_at",
        ]
    )
    return session.presentation_token


def review(
    request,
    part_slug=None,
    task_slug=None,
    comprehension_mode=None,
    test_slug=None,
):
    if part_slug == "ee":
        raise Http404
    route_scope = {}
    if task_slug is not None:
        task = _route_task(part_slug, task_slug)
        route_scope = {"part": task.part.slug, "task": task.slug}
    elif part_slug is not None:
        part = get_object_or_404(ExamPart, slug=part_slug, is_active=True)
        route_scope = {"part": part.slug}
    if test_slug is not None:
        test = get_object_or_404(
            ComprehensionTest,
            slug=test_slug,
            mode=comprehension_mode,
            is_active=True,
            is_published=True,
        )
        route_scope = {"kind": "vocab", "test": test.slug}

    path_scope_keys = {"part", "task", "test"}
    if path_scope_keys.intersection(request.GET):
        raise Http404

    with transaction.atomic():
        session = _locked_review_session(request.user)
        scope, explicit = _resolved_review_scope(
            request,
            session,
            route_scope=route_scope,
        )
        if is_written_review_scope(scope) or is_retired_vocabulary_scope(scope):
            raise Http404
        if explicit and (
            session.scope != scope or request.GET.get("reset") == "1"
            or (
                scope.get("kind") in FOCUSED_REVIEW_KINDS
                and not session.current_card_id
            )
        ):
            _save_review_session(session, scope, clear_pass=True)
    counts = queue_module.queue_counts(scope, user=request.user)
    next_batch = None
    batch_index_url = None
    subject_return_url = None
    vocabulary_lots_url = None
    collection_return_url = None
    collection_return_label = ""
    if scope.get("kind") == "theme_vocab" or (
        scope.get("kind") == "vocab" and scope.get("theme")
    ):
        collection_return_url = _batch_index_url(scope)
        collection_return_label = "Retour au thème" if scope.get("theme") else "Retour au vocabulaire"
    if scope.get("batch"):
        try:
            current_batch = int(scope["batch"])
        except (TypeError, ValueError):
            current_batch = 0
        next_batch = next(
            (
                batch
                for batch in _review_batches(scope, request.user)
                if batch["number"] > current_batch and batch["can_review"]
            ),
            None,
        )
        batch_index_url = collection_return_url or _batch_index_url(scope)
        if (
            scope.get("kind") == "vocab"
            and scope.get("response")
            and batch_index_url
        ):
            subject_return_url = batch_index_url
            vocabulary_lots_url = f"{batch_index_url}#subject-vocabulary"
    context = {
        "scope": scope,
        "scope_json": json.dumps(scope),
        "scope_label": scope_label(scope),
        "title_segments": scope_title_segments(scope),
        "counts": counts,
        "is_revisit": scope.get("kind") == "revisit",
        "is_weak": scope.get("kind") == "weak",
        "is_focused_drill": scope.get("kind") in FOCUSED_REVIEW_KINDS,
        "next_batch": next_batch,
        "batch_index_url": batch_index_url,
        "subject_return_url": subject_return_url,
        "vocabulary_lots_url": vocabulary_lots_url,
        "collection_return_url": collection_return_url,
        "collection_return_label": collection_return_label,
    }
    return render(request, "study/review/review.html", context)


def _active_card_payload(
    card,
    counts: dict,
    presentation_token,
    session: ReviewSession,
    request,
) -> dict:
    """Serialize an active review card into the client review payload."""
    payload = _review_card_payload(card, request.user, session.scope)
    return {
        "done": False,
        "card_id": card.id,
        "card_type": card.card_type,
        "state": card.state,
        "state_label": card.get_state_display(),
        "is_new": card.is_new,
        "front_html": render_to_string(
            "study/review/partials/card_front.html", payload, request
        ),
        "back_html": render_to_string(
            "study/review/partials/card_back.html", payload, request
        ),
        "annotation_source_key": payload["annotation_source_key"],
        "presentation_token": presentation_token,
        "counts": counts,
        "revisit_count": counts["revisit_total"],
        "can_previous": bool(session.previous_card_id),
    }


def _queue_state_locked(
    scope: dict,
    request,
    session: ReviewSession,
) -> dict:
    now = timezone.now()
    card = None
    if session.scope == scope:
        card = queue_module.resumable_card(
            session.current_card_id,
            scope,
            now,
            user=request.user,
        )
    seen_card_ids = (
        session.revisit_seen_card_ids
        if (
            session.scope == scope
            and scope.get("kind") in FOCUSED_REVIEW_KINDS
        )
        else []
    )
    if card is None:
        card = queue_module.next_card(
            scope,
            now,
            exclude_card_ids=seen_card_ids,
            user=request.user,
        )
    counts = queue_module.queue_counts(scope, now, user=request.user)
    if card is None:
        _save_review_session(session, scope)
        if scope.get("kind") in FOCUSED_REVIEW_KINDS and seen_card_ids:
            counts["due_reviews"] = 0
            counts["review_due"] = 0
            counts["total_due"] = 0
        return {
            "done": True,
            "counts": counts,
            "revisit_count": counts["revisit_total"],
            "can_previous": bool(session.previous_card_id),
        }

    mark_card_started(request.user, card)
    presentation_token = _save_review_session(session, scope, card)
    return _active_card_payload(
        card, counts, presentation_token, session, request
    )


def _card_state_locked(
    card,
    scope: dict,
    request,
    session: ReviewSession,
) -> dict:
    """Build the review payload for a specific card (used after an undo)."""
    now = timezone.now()
    mark_card_started(request.user, card)
    counts = queue_module.queue_counts(scope, now, user=request.user)
    presentation_token = _save_review_session(
        session,
        scope,
        card,
        rotate_token=True,
    )
    return _active_card_payload(
        card, counts, presentation_token, session, request
    )


@require_GET
def review_hub(request, part_slug, task_slug):
    if part_slug == "ee":
        raise Http404
    task = _route_task(part_slug, task_slug)
    part = task.part
    now = timezone.now()
    scope = {"part": part.slug, "task": task.slug}
    response_scope = {**scope, "kind": "spine"}
    cards = queue_module.scoped_cards(
        response_scope,
        user=request.user,
    )
    deck_aggregates = _deck_stat_aggregates(now)
    deck_aggregates["deck_due"] = deck_aggregates.pop("due")
    response_row = queue_module.narrow(cards).aggregate(
        **deck_aggregates,
        **queue_module.due_aggregates(now),
    )
    response_row["due"] = response_row["deck_due"]
    response_stats = _deck_stats_from_counts(response_row)
    response_counts = queue_module.counts_from_due_row(response_row)
    # Only the weak total is shown, so count the weak cards directly instead of
    # running the whole queue summary, which also scans today's reviews and the
    # revisit list for a scope that never uses them.
    weak_count = queue_module.scoped_count(
        queue_module.scoped_cards(
            {**scope, "kind": "weak", "content": "spine"},
            user=request.user,
        )
    )
    session = ReviewSession.load(request.user)
    saved_scope = session.scope if isinstance(session.scope, dict) else {}
    can_resume = bool(
        session.current_card_id
        and saved_scope.get("part") == part.slug
        and saved_scope.get("task") == task.slug
        and (
            saved_scope.get("kind") == "spine"
            or saved_scope.get("content") == "spine"
        )
    )
    themes = []
    # Every theme card shows the same numbers, so they come from two grouped
    # aggregates over the task's response cards instead of a deck summary plus
    # a queue count for each theme in turn. A response card always targets one
    # response, so grouping by that response's theme selects exactly the cards
    # the per-theme scope did.
    task_themes = list(Theme.objects.filter(task=task, is_active=True))
    theme_stats_by_theme = {}
    theme_counts_by_theme = {}
    if task_themes:
        theme_cards = queue_module.scoped_cards(
            response_scope,
            user=request.user,
        )
        theme_deck_aggregates = _deck_stat_aggregates(now)
        theme_deck_aggregates["deck_due"] = (
            theme_deck_aggregates.pop("due")
        )
        for row in (
            queue_module.narrow(theme_cards)
            .values("response__theme__slug")
            .annotate(
                **theme_deck_aggregates,
                **queue_module.due_aggregates(now),
            )
        ):
            theme_slug = row["response__theme__slug"]
            row["due"] = row["deck_due"]
            theme_stats_by_theme[theme_slug] = _deck_stats_from_counts(row)
            theme_counts_by_theme[theme_slug] = (
                queue_module.counts_from_due_row(row)
            )
    for theme in task_themes:
        theme_scope = {
            **response_scope,
            "theme": theme.slug,
        }
        themes.append(
            {
                "theme": theme,
                "stats": theme_stats_by_theme.get(
                    theme.slug,
                    empty_deck_stats(),
                ),
                "counts": theme_counts_by_theme.get(
                    theme.slug,
                    queue_module.counts_from_due_row(
                        queue_module.EMPTY_DUE_ROW
                    ),
                ),
                "review_url": review_url(theme_scope),
            }
        )
    return render(
        request,
        "study/review/review_hub.html",
        {
            "part": part,
            "task": task,
            "counts": response_counts,
            "response_stats": response_stats,
            "response_due": response_counts["total_due"],
            "revisit_count": queue_module.scoped_count(
                queue_module.scoped_cards(
                    {**scope, "kind": "revisit", "content": "spine"},
                    user=request.user,
                )
            ),
            "weak_count": weak_count,
            "can_resume": can_resume,
            "resume_url": reverse(
                "study:task_review",
                args=[part.slug, task.slug],
            ),
            "start_review_url": review_url(response_scope),
            "weak_review_url": review_url(
                {**scope, "kind": "weak", "content": "spine"}
            ),
            "themes": themes,
        },
    )


@require_GET
def review_next(request):
    with transaction.atomic():
        session = _locked_review_session(request.user)
        scope, _ = _resolved_review_scope(request, session)
        retired_response = _retired_review_response(scope)
        if retired_response is not None:
            return retired_response
        state = _queue_state_locked(scope, request, session)
    state["can_undo"] = bool(
        session.scope == scope and session.previous_review_id
    )
    return JsonResponse(state)


@require_GET
def review_previous(request):
    with transaction.atomic():
        session = _locked_review_session(request.user)
        scope, _ = _resolved_review_scope(request, session)
        retired_response = _retired_review_response(scope)
        if retired_response is not None:
            return retired_response
        if session.scope != scope or not session.previous_card_id:
            return JsonResponse(
                {"error": "Aucune carte précédente dans cette session."},
                status=404,
            )
        card = get_object_or_404(
            _eligible_session_cards(scope, request.user, previous=True),
            pk=session.previous_card_id,
            user=request.user,
        )
        payload = _review_card_payload(card, request.user, session.scope)
        front = render_to_string(
            "study/review/partials/card_front.html",
            payload,
            request,
        )
        back = render_to_string(
            "study/review/partials/card_back.html",
            payload,
            request,
        )
    return JsonResponse(
        {
            "card_id": card.id,
            "front_html": front,
            "back_html": back,
            "annotation_source_key": payload["annotation_source_key"],
        }
    )


@require_POST
def review_answer(request):
    try:
        card_id = int(request.POST.get("card_id", ""))
        elapsed_ms = int(request.POST.get("elapsed_ms", "0") or 0)
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Invalid parameters.")

    action = (request.POST.get("action") or "").strip()
    if action:
        ratings = {"revisit": Rating.AGAIN, "correct": Rating.GOOD}
        rating = ratings.get(action)
        if rating is None:
            return HttpResponseBadRequest("Invalid action.")
    else:
        try:
            rating = int(request.POST.get("rating", ""))
        except (TypeError, ValueError):
            return HttpResponseBadRequest("Invalid parameters.")

    if rating not in Rating.values:
        return HttpResponseBadRequest("Invalid rating.")

    presentation_token = request.POST.get("presentation_token", "")
    with transaction.atomic():
        session = _locked_review_session(request.user)
        scope, _ = _resolved_review_scope(request, session)
        retired_response = _retired_review_response(scope)
        if retired_response is not None:
            return retired_response
        if (
            not presentation_token
            or session is None
            or session.current_card_id != card_id
            or session.scope != scope
            or not secrets.compare_digest(
                session.presentation_token.encode(),
                presentation_token.encode(),
            )
        ):
            conflict = {
                "error": "Cette carte a déjà été traitée ou remplacée.",
                "code": "stale_presentation",
                "current_card_id": session.current_card_id,
            }
            if (
                session.current_card_id == card_id
                and session.scope == scope
                and session.presentation_token
            ):
                conflict["presentation_token"] = session.presentation_token
            return JsonResponse(
                conflict,
                status=409,
            )

        card = get_object_or_404(
            _eligible_session_cards(scope, request.user).select_for_update(),
            pk=card_id,
            user=request.user,
        )
        if scope.get("kind") in FOCUSED_REVIEW_KINDS:
            seen = list(session.revisit_seen_card_ids or [])
            if card.id not in seen:
                seen.append(card.id)
            session.revisit_seen_card_ids = seen
        session.current_card = None
        session.presentation_token = ""
        _, review_log = apply_review(
            card,
            rating,
            elapsed_ms=elapsed_ms,
            return_log=True,
        )
        session.previous_card = card
        session.previous_review = review_log
        session.save(
            update_fields=[
                "current_card",
                "previous_card",
                "previous_review",
                "revisit_seen_card_ids",
                "presentation_token",
                "updated_at",
            ]
        )
        if action == "revisit" or (not action and rating == Rating.AGAIN):
            card.needs_revisit = True
            card.revisit_added_at = timezone.now()
            card.save(update_fields=["needs_revisit", "revisit_added_at"])
        elif action == "correct" or (not action and rating == Rating.GOOD):
            card.needs_revisit = False
            card.revisit_added_at = None
            card.save(update_fields=["needs_revisit", "revisit_added_at"])

        state = _queue_state_locked(scope, request, session)
    state["can_undo"] = True
    state["action"] = action or str(rating)
    return JsonResponse(state)


@require_POST
def review_undo(request):
    """Revert this session's exact previous review and re-present its card."""
    with transaction.atomic():
        session = _locked_review_session(request.user)
        scope, _ = _resolved_review_scope(request, session)
        retired_response = _retired_review_response(scope)
        if retired_response is not None:
            return retired_response
        if session.scope != scope:
            return JsonResponse(
                {"error": "Cette session de révision a changé."},
                status=409,
            )
        card = None
        if session.previous_review_id and session.previous_card_id:
            get_object_or_404(
                _eligible_session_cards(scope, request.user, previous=True),
                pk=session.previous_card_id,
                user=request.user,
            )
            try:
                card = undo_last(
                    request.user,
                    log_id=session.previous_review_id,
                    card_id=session.previous_card_id,
                )
            except ProjectionUndoError:
                return JsonResponse(
                    {"error": "Cette révision précède le nouveau regroupement. Elle reste consultable dans l'historique du sujet."},
                    status=409,
                )
        if card is None:
            state = _queue_state_locked(scope, request, session)
            state["can_undo"] = False
            state["undone"] = False
            return JsonResponse(state)
        session.previous_card = None
        session.previous_review = None
        state = _card_state_locked(card, scope, request, session)
    state["can_undo"] = False
    state["undone"] = True
    return JsonResponse(state)


def _canonical_prompts_by_response(response_ids) -> dict:
    """Each response's canonical prompt, with its task, in one query.

    Matches ``Response.canonical_prompt`` row for row: the prompts arrive in
    the model's own order, so the first one kept per response is the one the
    property's ``.first()`` returns.
    """
    ids = list(response_ids)
    if not ids:
        return {}
    prompts = {}
    for prompt in lean_prompt_rows(
        Prompt.objects.filter(
            response_id__in=ids,
            is_active=True,
            is_canonical=True,
        ).select_related("theme__task__part")
    ):
        prompts.setdefault(prompt.response_id, prompt)
    return prompts


def revisit_list(request, part_slug=None, task_slug=None):
    """Persistent list of cards marked with the Revisit review action."""
    if part_slug == "ee":
        raise Http404
    if bool(task_slug) and not part_slug:
        raise Http404
    task = _route_task(part_slug, task_slug) if task_slug else None
    part = (
        task.part
        if task
        else (
            get_object_or_404(ExamPart, slug=part_slug, is_active=True)
            if part_slug
            else None
        )
    )
    scope = _task_scope(task) if task else ({"part": part.slug} if part else {})
    content = (request.GET.get("content") or "").strip()
    if content in {"spine", "vocabulary", "theme_vocabulary"}:
        scope["content"] = content
    if is_retired_vocabulary_scope(scope):
        raise Http404
    revisit_scope = {**scope, "kind": "revisit"}
    revisit_cards = queue_module.scoped_cards(
        revisit_scope,
        user=request.user,
    )
    redirect_url = (
        reverse(
            "study:task_revisit_list",
            args=[task.part.slug, task.slug],
        )
        if task
        else (
            reverse("study:part_revisit_list", args=[part.slug])
            if part
            else reverse("study:revisit_list")
        )
    )
    if content:
        redirect_url += "?" + urlencode({"content": content})
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "remove":
            try:
                card_id = int(request.POST.get("card_id", ""))
            except (TypeError, ValueError):
                return HttpResponseBadRequest("Invalid card.")
            revisit_cards.filter(pk=card_id).update(
                needs_revisit=False,
                revisit_added_at=None,
            )
        elif action == "clear":
            revisit_cards.update(
                needs_revisit=False,
                revisit_added_at=None,
            )
        else:
            return HttpResponseBadRequest("Invalid action.")
        return redirect(redirect_url)

    cards = list(
        revisit_cards
        .select_related(
            "response__theme",
            "response__family",
            "phrase__category",
            "phrase__vocabulary_theme__task__part",
        )
        .prefetch_related(
            "phrase__source_prompts__theme__task__part",
            "phrase__source_questions__test",
        )
        .order_by("revisit_added_at", "id")
    )
    # The title and the link of a response row both need its canonical prompt
    # and that prompt's task, which used to be five queries per row.
    canonical_prompts = _canonical_prompts_by_response(
        {card.response_id for card in cards if card.response_id}
    )
    items = []
    for card in cards:
        if card.response_id:
            canonical = canonical_prompts.get(card.response_id)
            if canonical is None:
                raise ValueError(
                    "A public response must have an active canonical prompt."
                )
            items.append(
                {
                    "card": card,
                    "kind": "Réponse",
                    "title": canonical.text,
                    "icon": card.response.theme.icon,
                    "icon_color": card.response.theme.color,
                    "meta": (
                        f"{card.response.theme.display_name} · "
                        f"{card.response.family.name}"
                    ),
                    "url": prompt_detail_url(canonical),
                }
            )
        else:
            phrase = card.phrase
            sources = [
                prompt for prompt in phrase.source_prompts.all()
                if prompt.is_active and prompt.theme.is_active
                and request.access.can_practice(prompt.theme.task)
                and not is_retired_vocabulary_task(
                    prompt.theme.task.part.slug, prompt.theme.task.slug,
                    theme_only=phrase.tier == PhraseTier.THEME,
                )
            ]
            source_prompt = next(
                (
                    prompt for prompt in sources
                    if (not part or prompt.theme.task.part_id == part.pk)
                    and (not task or prompt.theme.task_id == task.pk)
                ),
                sources[0] if sources else None,
            )
            if phrase.tier == PhraseTier.COMPREHENSION:
                source_question = next(
                    (question for question in phrase.source_questions.all() if question.test.mode in request.access.modes),
                    None,
                )
                item_url = (
                    comprehension_vocabulary_url(test=source_question.test)
                    + f"#phrase-{phrase.phrase_id}"
                    if source_question
                    else reverse("study:comprehension_hub")
                )
            elif phrase.tier == PhraseTier.SUBJECT:
                item_url = (
                    prompt_detail_url(source_prompt)
                    + "#subject-vocabulary"
                    if source_prompt
                    else reverse("study:expression")
                )
            elif phrase.vocabulary_theme_id:
                theme = phrase.vocabulary_theme
                if not request.access.can_practice(theme.task) or is_retired_vocabulary_task(
                    theme.task.part.slug, theme.task.slug, theme_only=phrase.tier == PhraseTier.THEME,
                ):
                    item_url = (
                        prompt_detail_url(source_prompt) if source_prompt
                        else reverse("study:expression")
                    )
                else:
                    item_url = (
                        reverse(
                            "study:task_vocabulary_theme",
                            args=[
                                theme.task.part.slug,
                                theme.task.slug,
                                theme.slug,
                            ],
                        )
                        + f"#phrase-{phrase.phrase_id}"
                    )
            else:
                item_url = (
                    reverse(
                        "study:task_vocabulary_category",
                        args=[
                            source_prompt.theme.task.part.slug,
                            source_prompt.theme.task.slug,
                            phrase.category.slug,
                        ],
                    )
                    + f"#phrase-{phrase.phrase_id}"
                    if source_prompt
                    else reverse("study:expression")
                )
            items.append(
                {
                    "card": card,
                    "kind": "Vocabulaire",
                    "title": phrase.expression,
                    "meta": phrase.english_cue,
                    "url": item_url,
                }
            )
    response_items = [item for item in items if item["kind"] == "Réponse"]
    phrase_items = [item for item in items if item["kind"] == "Vocabulaire"]
    revisit_groups = [
        {
            "title": "Réponses argumentées",
            "description": "Positions et arguments à consolider",
            "items": response_items,
        },
        {
            "title": "Expressions & vocabulaire",
            "description": "Tournures et nuances à remémoriser",
            "items": phrase_items,
        },
    ]
    return render(
        request,
        "study/review/revisit_list.html",
        {
            "part": part,
            "task": task,
            "items": items,
            "revisit_groups": [
                group for group in revisit_groups if group["items"]
            ],
            "revisit_count": len(items),
            "review_url": review_url(revisit_scope),
            "content": content,
        },
    )
