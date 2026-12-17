"""Compréhension écrite/orale test-taking views."""

from __future__ import annotations

import copy
from dataclasses import replace

from django.contrib.auth import (
    get_user_model,
)
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q
from django.http import Http404, HttpResponseBadRequest, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from ..models import (
    ComprehensionAnswer,
    ComprehensionAttempt,
    ComprehensionAttemptStatus,
    ComprehensionChoice,
    ComprehensionMode,
    ComprehensionQuestion,
    ComprehensionQuestionStudy,
    ComprehensionTest,
    ComprehensionTestCompletion,
    Phrase,
    PhraseTier,
)
from study.review.progress import progress_summary

COMPREHENSION_GROUP_SIZE = 5
WRITTEN_GROUP_COUNT = 8

COMPREHENSION_GROUP_LABELS = {
    ComprehensionMode.ECRITE: "Batch",
    ComprehensionMode.ORALE: "Batch",
}


COMPREHENSION_ROUTE_NAMES = {
    ComprehensionMode.ECRITE: {
        "overview": "study:comprehension_overview",
        "group": "study:comprehension_group",
        "test": "study:comprehension_test",
        "study": "study:comprehension_question_study",
        "start": "study:comprehension_start",
        "question": "study:comprehension_question",
        "results": "study:comprehension_results",
        "completion": "study:comprehension_test_completion",
        "study_toggle": "study:comprehension_question_study_toggle",
        "study_list": "study:comprehension_study_list",
    },
    ComprehensionMode.ORALE: {
        "overview": "study:comprehension_oral_overview",
        "group": "study:comprehension_oral_group",
        "test": "study:comprehension_oral_test",
        "study": "study:comprehension_oral_question_study",
        "start": "study:comprehension_oral_start",
        "question": "study:comprehension_oral_question",
        "results": "study:comprehension_oral_results",
        "completion": "study:comprehension_oral_test_completion",
        "study_toggle": "study:comprehension_oral_question_study_toggle",
        "study_list": "study:comprehension_oral_study_list",
    },
}


def _comprehension_study_marked_ids(user, question_ids):
    """Return the marked question ids among ``question_ids`` in one query."""
    question_ids = [
        question_id for question_id in question_ids if question_id
    ]
    if not question_ids:
        return set()
    return set(
        ComprehensionQuestionStudy.objects.filter(
            user=user,
            question_id__in=question_ids,
        ).values_list("question_id", flat=True)
    )


def _comprehension_study_mode_count(user, mode):
    return ComprehensionQuestionStudy.objects.filter(
        user=user,
        question__test__mode=mode,
    ).count()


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
    return {
        "toggle_url": _comprehension_study_toggle_url(mode, test_slug, number),
        "question_id": question_id,
        "question_number": number,
        "test_slug": test_slug,
        "mode": mode,
        "marked": is_to_study,
    }


def _prepare_comprehension_test(test):
    routes = COMPREHENSION_ROUTE_NAMES[test.mode]
    test.group_number = (
        _comprehension_group_number(test.number)
        if test.mode == ComprehensionMode.ECRITE else None
    )
    test.group_label = COMPREHENSION_GROUP_LABELS[test.mode]
    test.group_label_lower = test.group_label.lower()
    test.overview_route = routes["overview"]
    test.group_route = routes["group"]
    test.detail_route = routes["test"]
    test.study_route = routes["study"]
    test.start_route = routes["start"]
    test.question_route = routes["question"]
    test.results_route = routes["results"]
    test.completion_route = routes["completion"]
    test.study_list_route = routes["study_list"]
    test.mode_title = f"Compréhension {test.get_mode_display().lower()}"
    test.source_label = (
        "Document"
        if test.mode == ComprehensionMode.ECRITE
        else "Dialogue"
    )
    test.source_instruction = (
        "Lisez le texte"
        if test.mode == ComprehensionMode.ECRITE
        else "Lisez le dialogue"
    )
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


def _comprehension_test_cards(
    user,
    *,
    mode=None,
    published_only=False,
    slug=None,
):
    """Test rows with this learner's attempts and progress attached.

    ``slug`` narrows the whole pass to one test — its attempts, its answer
    counts and its completion — instead of building every test's card so the
    caller can pick one out of the list.
    """
    attempts = (
        ComprehensionAttempt.objects.filter(user=user)
        .annotate(
            answer_total=Count("answers"),
        )
        .defer("content_snapshot")
        .order_by("-started_at", "-pk")
    )
    tests = ComprehensionTest.objects.filter(
        Q(is_active=True)
        | Q(attempts__user=user)
        | Q(explicit_completions__user=user)
    ).distinct()
    if mode:
        tests = tests.filter(mode=mode)
    if slug:
        tests = tests.filter(slug=slug)
        attempts = attempts.filter(test__slug=slug)
    if published_only:
        tests = tests.filter(is_active=True, is_published=True)
    tests = list(
        tests.annotate(
            active_question_count=Count(
                "questions",
                filter=Q(questions__is_active=True),
                distinct=True,
            ),
            study_marked_count=Count(
                "questions__study_markers",
                filter=Q(questions__study_markers__user=user),
                distinct=True,
            ),
        ).prefetch_related(
            Prefetch("attempts", queryset=attempts, to_attr="user_attempts")
        )
    )
    explicitly_completed_test_ids = set(
        ComprehensionTestCompletion.objects.filter(
            user=user,
            test_id__in=[test.pk for test in tests],
        ).values_list("test_id", flat=True)
    )
    for test in tests:
        _prepare_comprehension_test(test)
        current_attempts = [
            attempt for attempt in test.user_attempts if attempt.counts_for_progress
        ]
        test.active_attempt = next(
            (
                attempt
                for attempt in current_attempts
                if attempt.status == ComprehensionAttemptStatus.IN_PROGRESS
            ),
            None,
        )
        test.completed_attempts = [
            attempt
            for attempt in test.user_attempts
            if attempt.status == ComprehensionAttemptStatus.COMPLETED
        ]
        completed = [attempt for attempt in test.completed_attempts if attempt.counts_for_progress]
        test.latest_attempt = completed[0] if completed else None
        test.best_attempt = max(
            (
                attempt for attempt in completed
                if test.mode != ComprehensionMode.ORALE
                or attempt.total_questions == test.active_question_count
            ),
            key=lambda attempt: (attempt.percentage, attempt.score or 0),
            default=None,
        )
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
            explicitly_completed=(
                test.pk in explicitly_completed_test_ids
            ),
            has_activity=bool(current_attempts),
        )
    return tests


def _comprehension_mode_summary(
    tests,
    *,
    group_count=0,
    best_percentage=None,
):
    available_tests = [
        test
        for test in tests
        if test.is_active and test.is_published
    ]
    active_test = next(
        (test for test in available_tests if test.active_attempt),
        None,
    )
    completed_attempts = [
        attempt
        for test in tests
        for attempt in test.completed_attempts
    ]
    next_test = active_test or next(
        (
            test
            for test in available_tests
            if not test.explicitly_completed
        ),
        available_tests[0] if available_tests else None,
    )
    progress_tests = available_tests or tests
    progress_completed_count = sum(
        test.explicitly_completed for test in progress_tests
    )
    progress_started_count = sum(
        test.progress.status != "new" for test in progress_tests
    )
    mode_progress = progress_summary(
        total=len(progress_tests),
        started=progress_started_count,
        completed=progress_completed_count,
    )
    return {
        "group_count": group_count,
        "test_count": len(tests),
        "available_test_count": len(available_tests),
        "path_available": bool(tests),
        "completed_test_count": sum(
            test.explicitly_completed for test in tests
        ),
        "progress": mode_progress,
        "active_attempt": (
            active_test.active_attempt if active_test else None
        ),
        "active_answered_count": (
            active_test.active_answered_count if active_test else 0
        ),
        "active_question_count": (
            active_test.attempt_question_count if active_test else 0
        ),
        "best_percentage": (
            best_percentage
            if best_percentage is not None
            else max(
                (attempt.percentage for attempt in completed_attempts),
                default=None,
            )
        ),
        "next_test": next_test,
        "next_test_url": (
            reverse(next_test.detail_route, args=[next_test.slug])
            if next_test
            else ""
        ),
        "active_attempt_url": (
            reverse(
                active_test.question_route,
                args=[
                    active_test.slug,
                    active_test.active_attempt.pk,
                    active_test.active_attempt.current_question,
                ],
            )
            if active_test
            else ""
        ),
    }


def _comprehension_summary(user):
    active_attempts = (
        ComprehensionAttempt.objects.filter(
            user=user,
            status=ComprehensionAttemptStatus.IN_PROGRESS,
        )
        .annotate(answer_total=Count("answers"))
        .defer("content_snapshot")
        .order_by("-started_at", "-pk")
    )
    tests = list(
        ComprehensionTest.objects.filter(
            Q(is_active=True)
            | Q(attempts__user=user)
            | Q(explicit_completions__user=user)
        )
        .distinct()
        .annotate(
            active_question_count=Count(
                "questions",
                filter=Q(questions__is_active=True),
                distinct=True,
            ),
            attempt_count=Count(
                "attempts",
                filter=Q(attempts__user=user, attempts__counts_for_progress=True),
                distinct=True,
            ),
            has_explicit_completion=Exists(
                ComprehensionTestCompletion.objects.filter(
                    user=user,
                    test_id=OuterRef("pk"),
                )
            ),
        )
        .prefetch_related(
            Prefetch(
                "attempts",
                queryset=active_attempts,
                to_attr="active_user_attempts",
            )
        )
    )
    for test in tests:
        _prepare_comprehension_test(test)
        test.active_attempt = (
            test.active_user_attempts[0]
            if test.active_user_attempts
            else None
        )
        test.completed_attempts = []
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
            explicitly_completed=test.has_explicit_completion,
            has_activity=bool(test.attempt_count),
        )

    best_by_mode = {}
    for mode, score, total_questions in (
        ComprehensionAttempt.objects.filter(
            user=user,
            status=ComprehensionAttemptStatus.COMPLETED,
            counts_for_progress=True,
            score__isnull=False,
            total_questions__gt=0,
        ).filter(
            Q(test__mode=ComprehensionMode.ECRITE)
            | Q(test__is_active=True, test__is_published=True, total_questions=F("test__expected_question_count"))
        ).values_list("test__mode", "score", "total_questions")
    ):
        percentage = round(100 * score / total_questions)
        best_by_mode[mode] = max(
            best_by_mode.get(mode, percentage),
            percentage,
        )

    tests = [
        test
        for test in tests
        if (
            (test.is_active and test.is_published)
            or (test.mode == ComprehensionMode.ECRITE and (test.has_activity or test.explicitly_completed))
        )
    ]
    written_tests = [
        test for test in tests if test.mode == ComprehensionMode.ECRITE
    ]
    oral_tests = [
        test for test in tests if test.mode == ComprehensionMode.ORALE
    ]
    summary = _comprehension_mode_summary(
        tests,
        group_count=WRITTEN_GROUP_COUNT,
        best_percentage=max(best_by_mode.values(), default=None),
    )
    summary["ecrite"] = _comprehension_mode_summary(
        written_tests,
        group_count=WRITTEN_GROUP_COUNT,
        best_percentage=best_by_mode.get(ComprehensionMode.ECRITE),
    )
    summary["orale"] = _comprehension_mode_summary(
        oral_tests,
        group_count=_comprehension_group_count(ComprehensionMode.ORALE, oral_tests),
        best_percentage=best_by_mode.get(ComprehensionMode.ORALE),
    )
    return summary


@require_GET
def comprehension_hub(request):
    return render(
        request,
        "study/comprehension/comprehension_hub.html",
        {"comprehension": _comprehension_summary(request.user)},
    )


def _comprehension_group_number(test_number):
    return ((test_number - 1) // COMPREHENSION_GROUP_SIZE) + 1


def _comprehension_group_count(mode, tests):
    if mode == ComprehensionMode.ECRITE:
        return WRITTEN_GROUP_COUNT
    return max((_comprehension_group_number(test.number) for test in tests), default=0)


def _comprehension_groups(tests, group_count):
    groups = []
    for number in range(1, group_count + 1):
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
        tests_by_number.update({test.number: test for test in published})
        slots = [
            {
                "number": test_number,
                "test": tests_by_number.get(test_number),
            }
            for test_number in range(start, end + 1)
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
                "label": f"Batch {number}",
                "start": start,
                "end": end,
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
    return {
        "id": question.pk,
        "content_key": question.content_key,
        "number": question.number,
        "passage_fr": question.passage_fr,
        "passage_en": question.passage_en,
        "prompt_fr": question.prompt_fr,
        "prompt_en": question.prompt_en,
        "correct_explanation": question.correct_explanation,
        **({"listening": question.listening} if question.listening else {}),
        "choices": choices,
        "selected_letter": selected_choice.letter if selected_choice else "",
    }


def _build_comprehension_test_snapshot(test):
    questions = (
        test.questions.filter(is_active=True)
        .prefetch_related(
            Prefetch(
                "choices",
                queryset=ComprehensionChoice.objects.filter(is_active=True),
            )
        )
        .order_by("number")
    )
    return {
        "questions": [
            _comprehension_question_snapshot(question)
            for question in questions
        ]
    }


def _comprehension_snapshot_questions(snapshot):
    if isinstance(snapshot, dict):
        questions = snapshot.get("questions")
        if (
            isinstance(questions, list)
            and questions
            and all(
                isinstance(question, dict)
                and question.get("id")
                and isinstance(question.get("number"), int)
                and question.get("choices")
                for question in questions
            )
        ):
            # Older listening attempts pinned the same questions in reverse order.
            return sorted(questions, key=lambda question: question["number"])
    return None


def _comprehension_attempt_questions(attempt):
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


def _comprehension_overview_response(request, *, mode, template):
    oral = mode == ComprehensionMode.ORALE
    tests = _comprehension_test_cards(request.user, mode=mode, published_only=oral)
    published = [
        test
        for test in tests
        if test.is_active and test.is_published
    ]
    return render(
        request,
        template,
        {
            "groups": _comprehension_groups(
                tests,
                _comprehension_group_count(mode, tests),
            ),
            "default_collection_view": "table" if oral else "",
            "has_vocabulary": oral and Phrase.objects.filter(
                is_active=True, tier=PhraseTier.COMPREHENSION, source_questions__test__in=published,
            ).exists(),
            "published_count": len(published),
            "completed_count": sum(
                test.explicitly_completed for test in published
            ),
            "best_percentage": max(
                (test.best_attempt.percentage for test in published if test.best_attempt),
                default=None,
            ),
            "study_marked_count": _comprehension_study_mode_count(
                request.user,
                mode,
            ),
            "study_list_url": reverse(
                COMPREHENSION_ROUTE_NAMES[mode]["study_list"]
            ),
        },
    )


@require_GET
def comprehension_overview(request):
    return _comprehension_overview_response(
        request,
        mode=ComprehensionMode.ECRITE,
        template="study/comprehension/ce/comprehension_overview.html",
    )


@require_GET
def comprehension_oral_overview(request):
    return _comprehension_overview_response(
        request,
        mode=ComprehensionMode.ORALE,
        template="study/comprehension/co/comprehension_oral_overview.html",
    )


def _comprehension_group_detail_response(request, *, mode, group_number):
    tests = _comprehension_test_cards(
        request.user, mode=mode, published_only=mode == ComprehensionMode.ORALE,
    )
    group_count = _comprehension_group_count(mode, tests)
    if not 1 <= group_number <= group_count:
        raise Http404

    group = _comprehension_groups(tests, group_count)[group_number - 1]
    routes = COMPREHENSION_ROUTE_NAMES[mode]
    return render(
        request,
        "study/comprehension/comprehension_group.html",
        {
            "group": group,
            "overview_route": routes["overview"],
            "mode_label": f"Compréhension {mode.label.lower()}",
            "group_label": COMPREHENSION_GROUP_LABELS[mode],
            "accent": (
                "var(--co-teal)"
                if mode == ComprehensionMode.ORALE
                else "var(--ce-blue)"
            ),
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
            )
            if item.slug == test_slug
            and item.is_accessible
        ),
        None,
    )
    if test is None:
        raise Http404
    questions = []
    if test.is_active and test.is_published:
        question_qs = test.questions.filter(is_active=True)
        if mode == ComprehensionMode.ORALE:
            if test.active_attempt:
                pinned = _comprehension_attempt_questions(test.active_attempt)
                question_qs = test.questions.filter(pk__in=[item["id"] for item in pinned])
            question_qs = question_qs.only("number")
        else:
            question_qs = question_qs.prefetch_related(
                Prefetch("choices", queryset=ComprehensionChoice.objects.filter(is_active=True))
            )
        progress_attempt = test.active_attempt or test.latest_attempt
        answers = (
            {
                answer.question_id: answer
                for answer in progress_attempt.answers.only(
                    "question_id",
                    "is_correct",
                    "selected_choice_id",
                )
            }
            if progress_attempt
            else {}
        )
        question_list = list(question_qs.order_by("number"))
        marked_ids = _comprehension_study_marked_ids(
            request.user,
            [question.pk for question in question_list],
        )
        questions = [
            {
                "question": question,
                "answer": answers.get(question.pk),
                "is_to_study": question.pk in marked_ids,
                "study_marker": _comprehension_study_marker(
                    mode=mode,
                    test_slug=test.slug,
                    question_id=question.pk,
                    number=question.number,
                    is_to_study=question.pk in marked_ids,
                ),
            }
            for question in question_list
        ]
    return render(
        request,
        "study/comprehension/co/test.html"
        if mode == ComprehensionMode.ORALE
        else "study/comprehension/comprehension_test.html",
        {
            "test": test,
            "questions": questions,
            "attempt_history": test.completed_attempts[:6],
        },
    )


@require_POST
@transaction.atomic
def comprehension_test_completion(
    request,
    test_slug,
    mode=ComprehensionMode.ECRITE,
):
    test = get_object_or_404(
        ComprehensionTest,
        slug=test_slug,
        mode=mode,
    )
    if mode == ComprehensionMode.ORALE:
        get_user_model().objects.select_for_update().get(pk=request.user.pk)
    attempts = ComprehensionAttempt.objects.filter(
        user=request.user,
        test=test,
        counts_for_progress=True,
    )
    has_activity = attempts.exists()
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
        or (action == "reset" and (completed != "0" or mode != ComprehensionMode.ORALE))
    ):
        if request.headers.get("X-Requested-With") == "fetch":
            return JsonResponse(
                {"error": "État de progression invalide."},
                status=400,
            )
        return HttpResponseBadRequest("État de progression invalide.")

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


def _comprehension_study_url(mode, test_slug, number):
    return reverse(
        COMPREHENSION_ROUTE_NAMES[mode]["study"],
        args=[test_slug, number],
    )


@require_POST
def comprehension_question_study_toggle(
    request,
    test_slug,
    number,
    mode=ComprehensionMode.ECRITE,
):
    """Add or remove the current learner's « À étudier » marker.

    Archived tests and questions stay togglable so a learner can always clear a
    marker they no longer need, and every query below is scoped to the signed-in
    learner so one account can never read or change another account's markers.
    """
    question = get_object_or_404(
        ComprehensionQuestion.objects.select_related("test"),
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
        return JsonResponse(
            {
                "question_id": question.pk,
                "question_number": question.number,
                "is_to_study": is_to_study,
                "mode": mode,
                "test_slug": question.test.slug,
                "mode_marked_count": _comprehension_study_mode_count(
                    request.user,
                    mode,
                ),
                "test_marked_count": ComprehensionQuestionStudy.objects.filter(
                    user=request.user,
                    question__test=question.test,
                ).count(),
            }
        )

    return redirect(
        _comprehension_safe_next(request)
        or _comprehension_study_url(mode, question.test.slug, question.number)
    )


def _comprehension_study_list_response(request, *, mode):
    """Render the mode-scoped library of questions marked « À étudier »."""
    markers = (
        ComprehensionQuestionStudy.objects.filter(
            user=request.user,
            question__test__mode=mode,
        )
        .select_related("question", "question__test")
        .order_by(
            "question__test__order",
            "question__test__number",
            "question__number",
            "id",
        )
    )
    groups = []
    current = None
    for marker in markers:
        question = marker.question
        test = question.test
        is_available = (
            test.is_active and test.is_published and question.is_active
        )
        if current is None or current["test"].pk != test.pk:
            current = {
                "test": _prepare_comprehension_test(test),
                "is_available": test.is_active and test.is_published,
                "test_url": (
                    reverse(
                        COMPREHENSION_ROUTE_NAMES[mode]["test"],
                        args=[test.slug],
                    )
                    if test.is_active and test.is_published
                    else ""
                ),
                "items": [],
            }
            groups.append(current)
        current["items"].append(
            {
                "question": question,
                "created_at": marker.created_at,
                "is_available": is_available,
                "study_url": (
                    _comprehension_study_url(mode, test.slug, question.number)
                    if is_available
                    else ""
                ),
                "study_marker": _comprehension_study_marker(
                    mode=mode,
                    test_slug=test.slug,
                    question_id=question.pk,
                    number=question.number,
                    is_to_study=True,
                ),
            }
        )

    return render(
        request,
        "study/comprehension/comprehension_study_list.html",
        {
            "mode": mode,
            "mode_title": (
                f"Compréhension {ComprehensionMode(mode).label.lower()}"
            ),
            "overview_route": COMPREHENSION_ROUTE_NAMES[mode]["overview"],
            "groups": groups,
            "marked_count": sum(len(group["items"]) for group in groups),
        },
    )


@require_GET
def comprehension_study_list(request):
    return _comprehension_study_list_response(
        request,
        mode=ComprehensionMode.ECRITE,
    )


@require_GET
def comprehension_oral_study_list(request):
    return _comprehension_study_list_response(
        request,
        mode=ComprehensionMode.ORALE,
    )


@require_http_methods(["GET", "POST"])
def comprehension_question_study(
    request,
    test_slug,
    number,
    mode=ComprehensionMode.ECRITE,
):
    if request.method == "POST" and mode != ComprehensionMode.ORALE:
        return HttpResponseNotAllowed(["GET"])
    test = next(
        (
            item
            for item in _comprehension_test_cards(
                request.user,
                mode=mode,
                published_only=True,
                slug=test_slug,
            )
            if item.slug == test_slug
        ),
        None,
    )
    if test is None:
        raise Http404

    if mode == ComprehensionMode.ORALE and test.active_attempt and any(
        item["number"] == number
        for item in _comprehension_attempt_questions(test.active_attempt)
    ):
        return redirect(_comprehension_question_url(test.active_attempt, number))

    questions = list(
        test.questions.filter(is_active=True)
        .prefetch_related(
            Prefetch(
                "choices",
                queryset=ComprehensionChoice.objects.filter(
                    is_active=True,
                ),
            )
        )
        .order_by("number")
    )
    try:
        position = next(
            index
            for index, question in enumerate(questions)
            if question.number == number
        )
    except StopIteration as error:
        raise Http404 from error

    question = questions[position]
    choices = list(question.choices.all())
    correct_choice = next(
        (choice for choice in choices if choice.is_correct),
        None,
    )
    if correct_choice is None:
        raise Http404

    is_to_study = bool(
        _comprehension_study_marked_ids(request.user, [question.pk])
    )
    previous = questions[position - 1] if position else None
    following = questions[position + 1] if position + 1 < len(questions) else None
    context = {
        "test": test,
        "question": question,
        "choices": choices,
        "correct_choice": correct_choice,
        "position": position + 1,
        "total_questions": len(questions),
        "previous_question": previous,
        "next_question": following,
        "is_to_study": is_to_study,
        "study_marker": _comprehension_study_marker(
            mode=mode,
            test_slug=test.slug,
            question_id=question.pk,
            number=number,
            is_to_study=is_to_study,
        ),
    }
    if mode == ComprehensionMode.ECRITE:
        return render(request, "study/comprehension/comprehension_question_study.html", context)

    context["previous_number"] = previous.number if previous else None
    context["next_number"] = following.number if following else None
    if request.method == "POST":
        selected = next(
            (choice for choice in choices if str(choice.pk) == request.POST.get("choice")),
            None,
        )
        if _is_listening_reveal(request, mode) or (selected and "action" not in request.POST):
            context.update(
                answer={"is_correct": bool(selected and selected.is_correct)},
                selected_letter=selected.letter if selected else "",
            )
        else:
            context["answer_error"] = "Choisissez une réponse."
    return render(
        request, "study/comprehension/co/question.html", context,
        status=400 if "answer_error" in context else 200,
    )


def _comprehension_question_url(attempt, number):
    _prepare_comprehension_test(attempt.test)
    return reverse(
        attempt.test.question_route,
        args=[attempt.test.slug, attempt.pk, number],
    )


def _comprehension_test_url(test):
    _prepare_comprehension_test(test)
    return reverse(test.detail_route, args=[test.slug])


def _comprehension_overview_url(test):
    _prepare_comprehension_test(test)
    return reverse(test.overview_route)


def _comprehension_results_url(attempt):
    _prepare_comprehension_test(attempt.test)
    return reverse(
        attempt.test.results_route,
        args=[attempt.test.slug, attempt.pk],
    )


def _sync_comprehension_attempt_position(attempt):
    if attempt.status != ComprehensionAttemptStatus.IN_PROGRESS:
        return None
    questions = _comprehension_attempt_questions(attempt)
    answered_question_ids = set(
        attempt.answers.values_list("question_id", flat=True)
    )
    next_question = next(
        (
            question
            for question in questions
            if question["id"] not in answered_question_ids
        ),
        None,
    )
    if next_question:
        if attempt.current_question != next_question["number"]:
            attempt.current_question = next_question["number"]
            attempt.save(update_fields=["current_question", "updated_at"])
        return next_question["number"]

    attempt.status = ComprehensionAttemptStatus.COMPLETED
    attempt.score = attempt.answers.filter(is_correct=True).count()
    attempt.total_questions = len(questions)
    attempt.completed_at = timezone.now()
    attempt.save(
        update_fields=[
            "status",
            "score",
            "total_questions",
            "completed_at",
            "updated_at",
        ]
    )
    return None


@require_POST
def comprehension_start(
    request,
    test_slug,
    mode=ComprehensionMode.ECRITE,
):
    action = request.POST.get("action", "continue")
    if action not in {"continue", "restart", "errors"}:
        return HttpResponseBadRequest("Action de test invalide.")

    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=request.user.pk)
        test = get_object_or_404(
            ComprehensionTest.objects.select_for_update(),
            slug=test_slug,
            mode=mode,
            is_active=True,
            is_published=True,
        )
        _prepare_comprehension_test(test)
        active_attempt = (
            ComprehensionAttempt.objects.select_for_update()
            .filter(
                user=request.user,
                test=test,
                status=ComprehensionAttemptStatus.IN_PROGRESS,
            )
            .first()
        )
        focused_snapshot = None
        if action == "errors" and active_attempt is None:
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
                status=ComprehensionAttemptStatus.COMPLETED,
            )
            wrong_question_ids = set(
                source_attempt.answers.filter(
                    is_correct=False,
                ).values_list("question_id", flat=True)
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
            focused_snapshot = {
                "practice_mode": "errors",
                "source_attempt_id": source_attempt.pk,
                "questions": focused_questions,
            }
        if active_attempt is None or action == "restart":
            content_snapshot = (
                focused_snapshot
                if focused_snapshot is not None
                else _build_comprehension_test_snapshot(test)
            )
            questions = content_snapshot["questions"]
            if not questions:
                return HttpResponseBadRequest("Ce test ne contient aucune question.")
            if active_attempt:
                active_attempt.status = ComprehensionAttemptStatus.ABANDONED
                active_attempt.completed_at = timezone.now()
                active_attempt.save(
                    update_fields=["status", "completed_at", "updated_at"]
                )
            active_attempt = ComprehensionAttempt.objects.create(
                user=request.user,
                test=test,
                current_question=questions[0]["number"],
                total_questions=len(questions),
                content_snapshot=content_snapshot,
            )
        resume_number = _sync_comprehension_attempt_position(active_attempt)

    if resume_number is None:
        return redirect(_comprehension_results_url(active_attempt))
    return redirect(
        _comprehension_question_url(
            active_attempt,
            resume_number,
        )
    )


def _comprehension_attempt(request, test_slug, attempt_id, mode):
    attempt = get_object_or_404(
        ComprehensionAttempt.objects.select_related("test"),
        pk=attempt_id,
        user=request.user,
        test__slug=test_slug,
        test__mode=mode,
    )
    _prepare_comprehension_test(attempt.test)
    return attempt


def _comprehension_question_context(attempt, question_number, error=""):
    questions = _comprehension_attempt_questions(attempt)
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

    answered_ids = set(
        attempt.answers.values_list("question_id", flat=True)
    )
    answer = (
        attempt.answers.select_related(
            "question",
            "selected_choice",
        ).filter(question_id=questions[question_index]["id"]).first()
        if questions[question_index]["id"] in answered_ids
        else None
    )
    question = questions[question_index]

    question_model = ComprehensionQuestion.objects.filter(
        pk=question["id"],
        test=attempt.test,
    ).first()
    if question_model is None:
        return None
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
    navigator_ids = [item["id"] for item in questions]
    marked_ids = _comprehension_study_marked_ids(attempt.user, navigator_ids)
    navigator = [
        {
            "number": item["number"],
            "question_id": item["id"],
            "is_answered": item["id"] in answered_ids,
            "is_current": item["id"] == question["id"],
            "is_to_study": item["id"] in marked_ids,
        }
        for item in questions
    ]
    is_to_study = question["id"] in marked_ids
    next_number = (
        questions[question_index + 1]["number"]
        if question_index + 1 < len(questions)
        else None
    )
    if (
        attempt.test.mode == ComprehensionMode.ORALE
        and answer
        and attempt.status == ComprehensionAttemptStatus.IN_PROGRESS
    ):
        # A learner can jump to any number, including the last one.
        remaining = questions[question_index + 1:] + questions[:question_index]
        next_number = next(
            (item["number"] for item in remaining if item["id"] not in answered_ids),
            None,
        )
    return {
        "attempt": attempt,
        "test": attempt.test,
        "group_number": attempt.test.group_number,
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
        "navigator": navigator,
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


def _is_listening_reveal(request, mode):
    return (
        mode == ComprehensionMode.ORALE
        and request.POST.get("action") == "reveal"
        and "choice" not in request.POST
    )


@require_http_methods(["GET", "POST"])
def comprehension_question(
    request,
    test_slug,
    attempt_id,
    number,
    mode=ComprehensionMode.ECRITE,
):
    attempt = _comprehension_attempt(
        request,
        test_slug,
        attempt_id,
        mode,
    )
    if (
        not attempt.test.is_active
        or not attempt.test.is_published
    ):
        return redirect(_comprehension_overview_url(attempt.test))
    if (
        attempt.status == ComprehensionAttemptStatus.COMPLETED
        and not (
            request.method == "GET"
            and request.GET.get("correction") == "1"
        )
    ):
        return redirect(_comprehension_results_url(attempt))
    if attempt.status == ComprehensionAttemptStatus.ABANDONED:
        return redirect(_comprehension_test_url(attempt.test))

    context = _comprehension_question_context(attempt, number)
    if context is None:
        with transaction.atomic():
            locked_attempt = get_object_or_404(
                ComprehensionAttempt.objects.select_for_update().select_related(
                    "test"
                ),
                pk=attempt.pk,
                user=request.user,
            )
            resume_number = _sync_comprehension_attempt_position(locked_attempt)
        if resume_number is None:
            return redirect(_comprehension_results_url(attempt))
        return redirect(
            _comprehension_question_url(locked_attempt, resume_number)
        )
    template = (
        "study/comprehension/co/question.html"
        if mode == ComprehensionMode.ORALE
        else "study/comprehension/comprehension_question.html"
    )
    if request.method != "POST":
        return render(request, template, context)

    if context["answer"] is not None:
        return redirect(_comprehension_question_url(attempt, number))
    selected_choice_id = request.POST.get("choice")
    reveal = _is_listening_reveal(request, mode)
    selected_choice_data = next(
        (
            choice
            for choice in context["choices"]
            if str(choice["id"]) == selected_choice_id
        ),
        None,
    )
    selected_choice = (
        ComprehensionChoice.objects.filter(
            pk=selected_choice_id,
            question=context["question_model"],
        ).first()
        if (
            selected_choice_data
            and selected_choice_id
            and selected_choice_id.isdecimal()
        )
        else None
    )
    if not reveal and (
        selected_choice is None or (mode == ComprehensionMode.ORALE and "action" in request.POST)
    ):
        context["answer_error"] = "Choisissez une réponse."
        return render(
            request,
            template,
            context,
            status=400,
        )

    with transaction.atomic():
        locked_attempt = get_object_or_404(
            ComprehensionAttempt.objects.select_for_update(),
            pk=attempt.pk,
            user=request.user,
        )
        if locked_attempt.status == ComprehensionAttemptStatus.COMPLETED:
            return redirect(
                f"{_comprehension_question_url(locked_attempt, number)}"
                "?correction=1"
            )
        if locked_attempt.status != ComprehensionAttemptStatus.IN_PROGRESS:
            return redirect(_comprehension_test_url(attempt.test))
        ComprehensionAnswer.objects.get_or_create(
            attempt=locked_attempt,
            question=context["question_model"],
            defaults={
                "selected_choice": selected_choice,
                "is_correct": not reveal and selected_choice_data["is_correct"],
                "question_snapshot": _snapshot_with_selected_choice(
                    context["question"],
                    "" if reveal else selected_choice_data["letter"],
                ),
            },
        )
        next_question_number = _sync_comprehension_attempt_position(locked_attempt)
        if next_question_number is None:
            return redirect(
                f"{_comprehension_question_url(locked_attempt, number)}"
                "?correction=1"
            )

    return redirect(_comprehension_question_url(attempt, number))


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
    if attempt.status == ComprehensionAttemptStatus.IN_PROGRESS:
        return redirect(
            _comprehension_question_url(attempt, attempt.current_question)
        )
    if attempt.status != ComprehensionAttemptStatus.COMPLETED:
        return redirect(_comprehension_test_url(attempt.test))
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

    submitted_answers = list(
        attempt.answers.select_related(
            "question",
            "selected_choice",
        )
        .order_by("question__number")
    )
    review_items = []
    marked_ids = _comprehension_study_marked_ids(
        request.user,
        [answer.question_id for answer in submitted_answers],
    )
    for answer in submitted_answers:
        question = _comprehension_answer_snapshot(answer)
        choices = question["choices"]
        is_to_study = answer.question_id in marked_ids
        result = "correcte" if answer.is_correct else "incorrecte"
        if answer.selected_choice_id is None:
            result = "réponse consultée"
        review_items.append(
            {
                "question": question,
                "map_label": f"Question {question['number']}, {result}",
                "choices": choices,
                "answer": answer,
                "selected_letter": (
                    question.get("selected_letter")
                    or answer.selected_letter
                ),
                "correct_choice": next(
                    (choice for choice in choices if choice["is_correct"]),
                    None,
                ),
                "is_to_study": is_to_study,
                "study_marker": _comprehension_study_marker(
                    mode=attempt.test.mode,
                    test_slug=attempt.test.slug,
                    question_id=answer.question_id,
                    number=answer.question.number,
                    is_to_study=is_to_study,
                ),
            }
        )
    return render(
        request,
        "study/comprehension/comprehension_results.html",
        {
            "attempt": attempt,
            "test": attempt.test,
            "group_number": attempt.test.group_number,
            "review_items": review_items,
            "wrong_count": attempt.total_questions - (attempt.score or 0),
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
