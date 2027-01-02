"""Compréhension écrite/orale test-taking views."""

from __future__ import annotations

import copy
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from math import ceil

from django.contrib.auth import (
    get_user_model,
)
from django.contrib.postgres.expressions import ArraySubquery
from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.db.models import Case, Count, Exists, OuterRef, Prefetch, Q, Subquery, Sum, When, prefetch_related_objects
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, JSONArray
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.vary import vary_on_headers

from ..models import (
    Annotation,
    AnnotationKind,
    ComprehensionAnswer,
    ComprehensionAttempt,
    ComprehensionAttemptStatus,
    ComprehensionChoice,
    ComprehensionMode,
    ComprehensionQuestion,
    ComprehensionQuestionOverride,
    ComprehensionQuestionStudy,
    ComprehensionTest,
    ComprehensionTestCompletion,
    Phrase,
    PhraseTier,
    SubjectRetry,
)
from study.accounts.access import access_for, require_attempt_access
from study.accounts.permissions import is_account_admin
from study.accounts.services import acquire_study_data_lock
from study.audio import listening
from study.catalogue import registry
from study.catalogue.loader import FIRST_CUSTOM_TEST
from study.db.querysets import custom_comprehension_tests, listening_attempt_page
from study.expression.subject_retries import subject_retry_key
from study.review.progress import progress_summary
from .simulation import comprehension_picker_context, saved_session_context

COMPREHENSION_GROUP_SIZE = 5
VISIBLE_TEST = Q(number__lt=FIRST_CUSTOM_TEST) | Q(is_published=True)
VISIBLE_RELATED_TEST = Q(test__number__lt=FIRST_CUSTOM_TEST) | Q(test__is_published=True)
SIMULATION_MINUTES = {ComprehensionMode.ECRITE: 60, ComprehensionMode.ORALE: 35}
COMPREHENSION_POINT_BANDS = (
    (1, 4, 3), (5, 10, 9), (11, 19, 15), (20, 29, 21), (30, 35, 26), (36, 39, 33),
)
COMPREHENSION_POINTS = {
    number: points
    for first, last, points in COMPREHENSION_POINT_BANDS
    for number in range(first, last + 1)
}
COMPREHENSION_CEFR_BANDS = (
    (600, "C2"), (500, "C1"), (400, "B2"), (300, "B1"), (200, "A2"), (101, "A1"), (0, "A1 non atteint"),
)

COMPREHENSION_GROUP_LABELS = {
    ComprehensionMode.ECRITE: "Batch",
    ComprehensionMode.ORALE: "Batch",
}

QUESTION_BOOKMARK_LABELS = {
    ComprehensionMode.ECRITE: {
        "label": "à étudier", "add": "Ajouter à étudier", "remove": "Retirer de l’étude",
    },
    ComprehensionMode.ORALE: {
        "label": "à refaire", "add": "Ajouter aux questions à refaire", "remove": "Retirer des questions à refaire",
    },
}


COMPREHENSION_ROUTE_NAMES = {
    ComprehensionMode.ECRITE: {
        "overview": "study:comprehension_overview",
        "test": "study:comprehension_test",
        "study": "study:comprehension_question_study",
        "review": "study:reading_quick_review",
        "simulation": "study:reading_simulation",
        "retry": "study:comprehension_retry",
        "question_marker": "study:comprehension_question_marker",
        "delete": "study:reading_session_delete",
        "vocabulary": "study:comprehension_vocabulary",
        "start": "study:comprehension_start",
        "question": "study:comprehension_question",
        "results": "study:comprehension_results",
        "completion": "study:comprehension_test_completion",
        "study_toggle": "study:comprehension_question_study_toggle",
        "study_list": "study:comprehension_study_list",
        "error_list": "study:comprehension_error_list",
    },
    ComprehensionMode.ORALE: {
        "overview": "study:comprehension_oral_overview",
        "test": "study:comprehension_oral_test",
        "study": "study:comprehension_oral_question_study",
        "review": "study:listening_quick_review",
        "simulation": "study:listening_simulation",
        "retry": "study:comprehension_oral_retry",
        "question_marker": "study:comprehension_oral_question_marker",
        "delete": "study:listening_session_delete",
        "vocabulary": "study:comprehension_oral_vocabulary",
        "start": "study:comprehension_oral_start",
        "question": "study:comprehension_oral_question",
        "results": "study:comprehension_oral_results",
        "completion": "study:comprehension_oral_test_completion",
        "study_toggle": "study:comprehension_oral_question_study_toggle",
        "study_list": "study:comprehension_oral_study_list",
        "error_list": "study:comprehension_oral_error_list",
    },
}


def _lock_comprehension_user(user):
    get_user_model().objects.select_for_update().only("pk").get(pk=user.pk)


def _question_bookmarks(user):
    saved = ComprehensionQuestionStudy.objects.filter(user=user, question_id=OuterRef("pk")).order_by()
    test = SubjectRetry.objects.filter(user=user, comprehension_test_id=OuterRef("test_id")).order_by()
    return saved, test


def _question_is_marked(user):
    """Explicit bookmarks plus tests to redo, minus individual opt-outs."""
    saved, test = _question_bookmarks(user)
    excluded = ComprehensionQuestionOverride.objects.filter(
        user=user, question_id=OuterRef("pk"), kind=ComprehensionQuestionOverride.Kind.RETRY,
    )
    return Exists(saved) | (Q(is_active=True) & Exists(test) & ~Exists(excluded))


def _bookmarked_questions(user):
    return ComprehensionQuestion.objects.filter(VISIBLE_RELATED_TEST, _question_is_marked(user))


def _incorrect_answers(user):
    # Include practice history after a reset, but never grade a live simulation.
    attempts = ComprehensionAttempt.objects.filter(
        Q(is_simulation=False) | Q(status=ComprehensionAttemptStatus.COMPLETED), user=user,
    )
    attempts = _visible_sessions(attempts, user)
    return ComprehensionAnswer.objects.filter(
        attempt__in=attempts, is_correct=False, selected_choice__isnull=False,
    )


def _comprehension_study_marked_ids(user, question_ids):
    """Return the marked question ids among ``question_ids`` in one query."""
    question_ids = [
        question_id for question_id in question_ids if question_id
    ]
    if not question_ids:
        return set()
    return set(
        _bookmarked_questions(user).filter(pk__in=question_ids).order_by().values_list("pk", flat=True)
    )


def _comprehension_study_mode_count(user, mode):
    return _bookmarked_questions(user).filter(test__mode=mode).count()


def _comprehension_study_toggle_url(mode, test_slug, number):
    return reverse(
        COMPREHENSION_ROUTE_NAMES[mode]["study_toggle"],
        args=[test_slug, number],
    )


def _comprehension_study_marker(
    *,
    mode,
    test_slug,
    question_id,
    number,
    is_to_study,
):
    """Build the template payload consumed by the shared marker partial."""
    labels = QUESTION_BOOKMARK_LABELS[mode]
    return {
        "toggle_url": _comprehension_study_toggle_url(mode, test_slug, number),
        "question_id": question_id,
        "question_number": number,
        "test_slug": test_slug,
        "mode": mode,
        "marked": is_to_study,
        "labels": labels,
        "action": labels["remove" if is_to_study else "add"],
    }


def _prepare_comprehension_test(test):
    routes = COMPREHENSION_ROUTE_NAMES[test.mode]
    test.overview_route = routes["overview"]
    test.detail_route = routes["test"]
    test.study_route = routes["study"]
    test.review_route = routes["review"]
    test.simulation_route = routes["simulation"]
    test.simulation_minutes = SIMULATION_MINUTES[test.mode]
    test.retry_route = routes["retry"]
    test.question_marker_route = routes["question_marker"]
    retry_type = "reading-test" if test.mode == ComprehensionMode.ECRITE else "listening-test"
    test.retry_key = subject_retry_key(retry_type, test.pk)
    test.start_route = routes["start"]
    test.question_route = routes["question"]
    test.results_route = routes["results"]
    test.completion_route = routes["completion"]
    test.study_list_route = routes["study_list"]
    test.error_list_route = routes["error_list"]
    test.bookmark_label = QUESTION_BOOKMARK_LABELS[test.mode]["label"]
    test.mode_title = f"Compréhension {test.get_mode_display().lower()}"
    return test


def _attach_comprehension_test_progress(
    test,
    *,
    explicitly_completed,
    has_activity,
):
    test.explicitly_completed = explicitly_completed
    test.has_activity = has_activity
    test.progress = progress_summary(
        total=1,
        started=has_activity,
        completed=explicitly_completed,
    )
    test.is_accessible = (
        (test.is_active and test.is_published)
        or has_activity
        or explicitly_completed
    )
    return test


def _related_count(rows, field):
    counts = rows.filter(**{field: OuterRef("pk")}).order_by().values(field).annotate(total=Count("*"))
    return Coalesce(Subquery(counts.values("total")), 0)


def _weighted_practice_score(earned, total):
    score = {"earned": earned, "total": total, "percentage": round(100 * earned / total)}
    if total == 699:
        score["level"] = next(level for minimum, level in COMPREHENSION_CEFR_BANDS if earned >= minimum)
        score["band"] = "low" if earned < 300 else "mid" if earned < 450 else "high"
    return score


def _with_practice_points(attempts):
    # A completed practice has one answer per pinned question, including reveals.
    # Question numbers are part of the import key, so summaries need no notebook JSON.
    weight = Case(*(
        When(question__number__range=(first, last), then=points)
        for first, last, points in COMPREHENSION_POINT_BANDS
    ))
    totals = ComprehensionAnswer.objects.filter(attempt_id=OuterRef("pk")).order_by().values("attempt_id").annotate(
        answer_count=Count("*"),
        points=JSONArray(Sum(weight, filter=Q(is_correct=True), default=0), Sum(weight)),
    ).filter(answer_count=OuterRef("total_questions"))
    return attempts.annotate(point_totals=Case(
        When(status=ComprehensionAttemptStatus.COMPLETED, is_simulation=False, then=Subquery(totals.values("points"))),
    ))


def _practice_score(attempt):
    if not attempt or attempt.is_simulation or attempt.status != ComprehensionAttemptStatus.COMPLETED:
        return None
    if not attempt.point_totals:
        return {"percentage": attempt.percentage}
    return _weighted_practice_score(*attempt.point_totals)


def _comprehension_card_rows(tests, attempts, *, detail, simulations_only):
    """Keep only live sessions and the latest practice result, never the whole history."""
    active = ComprehensionAttemptStatus.IN_PROGRESS
    completed = ComprehensionAttemptStatus.COMPLETED
    sessions = attempts.filter(is_simulation=simulations_only)
    if detail:
        tests = tests.annotate(session_count=_related_count(sessions, "test_id"))
    if simulations_only:
        if not detail:
            exams = sessions.filter(status__in=(active, completed))
            tests = tests.annotate(
                simulation_count=_related_count(exams, "test_id"),
                latest_simulation_at=Subquery(exams.filter(test_id=OuterRef("pk")).values("started_at")[:1]),
            )
        return tests.prefetch_related(Prefetch(
            "attempts", queryset=sessions.filter(status=active).defer("content_snapshot"), to_attr="user_attempts",
        ))

    practice = sessions.filter(test_id=OuterRef("pk"), counts_for_progress=True)
    # An older practice may have been resumed and finished most recently.
    finished = practice.filter(status=completed).order_by(
        Coalesce("completed_at", "started_at").desc(), "-pk",
    )
    if detail:
        unfinished = practice.filter(status__in=(active, ComprehensionAttemptStatus.ABANDONED))
        tests = tests.annotate(
            has_live_attempt=Exists(attempts.filter(test_id=OuterRef("pk"), status=active)),
            unfinished_id=Subquery(unfinished.order_by("-updated_at", "-pk").values("pk")[:1]),
        )
    tests = list(tests.annotate(
        has_practice=Exists(practice),
        latest_id=Subquery(finished.values("pk")[:1]),
    ))
    summary_ids = {test.latest_id for test in tests if test.latest_id}
    selected = Q(pk__in=summary_ids)
    if not detail or any(test.has_live_attempt for test in tests):
        selected |= Q(status=active)
    rows = _with_practice_points(attempts.filter(selected).defer("content_snapshot"))
    if detail and any(test.has_live_attempt for test in tests):
        rows = listening_attempt_page(rows).annotate(
            practice_mode=Case(When(status=active, is_simulation=False, then=KT("content_snapshot__practice_mode"))),
        )
    rows = rows.annotate(answer_total=Case(
        When(status=active, is_simulation=False, then=_related_count(ComprehensionAnswer.objects.all(), "attempt_id")),
        default=0,
    ))
    prefetch_related_objects(tests, Prefetch("attempts", queryset=rows, to_attr="user_attempts"))
    return tests


def _visible_sessions(attempts, user):
    access = access_for(user)
    if len(access.simulation_modes) == len(ComprehensionMode.values):
        return attempts
    return attempts.filter(Q(is_simulation=False) | Q(test__mode__in=access.simulation_modes))


def _comprehension_test_cards(
    user,
    *,
    mode=None,
    published_only=False,
    slug=None,
    group_number=None,
    simulations_only=False,
    detail_path=None,
):
    """Test rows with this learner's attempts and progress attached.

    ``slug`` narrows the whole pass to one test — its attempts, its answer
    counts and its completion — instead of building every test's card so the
    caller can pick one out of the list.
    """
    attempts = _visible_sessions(ComprehensionAttempt.objects.filter(user=user), user)
    # Joining both histories here multiplies each question by every learner's
    # attempts and completions before the counts are computed.
    tests = ComprehensionTest.objects.all()
    if not simulations_only or not published_only:
        tests = tests.annotate(
            explicitly_completed=Exists(
                ComprehensionTestCompletion.objects.filter(user=user, test_id=OuterRef("pk"))
            ),
        )
    if published_only:
        tests = tests.filter(is_active=True, is_published=True)
    else:
        tests = tests.filter(
            VISIBLE_TEST,
            Q(is_active=True) | Q(explicitly_completed=True) | Exists(attempts.filter(test_id=OuterRef("pk")))
        )
    if mode:
        tests = tests.filter(mode=mode)
    if slug:
        tests = tests.filter(slug=slug)
    if group_number is not None:
        end = group_number * COMPREHENSION_GROUP_SIZE
        tests = tests.filter(number__range=(end - COMPREHENSION_GROUP_SIZE + 1, end))
    oral = mode == ComprehensionMode.ORALE
    tests = tests.order_by("mode", "order", "number").annotate(
        marked_for_retry=Exists(SubjectRetry.objects.filter(user=user, comprehension_test_id=OuterRef("pk"))),
    )
    tests = tests.annotate(
        active_question_count=_related_count(ComprehensionQuestion.objects.filter(is_active=True), "test_id"),
    )
    if not simulations_only and not slug and group_number is None:
        tests = tests.annotate(has_vocabulary=Exists(Phrase.objects.filter(
            is_active=True, tier=PhraseTier.COMPREHENSION, source_questions__test_id=OuterRef("pk"),
        )))
    if not simulations_only and (slug or not oral):
        tests = tests.annotate(study_marked_count=_related_count(_bookmarked_questions(user), "test_id"))
    if detail_path:
        tests = tests.annotate(has_highlights=Exists(Annotation.objects.filter(
            user=user, source_path=detail_path[:500], kind=AnnotationKind.HIGHLIGHT, hidden_on_source=False,
        )))
        if connections[tests.db].vendor == "postgresql":
            tests = tests.annotate(navigation=ArraySubquery(
                _published_tests(mode).values(item=JSONArray("slug", "title")),
            ))
    tests = list(_comprehension_card_rows(tests, attempts, detail=bool(slug), simulations_only=simulations_only))
    for test in tests:
        _prepare_comprehension_test(test)
        test.active_simulation = next((
            attempt for attempt in test.user_attempts
            if attempt.is_simulation and attempt.status == ComprehensionAttemptStatus.IN_PROGRESS
        ), None)
        if test.active_simulation and _expire_simulation(test.active_simulation, test.mode):
            test.active_simulation = None
        if simulations_only:
            continue
        current_attempts = [
            attempt for attempt in test.user_attempts if attempt.counts_for_progress and not attempt.is_simulation
        ]
        test.active_attempt = next(
            (
                attempt
                for attempt in current_attempts
                if attempt.status == ComprehensionAttemptStatus.IN_PROGRESS
            ),
            None,
        )
        completed = [attempt for attempt in current_attempts if attempt.status == ComprehensionAttemptStatus.COMPLETED]
        test.latest_attempt = completed[0] if completed else None
        test.practice_score = _practice_score(test.latest_attempt)
        test.active_answered_count = (
            test.active_attempt.answer_total if test.active_attempt else 0
        )
        test.attempt_question_count = (
            test.active_attempt.total_questions
            if test.active_attempt
            else test.active_question_count
        )
        _attach_comprehension_test_progress(
            test,
            explicitly_completed=test.explicitly_completed,
            has_activity=test.has_practice,
        )
        test.resume_attempt = test.active_simulation
        if not test.resume_attempt and (test.active_answered_count or not test.explicitly_completed):
            test.resume_attempt = test.active_attempt
    return tests


@require_POST
@transaction.atomic
def custom_tests_publication(request):
    if not is_account_admin(request.user):
        raise PermissionDenied
    modes = request.POST.getlist("mode")
    if len(modes) != 1 or modes[0] not in ComprehensionMode.values or request.POST.getlist("publish") not in (["0"], ["1"]):
        return HttpResponseBadRequest("État de publication invalide.")
    acquire_study_data_lock()
    custom_comprehension_tests().filter(mode=modes[0]).update(is_published=request.POST["publish"] == "1")
    return redirect(_comprehension_safe_next(request) or "study:comprehension_hub")


@require_GET
def comprehension_hub(request):
    oral_available = ComprehensionTest.objects.filter(
        mode=ComprehensionMode.ORALE, is_active=True, is_published=True,
    ).exists()
    return render(
        request,
        "study/comprehension/comprehension_hub.html",
        {"oral_available": oral_available},
    )


def _comprehension_group_number(test_number):
    return ((test_number - 1) // COMPREHENSION_GROUP_SIZE) + 1


def _comprehension_group_label(number):
    return "Custom" if number >= _comprehension_group_number(FIRST_CUSTOM_TEST) else f"Batch {number}"


def _comprehension_groups(tests):
    groups = []
    for number in sorted({_comprehension_group_number(test.number) for test in tests if test.is_accessible}):
        start = ((number - 1) * COMPREHENSION_GROUP_SIZE) + 1
        end = start + COMPREHENSION_GROUP_SIZE - 1
        group_tests = [
            test
            for test in tests
            if start <= test.number <= end
        ]
        published = [
            test
            for test in group_tests
            if test.is_active and test.is_published
        ]
        published_completed_count = sum(
            test.explicitly_completed for test in published
        )
        published_started_count = sum(
            test.progress.status != "new" for test in published
        )
        history_count = sum(
            test.has_activity or test.explicitly_completed
            for test in group_tests
            if test not in published
        )
        active_attempt = next(
            (
                test.active_attempt
                for test in published
                if test.active_attempt
            ),
            None,
        )
        tests_by_number = {test.number: test for test in group_tests}
        custom = start >= FIRST_CUSTOM_TEST
        slots = [
            {
                "number": test_number,
                "test": tests_by_number.get(test_number),
            }
            for test_number in (sorted(tests_by_number) if custom else range(start, end + 1))
        ]
        if published:
            summary_count_text = (
                f"{len(published)} test"
                f"{'s' if len(published) != 1 else ''} disponible"
                f"{'s' if len(published) != 1 else ''}"
            )
            summary_status = progress_summary(
                total=len(published),
                started=published_started_count,
                completed=published_completed_count,
            )
            summary_progress_text = ""
        elif history_count:
            summary_count_text = "Historique disponible"
            summary_status = progress_summary(
                total=history_count,
                started=history_count,
                completed=0,
            )
            summary_progress_text = "En cours"
        else:
            summary_count_text = "Contenu en préparation"
            summary_status = replace(
                progress_summary(total=0, started=0, completed=0),
                status="soon",
                label="À venir",
            )
            summary_progress_text = "À venir"
        groups.append(
            {
                "number": number,
                "label": _comprehension_group_label(number),
                "custom": custom,
                "start": start,
                "end": max(tests_by_number) if custom else end,
                "tests": group_tests,
                "slots": slots,
                "available_count": len(published),
                "completed_count": sum(
                    test.explicitly_completed for test in group_tests
                ),
                "history_count": history_count,
                "active_attempt": active_attempt,
                "progress": summary_status,
                "summary_count_text": summary_count_text,
                "summary_progress_text": summary_progress_text,
            }
        )
    return groups


def _comprehension_question_snapshot(
    question,
    selected_choice=None,
    *,
    choices=None,
):
    choices = choices if choices is not None else question.choices.all()
    choices = [
        {
            "id": choice.pk,
            "letter": choice.letter,
            "text_fr": choice.text_fr,
            "text_en": choice.text_en,
            "rationale": choice.rationale,
            "is_correct": choice.is_correct,
        }
        for choice in choices
    ]
    snapshot = {
        "id": question.pk,
        "content_key": question.content_key,
        "number": question.number,
        "passage_fr": question.passage_fr,
        "passage_en": question.passage_en,
        "prompt_fr": question.prompt_fr,
        "prompt_en": question.prompt_en,
        "correct_explanation": question.correct_explanation,
        "choices": choices,
        "selected_letter": selected_choice.letter if selected_choice else "",
    }
    if question.reading:
        snapshot["reading"] = question.reading
    elif question.listening:
        snapshot["listening"] = question.listening
    return snapshot


def _test_questions(test):
    return (
        test.questions.filter(is_active=True)
        .prefetch_related(
            Prefetch(
                "choices",
                queryset=ComprehensionChoice.objects.filter(is_active=True),
            )
        )
        .order_by("number")
    )


def _build_comprehension_test_snapshot(test):
    return {
        "questions": [
            _comprehension_question_snapshot(question)
            for question in _test_questions(test)
        ]
    }


def _valid_snapshot_question(question, *, page=False):
    if (
        not isinstance(question, dict) or type(question.get("id")) is not int
        or question["id"] <= 0 or type(question.get("number")) is not int
    ):
        return False
    if page and "choices" not in question:
        return True
    choices = question.get("choices")
    return isinstance(choices, list) and bool(choices) and all(
        isinstance(choice, dict) and "id" in choice and "letter" in choice and "is_correct" in choice
        for choice in choices
    )


def _comprehension_snapshot_questions(snapshot):
    if isinstance(snapshot, dict):
        questions = snapshot.get("questions")
        if (
            isinstance(questions, list)
            and questions
            and all(_valid_snapshot_question(question) for question in questions)
        ):
            # Older listening attempts stored questions in reverse notebook order.
            return sorted(questions, key=lambda question: question["number"])
    return None


def _comprehension_attempt_questions(attempt):
    if not hasattr(attempt, "question_page") or "content_snapshot" not in attempt.get_deferred_fields():
        questions = _comprehension_snapshot_questions(attempt.content_snapshot)
        if questions is not None:
            return questions

    # Another request may have pinned the snapshot since this attempt was loaded.
    with transaction.atomic():
        locked_attempt = get_object_or_404(
            ComprehensionAttempt.objects.select_for_update(),
            pk=attempt.pk,
            user_id=attempt.user_id,
        )
        questions = _comprehension_snapshot_questions(
            locked_attempt.content_snapshot
        )
        if questions is None:
            questions = _restore_comprehension_attempt_snapshot(locked_attempt)
        attempt.content_snapshot = locked_attempt.content_snapshot
        attempt.total_questions = locked_attempt.total_questions
        return questions


def _attempt_page_questions(attempt):
    page = getattr(attempt, "question_page", None)
    if page and all(_valid_snapshot_question(item, page=True) for item in page):
        return sorted(page, key=lambda item: item["number"])
    return _comprehension_attempt_questions(attempt)


def _restore_comprehension_attempt_snapshot(attempt):
    answers = {
        answer.question_id: answer
        for answer in attempt.answers.select_related("selected_choice")
    }
    # Historical attempts must not gain newly imported questions.
    question_filter = Q(pk__in=answers)
    if attempt.status == ComprehensionAttemptStatus.IN_PROGRESS:
        question_filter |= Q(is_active=True)
    questions = (
        attempt.test.questions.filter(question_filter)
        .prefetch_related("choices")
        .order_by("number")
    )
    serialized = []
    for question in questions:
        answer = answers.get(question.pk)
        if answer and answer.question_snapshot:
            question_data = copy.deepcopy(answer.question_snapshot)
            question_data.setdefault("id", question.pk)
            question_data.setdefault("content_key", question.content_key)
            for choice_data, choice in zip(
                question_data.get("choices", []),
                question.choices.all(),
            ):
                choice_data.setdefault("id", choice.pk)
        else:
            available_choices = [
                choice
                for choice in question.choices.all()
                if answer or choice.is_active
            ]
            question_data = _comprehension_question_snapshot(
                question,
                answer.selected_choice if answer else None,
                choices=available_choices,
            )
        serialized.append(question_data)

    attempt.content_snapshot = {"questions": serialized}
    update_fields = ["content_snapshot"]
    if attempt.status == ComprehensionAttemptStatus.IN_PROGRESS:
        attempt.total_questions = len(serialized)
        update_fields.append("total_questions")
    attempt.save(update_fields=update_fields)
    return serialized


def _snapshot_with_selected_choice(question, selected_letter):
    snapshot = copy.deepcopy(question)
    snapshot["selected_letter"] = selected_letter
    return snapshot


def _comprehension_answer_snapshot(answer):
    snapshot = answer.question_snapshot
    if (
        isinstance(snapshot, dict)
        and snapshot.get("choices")
        and snapshot.get("number")
    ):
        return snapshot
    for question in _comprehension_attempt_questions(answer.attempt):
        if question["id"] == answer.question_id:
            return _snapshot_with_selected_choice(
                question,
                answer.selected_letter,
            )
    return _comprehension_question_snapshot(
        answer.question,
        answer.selected_choice,
    )


def _comprehension_overview_response(request, *, mode):
    oral = mode == ComprehensionMode.ORALE
    tests = _comprehension_test_cards(request.user, mode=mode, published_only=oral)
    counts = ComprehensionQuestion.objects.filter(VISIBLE_RELATED_TEST, test__mode=mode).aggregate(
        study_marked_count=Count("pk", filter=_question_is_marked(request.user)),
        error_count=Count("pk", filter=Q(pk__in=_incorrect_answers(request.user).values("question_id"))),
    )
    published = [
        test
        for test in tests
        if test.is_active and test.is_published
    ]
    return render(
        request,
        "study/comprehension/comprehension_overview.html",
        {
            "mode": mode,
            "mode_title": f"Compréhension {mode.label.lower()}",
            "bookmark": QUESTION_BOOKMARK_LABELS[mode],
            "vocabulary_route": COMPREHENSION_ROUTE_NAMES[mode]["vocabulary"],
            "groups": _comprehension_groups(tests),
            "listening": oral,
            "default_collection_view": "table",
            "has_vocabulary": any(test.has_vocabulary for test in published),
            "published_count": len(published),
            "completed_count": sum(
                test.explicitly_completed for test in published
            ),
            **counts,
            "study_list_url": reverse(COMPREHENSION_ROUTE_NAMES[mode]["study_list"]),
            "error_list_url": reverse(COMPREHENSION_ROUTE_NAMES[mode]["error_list"]),
        },
    )


@require_GET
def comprehension_overview(request):
    return _comprehension_overview_response(request, mode=ComprehensionMode.ECRITE)


@require_GET
def comprehension_oral_overview(request):
    return _comprehension_overview_response(request, mode=ComprehensionMode.ORALE)


def _comprehension_history(request, test, *, simulation):
    sessions = test.attempts.filter(user=request.user, is_simulation=simulation).only(
        "test_id", "is_simulation", "status", "started_at", "current_question", "score", "total_questions",
    ).annotate(answer_total=Case(
        When(status=ComprehensionAttemptStatus.COMPLETED, then=0),
        default=_related_count(ComprehensionAnswer.objects.all(), "attempt_id"),
    ))
    if not simulation:
        practice = [row for row in test.user_attempts if not row.is_simulation]
        if len(practice) == test.session_count:
            sessions = practice
        else:
            sessions = _with_practice_points(sessions)
    history = saved_session_context(request, sessions, lambda attempt: {
        "id": attempt.pk, "created_at": attempt.started_at, "attempt": attempt,
        "practice_score": _practice_score(attempt),
    }, total=test.session_count)
    page = history["saved_sessions_page"]
    history["delete_url"] = reverse(
        COMPREHENSION_ROUTE_NAMES[test.mode]["delete"], args=[test.slug],
        query={"seances": page.number} if page.number > 1 else None,
    )
    return history


@require_GET
@vary_on_headers("X-Requested-With")
def comprehension_simulation(request, mode):
    selected = request.GET.get("test")
    tests = _comprehension_test_cards(
        request.user, mode=mode, published_only=True, slug=selected, simulations_only=True,
    )
    available = [test for test in tests if test.active_question_count]
    context = {
        "listening": mode == ComprehensionMode.ORALE,
        "mode_title": f"Compréhension {ComprehensionMode(mode).label.lower()}",
        "simulation_minutes": SIMULATION_MINUTES[mode],
    }
    if selected:
        if not available:
            raise Http404
        test = available[0]
        return render(request, "study/comprehension/co/simulation.html", {
            **context, "test": test, **_comprehension_history(request, test, simulation=True),
        })
    for test in available:
        test.batch_number = _comprehension_group_number(test.number)
        test.batch_label = _comprehension_group_label(test.batch_number)
    context.update(comprehension_picker_context(request, available, practice_allowed=mode in request.access.modes))
    template = (
        "study/comprehension/co/partials/simulation_results.html" if request.headers.get("X-Requested-With") == "fetch"
        else "study/comprehension/co/simulation.html"
    )
    return render(request, template, context)


def _posted_attempt_id(request, field):
    values = request.POST.getlist(field)
    if len(values) != 1:
        raise Http404
    value = values[0]
    if not (0 < len(value) <= 18 and value.isascii() and value.isdecimal()):
        raise Http404
    return int(value)


@require_POST
@transaction.atomic
def comprehension_session_delete(request, test_slug, mode):
    attempt_id = _posted_attempt_id(request, "simulation")
    _lock_comprehension_user(request.user)
    attempt = get_object_or_404(
        ComprehensionAttempt.objects.select_for_update().select_related("test").defer("content_snapshot"),
        VISIBLE_RELATED_TEST,
        pk=attempt_id, user=request.user, test__slug=test_slug, test__mode=mode,
    )
    require_attempt_access(request.user, mode, simulation=attempt.is_simulation)
    attempt.delete()
    if not attempt.test.is_active or not attempt.test.is_published:
        return redirect(COMPREHENSION_ROUTE_NAMES[mode]["simulation" if attempt.is_simulation else "overview"])
    query = {}
    page = request.GET.get("seances", "")
    if page.isdecimal():
        query["seances"] = page
    if attempt.is_simulation:
        query["test"] = test_slug
        return redirect(reverse(COMPREHENSION_ROUTE_NAMES[mode]["simulation"], query=query, fragment="lv-saved-title"))
    return redirect(reverse(
        COMPREHENSION_ROUTE_NAMES[mode]["test"], args=[test_slug], query=query, fragment="lv-saved-title",
    ))


def _published_tests(mode):
    return ComprehensionTest.objects.filter(
        mode=mode, is_active=True, is_published=True,
    ).order_by("order", "number")


def _test_navigation(test, tests, route):
    choices = [
        {"label": title, "url": reverse(route, args=[slug]), "selected": slug == test.slug}
        for slug, title in tests
    ]
    index = next((i for i, choice in enumerate(choices) if choice["selected"]), None)
    if index is None:
        return {}
    return {
        "choices": choices,
        "previous": choices[index - 1] if index else None,
        "next": choices[index + 1] if index + 1 < len(choices) else None,
    }


@require_GET
def comprehension_quick_review(request, test_slug, mode):
    tests = _published_tests(mode)
    test = next((item for item in tests if item.slug == test_slug), None)
    if test is None:
        raise Http404
    oral = mode == ComprehensionMode.ORALE
    exams = {
        exam.test_id: exam for exam in _active_simulations(request.user).filter(test__mode=mode)
        if not _expire_simulation(exam, mode)
    }
    exam = exams.get(test.pk)
    if exam:
        return redirect(_comprehension_question_url(exam, exam.current_question))
    available = ((item.slug, item.title) for item in tests if item.pk not in exams)
    _prepare_comprehension_test(test)
    notebook = "listening" if oral else "listening__reading"
    return render(request, "study/comprehension/co/quick_review.html", {
        "test": test,
        "listening": oral,
        "clue_label": "Listen for" if oral else "Look for",
        "questions": test.questions.filter(is_active=True).only("test_id", "number").annotate(
            topic=KT(f"{notebook}__topic"), clues=KT(f"{notebook}__clues"), tip=KT(f"{notebook}__tip"),
        ).order_by("number"),
        **_test_navigation(test, available, test.review_route),
    })


def _comprehension_group_detail_response(request, *, mode, group_number):
    if group_number < 1:
        raise Http404
    tests = _comprehension_test_cards(
        request.user, mode=mode, published_only=mode == ComprehensionMode.ORALE, group_number=group_number,
    )
    groups = _comprehension_groups(tests)
    if not groups:
        raise Http404
    routes = COMPREHENSION_ROUTE_NAMES[mode]
    return render(
        request,
        "study/comprehension/comprehension_group.html",
        {
            "group": groups[0],
            "default_collection_view": "table",
            "listening": mode == ComprehensionMode.ORALE,
            "overview_route": routes["overview"],
            "mode_label": f"Compréhension {mode.label.lower()}",
            "group_label": COMPREHENSION_GROUP_LABELS[mode],
        },
    )


@require_GET
def comprehension_group_detail(request, group_number):
    return _comprehension_group_detail_response(
        request,
        mode=ComprehensionMode.ECRITE,
        group_number=group_number,
    )


@require_GET
def comprehension_oral_group_detail(request, group_number):
    return _comprehension_group_detail_response(
        request,
        mode=ComprehensionMode.ORALE,
        group_number=group_number,
    )


def _question_topic(mode):
    return KT("listening__topic" if mode == ComprehensionMode.ORALE else "listening__reading__topic")


def _comprehension_index(test, user):
    pinned = None
    if test.active_attempt:
        pinned = {item["id"] for item in _attempt_page_questions(test.active_attempt)}
    oral = test.mode == ComprehensionMode.ORALE
    prepare = oral and listening.can_prepare(user)
    # The playlist covers the published test even when practice is limited to
    # missed questions. A pinned attempt may also include archived questions.
    visible = Q(is_active=True) if pinned is None else Q(pk__in=pinned)
    if prepare and pinned is not None:
        visible |= Q(is_active=True)
    rows = test.questions.filter(visible).annotate(
        topic=_question_topic(test.mode),
        is_to_study=_question_is_marked(user),
        completion_overridden=Exists(ComprehensionQuestionOverride.objects.filter(
            user=user, question_id=OuterRef("pk"), kind=ComprehensionQuestionOverride.Kind.COMPLETED,
        )),
    ).order_by("number")
    if prepare:
        questions, audio_state = listening.preparation_index(rows, test.pk)
    else:
        questions, audio_state = list(rows.only("test_id", "number")), None
    if pinned is not None:
        questions = [q for q in questions if q.pk in pinned]
    for question in questions:
        question.explicitly_completed = test.explicitly_completed != question.completion_overridden
    return questions, audio_state


def _question_index_item(test, question, *, marked, available=True, attempt=None):
    url = ""
    if attempt:
        url = reverse(test.question_route, args=[test.slug, attempt.pk, question.number])
    elif available:
        url = _comprehension_study_url(test.mode, test.slug, question.number)
    return {
        "question": question,
        "is_available": available,
        "study_url": url,
        "is_to_study": marked,
        "study_marker": _comprehension_study_marker(
            mode=test.mode, test_slug=test.slug, question_id=question.pk, number=question.number, is_to_study=marked,
        ),
    }


@require_GET
def comprehension_test_detail(
    request,
    test_slug,
    mode=ComprehensionMode.ECRITE,
):
    test = next(
        (
            item
            for item in _comprehension_test_cards(
                request.user,
                mode=mode,
                slug=test_slug,
                detail_path=request.get_full_path(),
            )
            if item.slug == test_slug
            and item.is_accessible
        ),
        None,
    )
    if test is None:
        raise Http404
    questions = []
    audio_state = None
    if test.is_active and test.is_published and not test.active_simulation:
        question_list, audio_state = _comprehension_index(test, request.user)
        questions = [
            _question_index_item(test, question, marked=question.is_to_study, attempt=test.active_attempt)
            for question in question_list
        ]
    midpoint = (len(questions) + 1) // 2
    history = {}
    if not test.active_simulation:
        history = _comprehension_history(request, test, simulation=False)
    navigation = getattr(test, "navigation", None)
    if navigation is None:
        navigation = _published_tests(mode).values_list("slug", "title")
    return render(
        request,
        "study/comprehension/co/test.html",
        {
            "test": test,
            "listening": mode == ComprehensionMode.ORALE,
            "questions": questions,
            "question_columns": (questions[:midpoint], questions[midpoint:]),
            **_test_navigation(test, navigation, test.detail_route),
            "empty_highlight_source": "" if getattr(test, "has_highlights", True) else request.get_full_path(),
            "listening_audio_state": audio_state,
            **history,
        },
    )


@require_POST
@transaction.atomic
def comprehension_test_completion(
    request,
    test_slug,
    mode=ComprehensionMode.ECRITE,
):
    _lock_comprehension_user(request.user)
    attempts = ComprehensionAttempt.objects.filter(user=request.user, counts_for_progress=True)
    test = get_object_or_404(
        ComprehensionTest.objects.annotate(has_activity=Exists(attempts.filter(test_id=OuterRef("pk")))),
        VISIBLE_TEST,
        slug=test_slug,
        mode=mode,
    )
    attempts = attempts.filter(test=test)
    has_activity = test.has_activity
    existing_completion = ComprehensionTestCompletion.objects.filter(
        user=request.user,
        test=test,
    )
    if (
        not (test.is_active and test.is_published)
        and not has_activity
        and not existing_completion.exists()
    ):
        raise Http404

    completed = request.POST.get("completed")
    action = request.POST.get("action", "")
    if (
        completed not in {"0", "1"} or action not in {"", "reset"}
        or (action == "reset" and completed != "0")
    ):
        if request.headers.get("X-Requested-With") == "fetch":
            return JsonResponse(
                {"error": "État de progression invalide."},
                status=400,
            )
        return HttpResponseBadRequest("État de progression invalide.")

    ComprehensionQuestionOverride.objects.filter(
        user=request.user, question__test=test, kind=ComprehensionQuestionOverride.Kind.COMPLETED,
    ).delete()
    if completed == "1":
        ComprehensionTestCompletion.objects.get_or_create(
            user=request.user,
            test=test,
        )
        explicitly_completed = True
    else:
        if action == "reset":
            attempts.filter(status=ComprehensionAttemptStatus.IN_PROGRESS).update(
                status=ComprehensionAttemptStatus.ABANDONED,
                updated_at=timezone.now(),
            )
            attempts.update(counts_for_progress=False)
            has_activity = False
        existing_completion.delete()
        explicitly_completed = False

    progress = progress_summary(
        total=1,
        started=has_activity,
        completed=explicitly_completed,
    )
    if request.headers.get("X-Requested-With") == "fetch":
        return JsonResponse(
            {
                "test_id": test.pk,
                "completed": explicitly_completed,
                "test": {
                    "status": progress.status,
                    "label": progress.label,
                },
            }
        )

    _prepare_comprehension_test(test)
    return redirect(_comprehension_safe_next(request) or reverse(test.detail_route, args=[test.slug]))


def _comprehension_safe_next(request):
    """Return a validated same-origin ``next`` target, or an empty string."""
    candidate = request.POST.get("next", "")
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return ""


@require_POST
@transaction.atomic
def comprehension_marker(request, test_slug, mode, number=None):
    test = get_object_or_404(
        ComprehensionTest, slug=test_slug, mode=mode,
        is_active=True, is_published=True,
    )
    background = request.headers.get("X-Requested-With") == "fetch"
    kind = "retry" if number is None else "completed"
    if (
        request.POST.getlist(kind) not in (["0"], ["1"])
        or {"retry", "completed"}.intersection(request.POST) != {kind}
    ):
        error = "État de progression invalide."
        return JsonResponse({"error": error}, status=400) if background else HttpResponseBadRequest(error)

    _lock_comprehension_user(request.user)
    marked = request.POST[kind] == "1"
    overrides = ComprehensionQuestionOverride.objects.filter(user=request.user, kind=kind)
    if number is None:
        if marked:
            SubjectRetry.objects.get_or_create(user=request.user, comprehension_test=test)
        else:
            SubjectRetry.objects.filter(user=request.user, comprehension_test=test).delete()
        overrides.filter(question__test=test).delete()
        if background:
            bookmarks = _bookmarked_questions(request.user).filter(test=test)
            return JsonResponse({
                "key": _prepare_comprehension_test(test).retry_key,
                "retry": marked,
                "test_slug": test.slug,
                "mode": test.mode,
                "marked_ids": list(bookmarks.order_by("number").values_list("pk", flat=True)),
                "mode_marked_count": _comprehension_study_mode_count(request.user, test.mode),
            })
    else:
        question = get_object_or_404(
            test.questions.only("test_id").annotate(test_completed=Exists(test.explicit_completions.filter(user=request.user))),
            number=number, is_active=True,
        )
        if marked == question.test_completed:
            overrides.filter(question=question).delete()
        else:
            ComprehensionQuestionOverride.objects.get_or_create(user=request.user, question=question, kind=kind)
        if background:
            return JsonResponse({"question_id": question.pk, "completed": marked})
    return redirect(_comprehension_safe_next(request) or _comprehension_test_url(test))


def _comprehension_study_url(mode, test_slug, number):
    return reverse(
        COMPREHENSION_ROUTE_NAMES[mode]["study"],
        args=[test_slug, number],
    )


@require_POST
@transaction.atomic
def comprehension_question_study_toggle(
    request,
    test_slug,
    number,
    mode=ComprehensionMode.ECRITE,
):
    """Add or remove the current learner's question bookmark.

    Archived tests and questions stay togglable so a learner can always clear a
    marker they no longer need, and every query below is scoped to the signed-in
    learner so one account can never read or change another account's markers.
    """
    question = get_object_or_404(
        ComprehensionQuestion.objects.select_related("test").only("number", "test__slug"),
        VISIBLE_RELATED_TEST,
        test__slug=test_slug,
        test__mode=mode,
        number=number,
    )
    wants_json = request.headers.get("X-Requested-With") == "fetch"

    value = request.POST.get("study")
    if value not in {"0", "1"}:
        if wants_json:
            return JsonResponse(
                {"error": "État d’étude invalide."},
                status=400,
            )
        return HttpResponseBadRequest("État d’étude invalide.")

    _lock_comprehension_user(request.user)
    exception = {
        "user": request.user, "question": question, "kind": ComprehensionQuestionOverride.Kind.RETRY,
    }
    if value == "0" and SubjectRetry.objects.filter(user=request.user, comprehension_test_id=question.test_id).exists():
        ComprehensionQuestionOverride.objects.get_or_create(**exception)
    else:
        ComprehensionQuestionOverride.objects.filter(**exception).delete()
    if value == "1":
        ComprehensionQuestionStudy.objects.get_or_create(
            user=request.user,
            question=question,
        )
        is_to_study = True
    else:
        ComprehensionQuestionStudy.objects.filter(
            user=request.user,
            question=question,
        ).delete()
        is_to_study = False

    if wants_json:
        counts = _bookmarked_questions(request.user).filter(test__mode=mode).aggregate(
            mode_marked_count=Count("pk"),
            test_marked_count=Count("pk", filter=Q(test_id=question.test_id)),
        )
        return JsonResponse(
            {
                "question_id": question.pk,
                "question_number": question.number,
                "is_to_study": is_to_study,
                "mode": mode,
                "test_slug": question.test.slug,
                **counts,
            }
        )

    return redirect(
        _comprehension_safe_next(request)
        or _comprehension_study_url(mode, question.test.slug, question.number)
    )


@require_GET
def comprehension_study_list(request, mode, errors=False):
    routes = COMPREHENSION_ROUTE_NAMES[mode]
    bookmark = QUESTION_BOOKMARK_LABELS[mode]
    if errors:
        questions = ComprehensionQuestion.objects.filter(
            VISIBLE_RELATED_TEST, submitted_answers__in=_incorrect_answers(request.user),
        ).annotate(error_count=Count("submitted_answers"), is_to_study=_question_is_marked(request.user))
    else:
        saved, retry = _question_bookmarks(request.user)
        questions = _bookmarked_questions(request.user).annotate(
            bookmarked_at=Coalesce(Subquery(saved.values("created_at")), Subquery(retry.values("created_at"))),
        )
    exams = _active_simulations(request.user).filter(test_id=OuterRef("test_id"))
    questions = questions.filter(test__mode=mode).select_related("test").only("test", "number", "is_active").annotate(
        topic=Case(When(~Exists(exams), then=_question_topic(mode))),
    ).order_by("test__order", "test__number", "test_id", "number")
    groups = []
    for question in questions:
        test = question.test
        available = test.is_active and test.is_published
        if not groups or groups[-1]["test"] != test:
            groups.append({
                "test": test,
                "is_available": available,
                "test_url": reverse(routes["test"], args=[test.slug]) if available else "",
                "items": [],
            })
        groups[-1]["items"].append(_question_index_item(
            test, question, marked=not errors or question.is_to_study, available=available and question.is_active,
        ))

    return render(request, "study/comprehension/comprehension_study_list.html", {
        "mode": mode,
        "mode_title": f"Compréhension {ComprehensionMode(mode).label.lower()}",
        "listening": mode == ComprehensionMode.ORALE,
        "bookmark": bookmark,
        "errors": errors,
        "list_title": "Mes erreurs" if errors else f"Questions {bookmark['label']}",
        "overview_route": routes["overview"],
        "other_list_route": routes["study_list" if errors else "error_list"],
        "groups": groups,
        "error_count" if errors else "marked_count": len(questions),
    })


def _wants_feedback(request):
    return request.method == "POST" and request.headers.get("X-Requested-With") == "fetch"


def _reading_transcriptions(questions):
    """Render known image snapshots as text without changing the saved attempt or its grading."""
    matches = {}
    for saved in questions:
        image = saved.get("reading", {}).get("image")
        if not image or not saved.get("id"):
            continue
        correct = [choice["letter"] for choice in saved["choices"] if choice["is_correct"]]
        if len(correct) != 1:
            continue
        source = (saved.get("content_key"), image, saved.get("prompt_fr"), correct[0])
        match = registry.legacy_reading_cards().get(source)
        if match:
            key, digest = match
            matches[key] = (saved, correct[0], digest)

    transcriptions = {}
    if not matches:
        return transcriptions
    rows = ComprehensionQuestion.objects.filter(
        content_key__in=matches, choices__is_correct=True, choices__is_active=True,
    ).order_by().values_list(
        "content_key", "passage_fr", "prompt_fr", "listening__reading", "choices__letter", "choices__text_fr",
    )
    for key, passage, prompt, reading, letter, answer in rows:
        saved, expected_letter, digest = matches[key]
        if letter != expected_letter or registry.reading_card_digest(passage, prompt, answer) != digest:
            continue
        evidence = reading.get("evidence") if reading else None
        if not isinstance(evidence, list) or "".join(text for text, _ in evidence) != passage:
            continue
        transcriptions[saved["id"]] = {
            **saved, "passage_fr": passage,
            "reading": {"layout": reading.get("layout"), "evidence": evidence},
        }
    return transcriptions


def _comprehension_question_response(request, context):
    attempt = context.get("attempt")
    question = context["question"]
    test = context["test"]
    oral = test.mode == ComprehensionMode.ORALE
    context["listening"] = oral
    notebook = "listening" if oral else "reading"
    context["notebook"] = question.get(notebook, {}) if attempt else getattr(question, notebook)
    if attempt and not oral and context["notebook"].get("image"):
        context["question"] = _reading_transcriptions([question]).get(question.get("id"), question)
    if attempt:
        context["question_points"] = COMPREHENSION_POINTS[question["number"]]
    context["next_action"] = "Question suivante" if context.get("answer") or context.get("quick_review") else "Passer"
    for direction in ("previous", "next"):
        number = context.get(f"{direction}_number")
        if number is None:
            continue
        if attempt:
            url = _comprehension_correction_url(attempt, number)
        else:
            url = _comprehension_study_url(test.mode, test.slug, number)
            if context["quick_review"]:
                url += "?review=1"
        context[direction] = {"url": url, "label": f"Q{number}"}
    if context.get("quick_review"):
        context["return_link"] = {
            "url": reverse(test.review_route, args=[test.slug], fragment=f"q{question.number}"),
            "label": "Quick review",
        }
    elif attempt and attempt.status == ComprehensionAttemptStatus.COMPLETED:
        context["return_link"] = {"url": _comprehension_results_url(attempt), "label": "Voir mes résultats", "icon": "eye"}
    elif not attempt and not context["next_number"]:
        context["return_link"] = {"url": _comprehension_test_url(test), "label": "Retour au test"}

    feedback = context.get("answer") and _wants_feedback(request)
    if feedback:
        # Keep the player mounted; reading cards gain their evidence on reveal.
        context["feedback_template"] = "study/comprehension/co/partials/feedback_base.html"
    elif oral and not attempt:
        context["listening_audio"] = listening.players([question], user=request.user).get(question.pk)
    elif oral and not attempt.is_simulation:
        context["listening_audio"] = listening.snapshot_players([question], user=request.user).get(question["id"])
    response = render(
        request, "study/comprehension/co/question.html", context,
        status=400 if context.get("answer_error") else 200,
    )
    if feedback and attempt:
        response["Content-Location"] = _comprehension_correction_url(attempt, question["number"])
    return response


@require_http_methods(["GET", "POST"])
@vary_on_headers("X-Requested-With")
def comprehension_question_study(
    request,
    test_slug,
    number,
    mode=ComprehensionMode.ECRITE,
):
    quick_review = request.GET.get("review") == "1"
    test = _prepare_comprehension_test(get_object_or_404(_published_tests(mode), slug=test_slug))
    sessions = test.attempts.filter(user=request.user, status=ComprehensionAttemptStatus.IN_PROGRESS)
    sessions = _visible_sessions(sessions, request.user)
    sessions = sessions.filter(is_simulation=True).defer("content_snapshot") if quick_review else listening_attempt_page(sessions)
    practice = None
    for attempt in sessions:
        if attempt.is_simulation:
            if not _expire_simulation(attempt, mode):
                return redirect(_comprehension_question_url(attempt, attempt.current_question))
        elif attempt.counts_for_progress:
            practice = attempt
    if practice and any(item["number"] == number for item in _attempt_page_questions(practice)):
        return redirect(_comprehension_question_url(practice, number))

    active = test.questions.filter(is_active=True)
    question = get_object_or_404(
        active.annotate(is_to_study=_question_is_marked(request.user)).prefetch_related(
            Prefetch("choices", queryset=ComprehensionChoice.objects.filter(is_active=True))
        ),
        number=number,
    )
    questions = list(active.only("test_id", "number").order_by("number"))
    try:
        position = questions.index(question)
    except ValueError as error:
        raise Http404 from error

    choices = list(question.choices.all())
    correct_choice = next(
        (choice for choice in choices if choice.is_correct),
        None,
    )
    if correct_choice is None:
        raise Http404

    previous = questions[position - 1] if position else None
    following = questions[position + 1] if position + 1 < len(questions) else None
    context = {
        "test": test,
        "question": question,
        "choices": choices,
        "correct_choice": correct_choice,
        "position": position + 1,
        "total_questions": len(questions),
        "previous_number": previous.number if previous else None,
        "next_number": following.number if following else None,
        "quick_review": quick_review,
        "is_to_study": question.is_to_study,
        "study_marker": _comprehension_study_marker(
            mode=mode,
            test_slug=test.slug,
            question_id=question.pk,
            number=number,
            is_to_study=question.is_to_study,
        ),
    }
    if request.method == "POST":
        selected = next(
            (choice for choice in choices if str(choice.pk) == request.POST.get("choice")),
            None,
        )
        if _is_reveal(request) or (selected and "action" not in request.POST and len(request.POST.getlist("choice")) == 1):
            context.update(
                answer={"is_correct": bool(selected and selected.is_correct)},
                selected_letter=selected.letter if selected else "",
            )
        else:
            context["answer_error"] = "Choisissez une réponse."
    return _comprehension_question_response(request, context)


def _comprehension_question_url(attempt, number):
    _prepare_comprehension_test(attempt.test)
    return reverse(
        attempt.test.question_route,
        args=[attempt.test.slug, attempt.pk, number],
    )


def _comprehension_correction_url(attempt, number):
    url = _comprehension_question_url(attempt, number)
    return f"{url}?correction=1" if attempt.status == ComprehensionAttemptStatus.COMPLETED else url


def _comprehension_test_url(test):
    _prepare_comprehension_test(test)
    return reverse(test.detail_route, args=[test.slug])


def _comprehension_results_url(attempt):
    _prepare_comprehension_test(attempt.test)
    return reverse(
        attempt.test.results_route,
        args=[attempt.test.slug, attempt.pk],
    )


def _set_attempt_position(attempt, number):
    if attempt.current_question != number:
        attempt.current_question = number
        attempt.audio_played = False
        attempt.save(update_fields=["current_question", "audio_played", "updated_at"])
    return number


def _sync_comprehension_attempt_position(attempt, *, finish=False, advance_from=None, answered_ids=None):
    if attempt.status != ComprehensionAttemptStatus.IN_PROGRESS:
        return None
    questions = _attempt_page_questions(attempt)
    if advance_from is not None:
        # Listening never returns to a timed-out question, even when it has no answer row.
        next_question = next((q for q in questions if q["number"] > advance_from), None)
    else:
        if answered_ids is None:
            answered_ids = set(attempt.answers.order_by().values_list("question_id", flat=True))
        next_question = next((q for q in questions if q["id"] not in answered_ids), None)
    if next_question and not finish:
        return _set_attempt_position(attempt, next_question["number"])

    attempt.total_questions = len(questions)
    _finish_comprehension_attempt(attempt, timezone.now())
    return None


def _finish_comprehension_attempt(attempt, completed_at):
    attempt.status = ComprehensionAttemptStatus.COMPLETED
    attempt.score = attempt.answers.filter(is_correct=True).count()
    attempt.completed_at = completed_at
    attempt.save(
        update_fields=[
            "status",
            "score",
            "total_questions",
            "completed_at",
            "updated_at",
        ]
    )


def _simulation_deadline(attempt, mode):
    return attempt.started_at + timedelta(minutes=SIMULATION_MINUTES[mode])


def _expire_simulation(attempt, mode):
    if not attempt.is_simulation or attempt.status != ComprehensionAttemptStatus.IN_PROGRESS:
        return False
    deadline = _simulation_deadline(attempt, mode)
    if timezone.now() < deadline:
        return False
    # A suspended tab must not keep practice locked or extend the exam.
    with transaction.atomic():
        attempt.refresh_from_db(
            from_queryset=ComprehensionAttempt.objects.select_for_update(),
            fields=["status", "score", "completed_at"],
        )
        if attempt.status == ComprehensionAttemptStatus.IN_PROGRESS:
            _finish_comprehension_attempt(attempt, deadline)
    return True


@require_POST
def comprehension_start(
    request,
    test_slug,
    mode=ComprehensionMode.ECRITE,
):
    action = request.POST.get("action", "continue")
    simulation = action == "simulation"
    resume = action == "resume"
    if len(request.POST.getlist("action")) > 1 or (
        not simulation and not resume and action not in {"continue", "restart", "errors"}
    ):
        return HttpResponseBadRequest("Action de test invalide.")
    require_attempt_access(request.user, mode, simulation=simulation)

    with transaction.atomic():
        _lock_comprehension_user(request.user)
        test = get_object_or_404(
            ComprehensionTest.objects.select_for_update(),
            slug=test_slug,
            mode=mode,
            is_active=True,
            is_published=True,
        )
        _prepare_comprehension_test(test)
        active = test.attempts.select_for_update().filter(
            user=request.user, status=ComprehensionAttemptStatus.IN_PROGRESS,
        )
        if mode not in request.access.simulation_modes:
            active = active.filter(is_simulation=False)
        # Lock practice before the exam, just as an answer does when it expires an old exam.
        active = listening_attempt_page(active) if action == "continue" else active.defer("content_snapshot")
        sessions = {row.is_simulation: row for row in active.order_by("is_simulation")}
        exam = sessions.get(True)
        if exam and not _expire_simulation(exam, mode):
            return redirect(_comprehension_question_url(exam, exam.current_question))
        active_attempt = None if simulation else sessions.get(False)
        saved = None
        if resume:
            saved = get_object_or_404(
                listening_attempt_page(test.attempts.select_for_update()),
                pk=_posted_attempt_id(request, "attempt_id"), user=request.user,
                is_simulation=False,
                status__in=[ComprehensionAttemptStatus.IN_PROGRESS, ComprehensionAttemptStatus.ABANDONED],
            )
        content_snapshot = None
        if action == "errors":
            source_attempt_id = request.POST.get("attempt_id", "")
            if not source_attempt_id.isdecimal():
                return HttpResponseBadRequest(
                    "Tentative source invalide."
                )
            try:
                source_attempt_id = int(source_attempt_id)
            except ValueError:
                return HttpResponseBadRequest(
                    "Tentative source invalide."
                )
            source_attempt = get_object_or_404(
                ComprehensionAttempt.objects.select_for_update(),
                pk=source_attempt_id,
                user=request.user,
                test=test,
                is_simulation=False,
                status=ComprehensionAttemptStatus.COMPLETED,
            )
            wrong_question_ids = set(
                source_attempt.answers.filter(
                    is_correct=False,
                ).order_by().values_list("question_id", flat=True)
            )
            focused_questions = [
                copy.deepcopy(question)
                for question in _comprehension_attempt_questions(
                    source_attempt
                )
                if question["id"] in wrong_question_ids
            ]
            if not focused_questions:
                return redirect(_comprehension_results_url(source_attempt))
            content_snapshot = {
                "practice_mode": "errors",
                "source_attempt_id": source_attempt.pk,
                "questions": focused_questions,
            }
        elif not resume and (active_attempt is None or action == "restart"):
            content_snapshot = _build_comprehension_test_snapshot(test)
            if not content_snapshot["questions"]:
                return HttpResponseBadRequest("Ce test ne contient aucune question.")

        if active_attempt and (content_snapshot or (saved and saved != active_attempt)):
            # Only one practice is current. Its answers and pinned questions stay
            # with the stopped attempt, which history can activate again.
            active_attempt.status = ComprehensionAttemptStatus.ABANDONED
            active_attempt.completed_at = timezone.now()
            active_attempt.save(update_fields=["status", "completed_at", "updated_at"])
            active_attempt = None
        if saved:
            if active_attempt is None:
                saved.status = ComprehensionAttemptStatus.IN_PROGRESS
                saved.counts_for_progress = True
                saved.completed_at = None
                saved.save(update_fields=["status", "counts_for_progress", "completed_at", "updated_at"])
            active_attempt = saved
        elif content_snapshot:
            questions = content_snapshot["questions"]
            active_attempt = ComprehensionAttempt.objects.create(
                user=request.user,
                test=test,
                is_simulation=simulation,
                counts_for_progress=not simulation,
                current_question=questions[0]["number"],
                total_questions=len(questions),
                content_snapshot=content_snapshot,
            )
            return redirect(_comprehension_question_url(active_attempt, active_attempt.current_question))
        resume_number = _sync_comprehension_attempt_position(active_attempt)

    if resume_number is None:
        return redirect(_comprehension_results_url(active_attempt))
    return redirect(
        _comprehension_question_url(
            active_attempt,
            resume_number,
        )
    )


def _comprehension_attempt(request, test_slug, attempt_id, mode, *, lock=False, page_number=None):
    attempts = ComprehensionAttempt.objects.filter(VISIBLE_RELATED_TEST).select_related("test")
    if page_number is not None:
        attempts = listening_attempt_page(attempts, page_number).annotate(
            practice_mode=KT("content_snapshot__practice_mode"),
        )
    if lock:
        attempts = attempts.select_for_update(of=("self",))
    attempt = get_object_or_404(
        attempts,
        pk=attempt_id,
        user=request.user,
        test__slug=test_slug,
        test__mode=mode,
    )
    require_attempt_access(request.user, mode, simulation=attempt.is_simulation)
    request.is_simulation = attempt.is_simulation
    _expire_simulation(attempt, mode)
    _prepare_comprehension_test(attempt.test)
    return attempt


def _active_simulations(user):
    exams = ComprehensionAttempt.objects.filter(
        user=user, is_simulation=True, status=ComprehensionAttemptStatus.IN_PROGRESS,
    ).defer("content_snapshot")
    return _visible_sessions(exams, user)


def _active_comprehension_simulation(test, user):
    exam = _active_simulations(user).filter(test=test).first()
    if exam and not _expire_simulation(exam, test.mode):
        return exam
    return None


def _play_listening_simulation(attempt, question, recording):
    # Claim this exact question atomically, even across tabs. Never embed the script in the exam page.
    now = timezone.now()
    claimed = ComprehensionAttempt.objects.filter(
        pk=attempt.pk, user_id=attempt.user_id, is_simulation=True, audio_played=False,
        status=ComprehensionAttemptStatus.IN_PROGRESS, current_question=question["number"],
        started_at__gt=now - timedelta(minutes=SIMULATION_MINUTES[ComprehensionMode.ORALE]),
    ).update(audio_played=True, updated_at=now)
    if not claimed:
        return JsonResponse({"error": "Cette écoute n’est plus disponible."}, status=409)
    if recording:
        # Return bytes with the claim, not a reusable media URL or the script.
        audio = listening.recorded_audio(question["content_key"], recording)
        if audio:
            response = HttpResponse(bytes(audio), content_type="audio/mpeg")
            response["Content-Disposition"] = listening.audio_disposition(attempt.test.number, question["number"])
            response["Cache-Control"] = "private, no-store"
            return response
    parts = [question["passage_fr"], question["prompt_fr"]]
    if question.get("listening", {}).get("spoken_choices"):
        parts.extend(f"{choice['letter']}. {choice['text_fr']}" for choice in question["choices"])
    return JsonResponse({"parts": [part for part in parts if part]}, headers={"Cache-Control": "private, no-store"})


def _question_navigator(questions, current_id, answered_ids, marked_ids=()):
    return [
        {
            "number": item["number"],
            "question_id": item["id"],
            "is_answered": item["id"] in answered_ids,
            "is_current": item["id"] == current_id,
            "is_to_study": item["id"] in marked_ids,
        }
        for item in questions
    ]


def _comprehension_question_context(attempt, question_number, error=""):
    questions = _attempt_page_questions(attempt)
    if not questions:
        return None
    question_index = next(
        (
            index
            for index, question in enumerate(questions)
            if question["number"] == question_number
        ),
        None,
    )
    if question_index is None:
        return None

    question = questions[question_index]
    if attempt.is_simulation:
        deadline = _simulation_deadline(attempt, attempt.test.mode)
        remaining = max(0, (deadline - timezone.now()).total_seconds())
        reading = attempt.test.mode == ComprehensionMode.ECRITE
        whole_seconds = ceil(remaining)
        minutes, seconds = divmod(whole_seconds, 60)
        context = {
            "attempt": attempt, "test": attempt.test, "simulation": True,
            "remaining_seconds": remaining if reading else whole_seconds, "remaining_time": f"{minutes:02d}:{seconds:02d}",
            "active_nav_area": "simulation", "question": question, "choices": question["choices"],
            "position": question_index + 1, "total_questions": len(questions),
            "answered_count": question_index, "last_question": question_index + 1 == len(questions),
        }
        if reading:
            selections = dict(attempt.answers.order_by().values_list("question_id", "selected_choice_id"))
            context.update(
                answered_count=len(selections),
                selected_choice_id=selections.get(question["id"]),
                navigator=_question_navigator(questions, question["id"], selections),
                next_target=questions[question_index + 1]["number"] if not context["last_question"] else None,
            )
        return context

    rows = ComprehensionQuestion.objects.filter(
        test_id=attempt.test_id, pk__in=[item["id"] for item in questions],
    ).only("number", "test_id").annotate(
        is_to_study=_question_is_marked(attempt.user_id),
        is_answered=Exists(attempt.answers.filter(question_id=OuterRef("pk"))),
    ).order_by()
    question_model = next((row for row in rows if row.pk == question["id"]), None)
    if question_model is None:
        return None
    answered_ids = {row.pk for row in rows if row.is_answered}
    marked_ids = {row.pk for row in rows if row.is_to_study}
    answer = None
    if question_model.is_answered:
        answer = attempt.answers.select_related("selected_choice").only(
            "attempt_id", "question_id", "is_correct", "question_snapshot",
            "selected_choice__letter", "selected_choice__rationale",
        ).filter(question_id=question["id"]).order_by("pk").first()
    display_question = question
    display_choices = question["choices"]
    selected_choice = answer.selected_choice if answer else None
    selected_letter = selected_choice.letter if selected_choice else ""
    if answer and answer.question_snapshot:
        display_question = _comprehension_answer_snapshot(answer)
        display_choices = display_question["choices"]
        selected_letter = display_question.get("selected_letter") or selected_letter
        selected_choice = next(
            (
                choice
                for choice in display_choices
                if choice["letter"] == selected_letter
            ),
            None,
        )
    correct_choice = next(
        (
            choice
            for choice in display_choices
            if choice["is_correct"]
        ),
        None,
    )
    is_to_study = question["id"] in marked_ids
    next_number = (
        questions[question_index + 1]["number"]
        if question_index + 1 < len(questions)
        else None
    )
    return {
        "attempt": attempt,
        "test": attempt.test,
        "question": display_question,
        "question_model": question_model,
        "choices": display_choices,
        "answer": answer,
        "selected_choice": selected_choice,
        "selected_letter": selected_letter,
        "correct_choice": correct_choice,
        "answered_count": len(answered_ids),
        "total_questions": len(questions),
        "position": question_index + 1,
        "previous_number": (
            questions[question_index - 1]["number"] if question_index else None
        ),
        "next_number": next_number,
        "navigator": _question_navigator(questions, question["id"], answered_ids, marked_ids),
        "answer_error": error,
        "is_to_study": is_to_study,
        "study_marker": _comprehension_study_marker(
            mode=attempt.test.mode,
            test_slug=attempt.test.slug,
            question_id=question_model.pk,
            number=question_model.number,
            is_to_study=is_to_study,
        ),
    }


def _is_reveal(request):
    return request.POST.getlist("action") == ["reveal"] and "choice" not in request.POST


def _submit_comprehension_answer(request, context):
    """Save under the attempt lock, leaving rendering and player lookups outside it."""
    attempt = context["attempt"]
    mode = attempt.test.mode
    number = context["question"]["number"]
    finish = False
    allow_blank = False
    reading_exam = attempt.is_simulation and mode == ComprehensionMode.ECRITE
    target = None
    if attempt.is_simulation:
        actions = request.POST.getlist("action")
        finish = actions == ["finish"]
        save = reading_exam and actions == ["save"]
        timeout = mode == ComprehensionMode.ORALE and actions == ["timeout"] and attempt.audio_played
        if (actions and not (finish or save or timeout)) or len(request.POST.getlist("choice")) > 1:
            return HttpResponseBadRequest("Action de simulation invalide.")
        if "target" in request.POST:
            targets = request.POST.getlist("target")
            if not reading_exam or actions or len(targets) != 1:
                return HttpResponseBadRequest("Action de simulation invalide.")
            target = next((item["number"] for item in context["navigator"] if str(item["number"]) == targets[0]), None)
            if target is None:
                return HttpResponseBadRequest("Question de simulation invalide.")
        allow_blank = finish or timeout or target is not None
    elif context["answer"] is not None:
        if _wants_feedback(request):
            return None
        return redirect(_comprehension_correction_url(attempt, number))
    elif attempt.status == ComprehensionAttemptStatus.COMPLETED:
        return redirect(_comprehension_results_url(attempt))
    selected_choice_id = request.POST.get("choice")
    reveal = _is_reveal(request)
    selected_choice_data = next(
        (
            choice
            for choice in context["choices"]
            if str(choice["id"]) == selected_choice_id
        ),
        None,
    )
    selected_choice = (
        ComprehensionChoice.objects.only("letter").filter(
            pk=selected_choice_id,
            question_id=context["question"]["id"],
        ).order_by().first()
        if (
            selected_choice_data
            and selected_choice_id
            and selected_choice_id.isdecimal()
        )
        else None
    )
    if not reveal and not (allow_blank and selected_choice_id is None) and (
        selected_choice is None or (not attempt.is_simulation and "action" in request.POST)
        or len(request.POST.getlist("choice")) != 1
    ):
        context["answer_error"] = "Choisissez une réponse."
        return None

    if _expire_simulation(attempt, mode):
        return redirect(_comprehension_results_url(attempt))
    answered_ids = None
    if reading_exam:
        if selected_choice and selected_choice.pk != context["selected_choice_id"]:
            ComprehensionAnswer.objects.update_or_create(
                attempt=attempt, question_id=context["question"]["id"],
                defaults={
                    "selected_choice": selected_choice, "is_correct": selected_choice_data["is_correct"],
                    "submitted_at": timezone.now(),
                },
            )
        if save:
            return HttpResponse(status=204)
        if target is not None:
            _set_attempt_position(attempt, target)
            return redirect(_comprehension_question_url(attempt, target))
    elif selected_choice or reveal:
        answer = ComprehensionAnswer.objects.create(
            attempt=attempt,
            question_id=context["question"]["id"],
            selected_choice=selected_choice,
            is_correct=not reveal and selected_choice_data["is_correct"],
            question_snapshot=(
                _snapshot_with_selected_choice(context["question"], selected_choice_data["letter"] if selected_choice else "")
                if mode == ComprehensionMode.ECRITE else {}
            ),
        )
        if not attempt.is_simulation:
            context["answer"] = answer
            context["selected_letter"] = answer.selected_letter
            context["navigator"][context["position"] - 1]["is_answered"] = True
            answered_ids = {item["question_id"] for item in context["navigator"] if item["is_answered"]}
            context["answered_count"] = len(answered_ids)

    next_number = _sync_comprehension_attempt_position(
        attempt, finish=finish, advance_from=number if attempt.is_simulation else None, answered_ids=answered_ids,
    )
    if attempt.is_simulation:
        if next_number is None:
            return redirect(_comprehension_results_url(attempt))
        return redirect(_comprehension_question_url(attempt, next_number))
    if _wants_feedback(request):
        return None
    return redirect(_comprehension_correction_url(attempt, number))


@require_http_methods(["GET", "POST"])
@vary_on_headers("X-Requested-With")
def comprehension_question(
    request,
    test_slug,
    attempt_id,
    number,
    mode=ComprehensionMode.ECRITE,
):
    play = mode == ComprehensionMode.ORALE and request.POST.getlist("action") == ["play"] and "choice" not in request.POST
    submit = request.method == "POST" and not play
    # Read the pinned notebook once. A second tab waits here, before checking
    # the immutable answer or the current simulation question.
    with transaction.atomic() if submit else nullcontext():
        attempt = _comprehension_attempt(request, test_slug, attempt_id, mode, lock=submit, page_number=number)
        if not attempt.test.is_active or not attempt.test.is_published:
            return redirect(attempt.test.simulation_route if attempt.is_simulation else attempt.test.overview_route)
        exam = _active_comprehension_simulation(attempt.test, request.user) if not attempt.is_simulation else None
        if exam:
            return redirect(_comprehension_question_url(exam, exam.current_question))
        if attempt.status == ComprehensionAttemptStatus.COMPLETED:
            correction = request.method == "GET" and request.GET.get("correction") == "1"
            feedback = _wants_feedback(request)
            if attempt.is_simulation or not (correction or feedback):
                return redirect(_comprehension_results_url(attempt))
        if attempt.status == ComprehensionAttemptStatus.ABANDONED:
            return redirect(attempt.test.simulation_route if attempt.is_simulation else _comprehension_test_url(attempt.test))
        if attempt.is_simulation and mode == ComprehensionMode.ORALE and number != attempt.current_question:
            return redirect(_comprehension_question_url(attempt, attempt.current_question))

        context = _comprehension_question_context(attempt, number)
        if context is None:
            if attempt.is_simulation:
                raise Http404
            with transaction.atomic():
                locked_attempt = _comprehension_attempt(request, test_slug, attempt_id, mode, lock=True, page_number=number)
                resume_number = _sync_comprehension_attempt_position(locked_attempt)
            if resume_number is None:
                return redirect(_comprehension_results_url(attempt))
            return redirect(_comprehension_question_url(locked_attempt, resume_number))
        if request.method == "POST" and not (play and attempt.is_simulation):
            response = _submit_comprehension_answer(request, context)
            if response is not None:
                return response

    if attempt.is_simulation and mode == ComprehensionMode.ORALE:
        question = context["question"]
        player = listening.snapshot_players([question], with_timing=False).get(question["id"], {})
        if play:
            return _play_listening_simulation(attempt, question, player.get("fingerprint"))
        context["simulation_recording"] = player.get("fingerprint")
    elif not attempt.is_simulation and attempt.status == ComprehensionAttemptStatus.IN_PROGRESS and (
        context["answer"] or not context["next_number"]
    ):
        # Skipping or answering the last question can wrap to an earlier unanswered one.
        navigator, position = context["navigator"], context["position"]
        remaining = navigator[position:] + navigator[:position - 1]
        context["next_number"] = next((item["number"] for item in remaining if not item["is_answered"]), None)
    return _comprehension_question_response(request, context)


@require_GET
def comprehension_results(
    request,
    test_slug,
    attempt_id,
    mode=ComprehensionMode.ECRITE,
):
    attempt = _comprehension_attempt(
        request,
        test_slug,
        attempt_id,
        mode,
    )
    exam = _active_comprehension_simulation(attempt.test, request.user)
    if exam:
        return redirect(_comprehension_question_url(exam, exam.current_question))
    if attempt.status == ComprehensionAttemptStatus.IN_PROGRESS:
        return redirect(
            _comprehension_question_url(attempt, attempt.current_question)
        )
    if attempt.status != ComprehensionAttemptStatus.COMPLETED:
        return redirect(attempt.test.simulation_route if attempt.is_simulation else _comprehension_test_url(attempt.test))
    _attach_comprehension_test_progress(
        attempt.test,
        explicitly_completed=ComprehensionTestCompletion.objects.filter(
            user=request.user,
            test=attempt.test,
        ).exists(),
        has_activity=attempt.counts_for_progress or attempt.test.attempts.filter(
            user=request.user, counts_for_progress=True,
        ).exists(),
    )

    if mode == ComprehensionMode.ORALE or attempt.is_simulation:
        # Include the entire pinned exam, even when the learner finishes early.
        submitted_answers = list(
            attempt.answers.select_related("selected_choice")
            .only("attempt_id", "question_id", "is_correct", "selected_choice__letter")
            .order_by()
        )
        answers = {answer.question_id: answer for answer in submitted_answers}
        reviewed = [
            (item["id"], item, answers.get(item["id"]))
            for item in _comprehension_attempt_questions(attempt)
        ]
    else:
        submitted_answers = list(
            attempt.answers.select_related("question", "selected_choice").order_by("question__number")
        )
        reviewed = [
            (answer.question_id, _comprehension_answer_snapshot(answer), answer)
            for answer in submitted_answers
        ]
    review_items = []
    questions = [question for _, question, _ in reviewed]
    practice_allowed = mode in request.access.modes
    recordings = listening.snapshot_players(questions, user=request.user) if mode == ComprehensionMode.ORALE and practice_allowed else {}
    transcriptions = _reading_transcriptions(questions) if mode == ComprehensionMode.ECRITE else {}
    marked_ids = _comprehension_study_marked_ids(
        request.user,
        [pk for pk, _, _ in reviewed],
    ) if practice_allowed else set()
    # Older practices may only have a subset of the original answers and questions.
    show_points = attempt.is_simulation or len(reviewed) == len(submitted_answers) == attempt.total_questions
    earned_points = total_points = 0
    for question_id, question, answer in reviewed:
        choices = question["choices"]
        is_to_study = question_id in marked_ids
        points = COMPREHENSION_POINTS[question["number"]] if show_points else None
        if points:
            total_points += points
            if answer and answer.is_correct:
                earned_points += points
        result = "correcte" if answer and answer.is_correct else "incorrecte"
        if not answer:
            result = "sans réponse"
        elif answer.selected_choice_id is None:
            result = "réponse consultée"
        review_items.append(
            {
                "question": transcriptions.get(question_id, question),
                "notebook": question.get("listening" if mode == ComprehensionMode.ORALE else "reading", {}),
                "points": points,
                "listening_audio": recordings.get(question_id),
                "map_label": f"Question {question['number']}, {result}",
                "choices": choices,
                "answer": answer,
                "selected_letter": (
                    question.get("selected_letter")
                    or (answer.selected_letter if answer else "")
                ),
                "correct_choice": next(
                    (choice for choice in choices if choice["is_correct"]),
                    None,
                ),
                "is_to_study": is_to_study,
                "study_marker": _comprehension_study_marker(
                    mode=attempt.test.mode,
                    test_slug=attempt.test.slug,
                    question_id=question_id,
                    number=question["number"],
                    is_to_study=is_to_study,
                ),
            }
        )
    practice_score = (
        _weighted_practice_score(earned_points, total_points) if total_points and not attempt.is_simulation else None
    )
    return render(
        request,
        "study/comprehension/comprehension_results.html",
        {
            "attempt": attempt,
            "test": attempt.test,
            "listening": mode == ComprehensionMode.ORALE,
            "review_items": review_items,
            "practice_allowed": practice_allowed,
            "earned_points": earned_points,
            "total_points": total_points,
            "percentage": practice_score["percentage"] if practice_score else attempt.percentage,
            "estimated_level": practice_score.get("level") if practice_score else None,
            "wrong_count": attempt.total_questions - (attempt.score or 0),
            "unanswered_count": attempt.total_questions - len(submitted_answers) if attempt.is_simulation else 0,
            **({"active_nav_area": "simulation"} if attempt.is_simulation else {}),
            "revealed_count": sum(not answer.selected_choice_id for answer in submitted_answers),
            "study_marked_count": len(marked_ids),
            "is_error_practice": (
                isinstance(attempt.content_snapshot, dict)
                and attempt.content_snapshot.get("practice_mode") == "errors"
            ),
            "has_vocabulary": Phrase.objects.filter(
                is_active=True,
                tier=PhraseTier.COMPREHENSION,
                source_questions__test=attempt.test,
            ).exists(),
        },
    )
