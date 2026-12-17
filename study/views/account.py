"""Authentication, account recovery, and settings views."""

from __future__ import annotations


from django.contrib.auth import (
    get_user_model,
    login as auth_login,
    logout as auth_logout,
    update_session_auth_hash,
)
from django.db import transaction
from django.db.utils import IntegrityError
from django.db.models import F, Prefetch
from django.db.models.functions import Coalesce
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST

from study.accounts import github_copilot
from study.accounts.services import (
    authenticate_with_throttle,
    generate_recovery_codes,
    login_throttle_key,
    provision_user_study_data,
    reset_pin_with_recovery,
    reserve_throttled_action,
)
from study.expression.ee.adoption import AdoptionUnavailable, adopt_ee2_defaults, preview_ee2_adoption
from ..forms import (
    ChangePinForm,
    CurrentPinForm,
    DeleteAccountForm,
    RecoveryForm,
    RegistrationForm,
    ResetProgressForm,
    UsernamePinForm,
)
from ..models import (
    Annotation,
    Card,
    CardState,
    ComprehensionAnswer,
    ComprehensionAttempt,
    ComprehensionQuestionOverride,
    ComprehensionQuestionStudy,
    ComprehensionTestCompletion,
    ComprehensionAttemptStatus,
    LearningLessonProgress,
    CourseAttempt,
    CourseProduction,
    LiveSimulation,
    EO2PracticeAttempt,
    EO2TopicStatus,
    MemoryQuestionProgress,
    PersonalQuestionResponse,
    PersonalResponse,
    PersonalTaskResponse,
    PersonalWritingResponse,
    ReviewLog,
    ReviewSession,
    Settings,
    ThemeVocabularyProgress,
    WritingResponseOverride,
    WritingSimulationAttempt,
    WritingSujetAdoptedActivity,
    WritingSujetCompletion,
    WrittenResponseCompletion,
    WrittenSubjectReset,
)

from .review import (
    _locked_review_session,
    _save_review_session,
)
from study.learning.practice import lock_course_user, public_snapshot
from study.simulation.oral_jobs import lock_simulations

ACCOUNT_EXPORT_VERSION = 20


def _auth_redirect(request):
    candidate = request.POST.get("next") or request.GET.get("next")
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return reverse("study:dashboard")


def _auth_next_value(request):
    return request.POST.get("next") or request.GET.get("next", "")


@never_cache
@sensitive_post_parameters("pin")
def login_view(request):
    if request.user.is_authenticated:
        return redirect(_auth_redirect(request))
    form = UsernamePinForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        username = form.cleaned_data["username"]
        pin = form.cleaned_data["pin"]
        user, _ = authenticate_with_throttle(request, username, pin)
        if user is None:
            form.add_error(
                None,
                "Connexion impossible. Vérifiez vos identifiants ou réessayez plus tard.",
            )
        else:
            provision_user_study_data(user)
            auth_login(request, user)
            return redirect(_auth_redirect(request))
    return render(
        request,
        "study/auth/login.html",
        {"form": form, "next": _auth_next_value(request)},
    )


@never_cache
@sensitive_post_parameters("pin", "pin_confirm")
def register_view(request):
    if request.user.is_authenticated:
        return redirect(_auth_redirect(request))
    form = RegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        throttle_key = login_throttle_key(
            request,
            "",
            purpose="registration",
        )
        if reserve_throttled_action(throttle_key):
            form.add_error(
                None,
                "Création temporairement indisponible. Réessayez plus tard.",
            )
        else:
            try:
                with transaction.atomic():
                    user = get_user_model().objects.create_user(
                        username=form.cleaned_data["username"],
                        password=form.cleaned_data["pin"],
                    )
                    provision_user_study_data(user)
                    recovery_codes = generate_recovery_codes(user)
            except IntegrityError:
                if not get_user_model().objects.filter(
                    username__iexact=form.cleaned_data["username"]
                ).exists():
                    raise
                form.add_error(
                    "username",
                    "Ce nom d'utilisateur est déjà utilisé.",
                )
            else:
                auth_login(
                    request,
                    user,
                    backend="django.contrib.auth.backends.ModelBackend",
                )
                request.session["new_recovery_codes"] = recovery_codes
                request.session["post_recovery_redirect"] = _auth_redirect(
                    request
                )
                return redirect("study:recovery_codes")
    return render(
        request,
        "study/auth/register.html",
        {"form": form, "next": _auth_next_value(request)},
    )


@never_cache
@sensitive_post_parameters(
    "recovery_code",
    "new_pin",
    "new_pin_confirm",
)
def recover_account(request):
    if request.user.is_authenticated:
        return redirect(_auth_redirect(request))
    form = RecoveryForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user, recovery_codes, _ = reset_pin_with_recovery(
            request,
            form.cleaned_data["username"],
            form.cleaned_data["recovery_code"],
            form.cleaned_data["new_pin"],
        )
        if user is None:
            form.add_error(
                None,
                "Récupération impossible. Vérifiez les informations ou "
                "réessayez plus tard.",
            )
        else:
            auth_login(
                request,
                user,
                backend="django.contrib.auth.backends.ModelBackend",
            )
            request.session["new_recovery_codes"] = recovery_codes
            request.session["post_recovery_redirect"] = _auth_redirect(request)
            return redirect("study:recovery_codes")
    return render(
        request,
        "study/auth/recover.html",
        {"form": form, "next": _auth_next_value(request)},
    )


@never_cache
def recovery_codes_view(request):
    codes = request.session.pop("new_recovery_codes", [])
    next_url = request.session.pop(
        "post_recovery_redirect",
        reverse("study:dashboard"),
    )
    return render(
        request,
        "study/auth/recovery_codes.html",
        {"recovery_codes": codes, "next_url": next_url},
    )


@require_POST
def logout_view(request):
    auth_logout(request)
    return redirect("study:login")


_SETTINGS_SECTIONS = {
    "compte": ("Compte", "users"),
    "donnees": ("Données", "file-text"),
    "actions": ("Actions irréversibles", "alert-triangle"),
}


def _render_settings(request, *, section="compte", status=200, **forms):
    settings_url = reverse("study:settings")
    context = {
        "section": section,
        "settings_nav": [
            {
                "key": key, "label": label, "icon": icon,
                "url": settings_url if key == "compte" else f"{settings_url}?section={key}",
            }
            for key, (label, icon) in _SETTINGS_SECTIONS.items()
        ],
        "was_reset": request.GET.get("reset") == "1",
        "was_unsuspended": request.GET.get("unsuspended") == "1",
        "pin_changed": request.GET.get("pin_changed") == "1",
    }
    if section == "compte":
        copilot_link = github_copilot.link_status(request)
        context.update(
            copilot_linked=copilot_link is not None,
            copilot_expired=copilot_link is not None and copilot_link[1] <= timezone.now(),
            change_pin_form=ChangePinForm(request.user, auto_id="id_change_pin_%s"),
            recovery_codes_form=CurrentPinForm(request.user, auto_id="id_recovery_codes_%s"),
        )
    elif section == "donnees":
        context["suspended_count"] = Card.objects.filter(
            user=request.user,
            suspended=True,
        ).count()
        context["ee2_defaults_adopted"] = request.GET.get("ee2_defaults") == "adopted"
    else:
        context.update(
            reset_form=ResetProgressForm(request.user, auto_id="id_reset_progress_%s"),
            delete_account_form=DeleteAccountForm(request.user, auto_id="id_delete_account_%s"),
        )
    context.update(forms)
    return render(request, "study/account/settings.html", context, status=status)


@never_cache
@sensitive_post_parameters("current_pin")
def settings_view(request):
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "unsuspend_all":
            Card.objects.filter(
                user=request.user,
                suspended=True,
            ).update(suspended=False)
            return redirect(reverse("study:settings", query={"section": "donnees", "unsuspended": 1}))
        if action == "adopt_ee2_defaults":
            form = CurrentPinForm(request.user, request.POST)
            if not form.is_valid():
                return _ee2_defaults_preview(request, form=form, status=400)
            try:
                adopt_ee2_defaults(request.user, request.POST.get("snapshot", ""))
            except AdoptionUnavailable:
                return _ee2_defaults_preview(request, status=409)
            return redirect(reverse("study:settings", query={"section": "donnees", "ee2_defaults": "adopted"}))
        return HttpResponseBadRequest("Invalid settings action.")
    section = request.GET.get("section")
    if section == "donnees" and request.GET.get("ee2_defaults") == "preview":
        return _ee2_defaults_preview(request)
    return _render_settings(request, section=section if section in _SETTINGS_SECTIONS else "compte")


def _ee2_defaults_preview(request, *, form=None, status=200):
    error = ""
    try:
        preview = preview_ee2_adoption(request.user)
    except AdoptionUnavailable:
        preview = None
        error = "Certaines copies ne correspondent pas aux modèles actuels. Aucune n’a été supprimée."
    else:
        if status == 409:
            error = "La confirmation n’est plus valide ou un surlignage est en conflit. Rien n’a été supprimé."
        elif preview is None:
            error = "Vous n’avez aucune copie personnelle ou version masquée pour cette tâche."
    return _render_settings(
        request, section="donnees", status=status, ee2_defaults_preview=preview,
        ee2_defaults_error=error, ee2_defaults_form=form or CurrentPinForm(request.user),
    )


@require_POST
@sensitive_post_parameters("current_pin", "new_pin", "new_pin_confirm")
def change_pin(request):
    form = ChangePinForm(
        request.user,
        request.POST,
        auto_id="id_change_pin_%s",
    )
    if not form.is_valid():
        return _render_settings(
            request,
            status=400,
            change_pin_form=form,
        )
    request.user.set_password(form.cleaned_data["new_pin"])
    request.user.save(update_fields=["password"])
    update_session_auth_hash(request, request.user)
    return redirect(reverse("study:settings") + "?pin_changed=1")


@require_POST
@sensitive_post_parameters("current_pin")
def regenerate_recovery_codes(request):
    form = CurrentPinForm(
        request.user,
        request.POST,
        auto_id="id_recovery_codes_%s",
    )
    if not form.is_valid():
        return _render_settings(
            request,
            status=400,
            recovery_codes_form=form,
        )
    request.session["new_recovery_codes"] = generate_recovery_codes(
        request.user
    )
    request.session["post_recovery_redirect"] = reverse("study:settings")
    return redirect("study:recovery_codes")


@require_POST
@sensitive_post_parameters("current_pin")
def reset_progress(request):
    form = ResetProgressForm(
        request.user,
        request.POST,
        auto_id="id_reset_progress_%s",
    )
    if not form.is_valid():
        return _render_settings(
            request,
            section="actions",
            status=400,
            reset_form=form,
        )
    with transaction.atomic():
        lock_course_user(request.user)
        session = _locked_review_session(request.user)
        Card.objects.filter(user=request.user).update(
            state=CardState.NEW,
            due=None,
            interval_days=0.0,
            ease=2.5,
            reps=0,
            lapses=0,
            learning_step=0,
            last_reviewed=None,
            last_rating=None,
            needs_revisit=False,
            revisit_added_at=None,
            suspended=False,
            started_at=None,
            response_practice_started_at=None,
            subject_completed_at=None,
            subject_status_reset_at=None,
            subject_started_at=None,
        )
        ReviewLog.objects.filter(user=request.user).delete()
        ComprehensionAttempt.objects.filter(user=request.user).delete()
        ComprehensionTestCompletion.objects.filter(user=request.user).delete()
        ComprehensionQuestionOverride.objects.filter(
            user=request.user, kind=ComprehensionQuestionOverride.Kind.COMPLETED,
        ).delete()
        ComprehensionQuestionStudy.objects.filter(user=request.user).delete()
        WritingSujetCompletion.objects.filter(user=request.user).delete()
        WritingSujetAdoptedActivity.objects.filter(user=request.user).delete()
        WrittenResponseCompletion.objects.filter(user=request.user).delete()
        WrittenSubjectReset.objects.filter(user=request.user).delete()
        LearningLessonProgress.objects.filter(user=request.user).delete()
        CourseAttempt.objects.filter(user=request.user).delete()
        CourseProduction.objects.filter(user=request.user).delete()
        WritingSimulationAttempt.objects.filter(user=request.user).delete()
        simulations = LiveSimulation.objects.filter(user=request.user)
        lock_simulations(simulations)
        simulations.delete()
        EO2PracticeAttempt.objects.filter(user=request.user).delete()
        EO2TopicStatus.objects.filter(user=request.user).delete()
        MemoryQuestionProgress.objects.filter(user=request.user).delete()
        ThemeVocabularyProgress.objects.filter(user=request.user).delete()
        _save_review_session(session, {}, clear_pass=True)
    return redirect(reverse("study:settings", query={"section": "actions", "reset": 1}))


@require_GET
def export_account(request):
    cards = []
    for card in (
        Card.objects.filter(user=request.user)
        .select_related("response", "phrase")
        .only(
            "pk",
            "card_type",
            "response_id",
            "response__content_key",
            "phrase_id",
            "phrase__phrase_id",
            "state",
            "due",
            "interval_days",
            "ease",
            "reps",
            "lapses",
            "learning_step",
            "last_reviewed",
            "last_rating",
            "projection_review_boundary",
            "needs_revisit",
            "revisit_added_at",
            "suspended",
            "started_at",
            "response_practice_started_at",
            "subject_completed_at",
            "subject_status_reset_at",
            "subject_started_at",
            "created_at",
        )
        .order_by("pk")
    ):
        cards.append(
            {
                "id": card.pk,
                "card_type": card.card_type,
                "response_key": (
                    card.response.content_key if card.response_id else None
                ),
                "phrase_id": (
                    card.phrase.phrase_id if card.phrase_id else None
                ),
                "state": card.state,
                "due": card.due,
                "interval_days": card.interval_days,
                "ease": card.ease,
                "reps": card.reps,
                "lapses": card.lapses,
                "learning_step": card.learning_step,
                "last_reviewed": card.last_reviewed,
                "last_rating": card.last_rating,
                "projection_review_boundary": card.projection_review_boundary,
                "needs_revisit": card.needs_revisit,
                "revisit_added_at": card.revisit_added_at,
                "suspended": card.suspended,
                "started_at": card.started_at,
                "response_practice_started_at": (
                    card.response_practice_started_at
                ),
                "subject_completed_at": card.subject_completed_at,
                "subject_status_reset_at": card.subject_status_reset_at,
                "subject_started_at": card.subject_started_at,
                "created_at": card.created_at,
            }
        )
    review_logs = list(
        ReviewLog.objects.filter(user=request.user)
        .order_by("reviewed_at", "pk")
        .values(
            "id",
            "card_id",
            "reviewed_at",
            "rating",
            "state_before",
            "state_after",
            "interval_before",
            "interval_after",
            "ease_before",
            "ease_after",
            "elapsed_ms",
            "card_before",
        )
    )
    annotations = list(
        Annotation.objects.filter(user=request.user)
        .order_by("created_at", "pk")
        .values(
            "id",
            "task_id",
            "kind",
            "title",
            "body",
            "quote",
            "source_path",
            "source_key",
            "source_title",
            "source_prompt_id",
            "start_offset",
            "end_offset",
            "prefix",
            "suffix",
            "hidden_on_source",
            "study_later",
            "is_pinned",
            "completed_at",
            "created_at",
            "updated_at",
        )
    )
    personal_responses = [
        {
            "response_key": personal.response.content_key,
            "source_prompt_id": personal.source_prompt_id,
            "is_active": personal.is_active,
            "reformulation": personal.reformulation,
            "position": personal.position,
            "position_claire": personal.position_claire,
            "arguments": personal.arguments,
            "nuance": personal.nuance,
            "conclusion": personal.conclusion,
            "created_at": personal.created_at,
            "updated_at": personal.updated_at,
        }
        for personal in PersonalResponse.objects.filter(
            user=request.user
        )
        .select_related("response")
        .only(
            "response_id",
            "response__content_key",
            "source_prompt_id",
            "is_active",
            "reformulation",
            "position",
            "position_claire",
            "arguments",
            "nuance",
            "conclusion",
            "created_at",
            "updated_at",
        )
    ]
    comprehension_attempts = []
    for attempt in (
        ComprehensionAttempt.objects.filter(user=request.user)
        .select_related("test")
        .only(
            "test_id",
            "test__slug",
            "status",
            "current_question",
            "counts_for_progress",
            "is_simulation",
            "audio_played",
            "score",
            "total_questions",
            "content_snapshot",
            "started_at",
            "updated_at",
            "completed_at",
        )
        .prefetch_related(
            Prefetch(
                "answers",
                queryset=ComprehensionAnswer.objects.select_related(
                    "question",
                    "selected_choice",
                ).only(
                    "attempt_id",
                    "question_id",
                    "question__content_key",
                    "selected_choice_id",
                    "selected_choice__letter",
                    "is_correct",
                    "question_snapshot",
                    "submitted_at",
                ),
            )
        )
    ):
        comprehension_attempts.append(
            {
                "test": attempt.test.slug,
                "status": attempt.status,
                "current_question": attempt.current_question,
                "counts_for_progress": attempt.counts_for_progress,
                "is_simulation": attempt.is_simulation,
                "audio_played": attempt.audio_played,
                "score": attempt.score,
                "total_questions": attempt.total_questions,
                "content_snapshot": (
                    attempt.content_snapshot
                    if attempt.status == ComprehensionAttemptStatus.COMPLETED
                    else {}
                ),
                "started_at": attempt.started_at,
                "updated_at": attempt.updated_at,
                "completed_at": attempt.completed_at,
                "answers": [
                    {
                        "question_key": answer.question.content_key,
                        "selected_choice": answer.selected_letter,
                        **({
                            "is_correct": answer.is_correct,
                            "question_snapshot": answer.question_snapshot,
                        } if not attempt.is_simulation or attempt.status == ComprehensionAttemptStatus.COMPLETED else {}),
                        "submitted_at": answer.submitted_at,
                    }
                    for answer in attempt.answers.all()
                ],
            }
        )
    session = ReviewSession.load(request.user)
    settings = Settings.load(request.user)
    writing_simulation_attempts = [
        {
            "id": item.pk,
            "task": item.task.slug if item.task else "",
            "sujet": item.sujet.slug if item.sujet else item.snapshot.get("sujet_slug", ""),
            "snapshot": item.snapshot,
            "body": item.body,
            **({"position_body": item.position_body} if "documents" in item.snapshot else {}),
            "status": item.status,
            "started_at": item.started_at,
            "deadline_at": item.deadline_at,
            "last_saved_at": item.last_saved_at,
            "submitted_at": item.submitted_at,
            "word_count": item.word_count,
            "evaluation_status": item.evaluation_status,
            "evaluation": item.evaluation,
            **({"proposal_edits": item.proposal_edits} if item.proposal_edits else {}),
            "evaluation_error": item.evaluation_error,
            "evaluation_started_at": item.evaluation_started_at,
            "evaluated_at": item.evaluated_at,
        }
        for item in WritingSimulationAttempt.objects.filter(user=request.user)
        .select_related("task", "sujet")
        .order_by("started_at", "pk")
    ]
    payload = {
        "format": "heureux-account-export",
        "version": ACCOUNT_EXPORT_VERSION,
        "exported_at": timezone.now(),
        "account": {
            "username": request.user.get_username(),
            "date_joined": request.user.date_joined,
        },
        "settings": {
            "new_cards_per_day": settings.new_cards_per_day,
            "max_reviews_per_day": settings.max_reviews_per_day,
        },
        "review_session": {
            "current_card_id": session.current_card_id,
            "previous_card_id": session.previous_card_id,
            "previous_review_id": session.previous_review_id,
            "scope": session.scope,
            "revisit_seen_card_ids": session.revisit_seen_card_ids,
            "updated_at": session.updated_at,
        },
        "cards": cards,
        "review_logs": review_logs,
        "annotations": annotations,
        "personal_responses": personal_responses,
        "oral_state_snapshots": list(request.user.oral_state_snapshots.values(
            "id", "response_id", "kind", "source_id", "digest", "payload", "created_at",
        )),
        "personal_writing_responses": [
            {
                "part": personal.sujet.task.part.slug,
                "task": personal.sujet.task.slug,
                "sujet": personal.sujet.slug,
                "body": personal.body,
                "created_at": personal.created_at,
                "updated_at": personal.updated_at,
            }
            for personal in PersonalWritingResponse.objects.filter(
                user=request.user
            )
            .select_related("sujet__task__part")
            .order_by("created_at", "pk")
        ],
        "writing_response_overrides": [
            {
                "part": override.sujet.task.part.slug,
                "task": override.sujet.task.slug,
                "sujet": override.sujet.slug,
                "version_key": override.version_key,
                "body": override.body,
                "is_deleted": override.is_deleted,
                "updated_at": override.updated_at,
            }
            for override in WritingResponseOverride.objects.filter(user=request.user)
            .select_related("sujet__task__part")
            .order_by("updated_at", "pk")
        ],
        "personal_question_responses": [
            {
                "part": personal.task.part.slug,
                "task": personal.task.slug,
                "question_key": personal.question_key,
                "body": personal.body,
                "created_at": personal.created_at,
                "updated_at": personal.updated_at,
            }
            for personal in PersonalQuestionResponse.objects.filter(
                user=request.user
            )
            .select_related("task__part")
            .order_by("created_at", "pk")
        ],
        "personal_task_responses": [
            {
                "part": personal.task.part.slug,
                "task": personal.task.slug,
                "body": personal.body,
                "created_at": personal.created_at,
                "updated_at": personal.updated_at,
            }
            for personal in PersonalTaskResponse.objects.filter(
                user=request.user
            )
            .select_related("task__part")
            .order_by("created_at", "pk")
        ],
        "comprehension_attempts": comprehension_attempts,
        "course_attempts": [
            {
                "id": item.pk, "lesson_id": item.lesson_id,
                "content_version": item.content_version, "mode": item.mode,
                "status": item.status, "independent": item.independent,
                "criterion_met": item.criterion_met, "results": item.results,
                "events": item.events, "review_of": item.review_of_id,
                "started_at": item.started_at, "submitted_at": item.submitted_at,
                "snapshot": item.snapshot if item.status == "completed" else public_snapshot(item),
            }
            for item in CourseAttempt.objects.filter(user=request.user).order_by("started_at", "pk")
        ],
        "course_productions": [
            {
                "id": item.pk, "lesson_id": item.lesson_id,
                "content_version": item.content_version, "task_snapshot": item.task_snapshot,
                "body": item.body, "created_at": item.created_at,
                "self_reviewed_at": item.self_reviewed_at,
            }
            for item in CourseProduction.objects.filter(user=request.user).order_by("created_at", "pk")
        ],
        "eo2_simulation_status": list(EO2TopicStatus.objects.filter(user=request.user).values(
            "subject_key", "done")),
        "eo2_simulation_history": list(EO2PracticeAttempt.objects.filter(user=request.user).order_by("created_at").values(
            "subject_key", "attempt", "vocal", "created_at", "live_simulation_id")),
        "writing_simulation_attempts": writing_simulation_attempts,
        "ee1_simulation_attempts": [
            item for item in writing_simulation_attempts if item["task"] == "tache-1"
        ],
        "ee2_simulation_attempts": [
            item for item in writing_simulation_attempts if item["task"] == "tache-2"
        ],
        "live_simulations": [
            {
                "id": item.pk, "subject_key": item.subject_key, "rows": item.rows, "snapshot": item.snapshot,
                "elapsed_ms": item.elapsed_ms, "report": item.report, "created_at": item.created_at,
                **({"provider_reports": item.provider_reports} if item.provider_reports else {}),
            }
            for item in LiveSimulation.objects.filter(user=request.user).order_by("created_at", "pk")
        ],
        "comprehension_test_completions": [
            {
                "test": completion.test.slug,
                "completed_at": completion.completed_at,
            }
            for completion in ComprehensionTestCompletion.objects.filter(
                user=request.user
            )
            .select_related("test")
            .order_by("completed_at", "pk")
        ],
        "comprehension_question_overrides": list(
            ComprehensionQuestionOverride.objects.filter(user=request.user)
            .order_by("pk").values("kind", "marked", question_key=F("question__content_key"))
        ),
        "comprehension_question_studies": [
            {
                "question_key": marker.question.content_key,
                "test": marker.question.test.slug,
                "mode": marker.question.test.mode,
                "created_at": marker.created_at,
            }
            for marker in ComprehensionQuestionStudy.objects.filter(
                user=request.user
            )
            .select_related("question__test")
            .order_by("created_at", "pk")
        ],
        "writing_sujet_completions": [
            {
                "part": completion.sujet.task.part.slug,
                "task": completion.sujet.task.slug,
                "sujet": completion.sujet.slug,
                "completed_at": completion.completed_at,
            }
            for completion in WritingSujetCompletion.objects.filter(
                user=request.user
            )
            .select_related("sujet__task__part")
            .order_by("completed_at", "pk")
        ],
        "writing_sujet_adopted_activity": list(
            WritingSujetAdoptedActivity.objects.filter(user=request.user)
            .order_by("started_at", "pk").values(
                "started_at", "latest_at", part=F("sujet__task__part__slug"),
                task=F("sujet__task__slug"), sujet_slug=F("sujet__slug"),
            )
        ),
        "written_response_completions": list(
            WrittenResponseCompletion.objects.filter(user=request.user)
            .order_by("completed_at", "pk")
            .values("completed_at", response_key=F("response__content_key"))
        ),
        "written_subject_resets": list(
            request.user.written_subject_resets.order_by("reset_at", "pk").values(
                "reset_at", response_key=F("response__content_key"), sujet_slug=F("sujet__slug"),
                task=Coalesce("sujet__task__slug", "response__theme__task__slug"),
            )
        ),
        "subject_retries": [
            {"response_key": response_key, "sujet": sujet, "formulation_key": formulation_key,
             "part": part, "task": task, "test": test_slug, "created_at": created_at}
            for created_at, response_key, sujet, formulation_key, part, task, test_slug in request.user.subject_retries
            .order_by("created_at", "pk").values_list(
                "created_at",
                "response__content_key",
                "sujet__slug",
                "formulation_key",
                Coalesce("response__theme__task__part__slug", "sujet__task__part__slug", "training_task__part__slug"),
                Coalesce("response__theme__task__slug", "sujet__task__slug", "training_task__slug"),
                "comprehension_test__slug",
            )
        ],
        "learning_lesson_progress": [
            {
                "lesson_id": item.lesson_id,
                "started_at": item.started_at,
                "completed_at": item.completed_at,
            }
            for item in LearningLessonProgress.objects.filter(
                user=request.user
            ).order_by("started_at", "pk")
        ],
        "memory_question_progress": [
            {
                "memory_number": item.memory_number,
                "question_key": item.question_key,
                "completed_at": item.completed_at,
            }
            for item in MemoryQuestionProgress.objects.filter(
                user=request.user
            ).order_by("memory_number", "completed_at", "pk")
        ],
        "theme_vocabulary_progress": [
            {
                "phrase_id": item.phrase.phrase_id,
                "completed_at": item.completed_at,
            }
            for item in ThemeVocabularyProgress.objects.filter(
                user=request.user
            )
            .select_related("phrase")
            .order_by("completed_at", "pk")
        ],
    }
    response = JsonResponse(
        payload,
        json_dumps_params={"ensure_ascii": False, "indent": 2},
    )
    response["Content-Disposition"] = (
        f'attachment; filename="heureux-{request.user.get_username()}.json"'
    )
    return response


@require_POST
@sensitive_post_parameters("current_pin")
def delete_account(request):
    form = DeleteAccountForm(
        request.user,
        request.POST,
        auto_id="id_delete_account_%s",
    )
    if not form.is_valid():
        return _render_settings(
            request,
            section="actions",
            status=400,
            delete_account_form=form,
        )
    user = request.user
    with transaction.atomic():
        lock_course_user(user)
        lock_simulations(LiveSimulation.objects.filter(user=user))
        user.delete()
    auth_logout(request)
    return redirect(reverse("study:login") + "?deleted=1")
