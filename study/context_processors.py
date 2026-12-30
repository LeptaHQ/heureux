"""Template context shared across the authenticated application shell."""

from django.conf import settings
from django.urls import reverse

from .accounts import github_copilot
from .accounts.permissions import is_account_admin
from .accounts.access import access_for
from .models import ComprehensionMode, ReviewSession
from .views.github_copilot import notice as copilot_notice
from .views.helpers import active_task_for_request


COMPREHENSION_ROUTES = {
    "comprehension_hub",
    "comprehension_overview",
    "comprehension_study_list",
    "comprehension_error_list",
    "comprehension_group",
    "comprehension_test",
    "comprehension_question_study",
    "reading_quick_review",
    "comprehension_start",
    "comprehension_question",
    "comprehension_results",
    "comprehension_oral_overview",
    "comprehension_oral_study_list",
    "comprehension_oral_error_list",
    "comprehension_oral_test",
    "comprehension_oral_question_study",
    "listening_quick_review",
    "comprehension_oral_start",
    "comprehension_oral_question",
    "comprehension_oral_results",
    "comprehension_vocabulary",
    "comprehension_test_vocabulary",
    "comprehension_oral_vocabulary",
    "comprehension_oral_test_vocabulary",
}
LEARNING_ROUTES = {
    "learn",
    "learn_lesson",
    "learn_lesson_progress",
    "learn_lesson_start",
    "course_lesson",
    "course_lesson_progress",
    "course_lesson_start",
    "course_practice",
    "course_attempt",
    "course_production_create",
    "course_production",
}
EXPRESSION_ROUTES = {
    "expression",
    "part_detail",
    "task_detail",
    "eo_tache_one_response",
    "task_browse",
    "task_memories",
    "task_memory_detail",
    "task_subject_batch",
    "task_subject_detail",
    "theme_detail",
    "task_family_detail",
    "response_detail",
    "edit_response",
    "writing_sujet_detail",
    "writing_sujet_edit",
    "task_review_hub",
    "task_phrases",
    "task_vocabulary_theme",
    "task_vocabulary_category",
}
SIMULATION_ROUTES = {
    "simulation", "simulation_track", "eo_tache_two_live", "eo_tache_three_live",
    "eo2_topic_picker", "eo2_topic_history", "ee1_simulation", "ee2_simulation",
    "ee1_simulation_start", "ee1_simulation_attempt", "ee1_subject_picker",
    "ee2_simulation_start", "ee2_simulation_attempt", "ee2_subject_picker",
    "ee3_simulation", "ee3_simulation_start", "ee3_simulation_attempt", "ee3_subject_picker",
    "eo3_topic_picker", "listening_simulation", "reading_simulation",
}
NOTES_ROUTES = {
    "notes_overview",
    "general_notes",
    "custom_notes",
    "comprehension_notes",
    "task_notes",
    "annotation_search",
    "annotation_study",
    "general_annotation_study",
    "custom_annotation_study",
    "comprehension_annotation_study",
    "task_annotation_study",
}
STATS_ROUTES = {"stats", "part_stats", "task_stats"}
VOCABULARY_COLLECTION_ROUTES = {
    "vocabulary", "vocabulary_category", "part_vocabulary",
    "task_phrases", "task_vocabulary_theme", "task_vocabulary_category",
    "comprehension_vocabulary", "comprehension_test_vocabulary",
    "comprehension_oral_vocabulary", "comprehension_oral_test_vocabulary",
}
# Routes where ``?task=`` selects rows to list rather than naming a content
# scope: the notes search filters on a task id, so reading it as a slug would
# only ever cost a lookup that misses.
TASK_PARAM_ROUTES_WITHOUT_SCOPE = {"annotation_search"}


def _empty_globals():
    return {
        "app_name": "Heureux",
        "annotation_task": None,
        "content_task": None,
        "active_nav_area": "",
    }


def _explicit_task(request):
    """Resolve only task scope explicitly encoded by the current page."""
    match = request.resolver_match
    kwargs = match.kwargs if match else {}
    part_slug = kwargs.get("part_slug")
    task_slug = kwargs.get("task_slug")
    if match and match.url_name in {"eo_tache_two_live", "eo_tache_three_live"}:
        part_slug = "eo"

    data = (
        {}
        if match and match.url_name in TASK_PARAM_ROUTES_WITHOUT_SCOPE
        else (request.POST if request.method == "POST" else request.GET)
    )
    part_slug = part_slug or (data.get("part") or "").strip()
    task_slug = task_slug or (data.get("task") or "").strip()

    if not task_slug and match and match.url_name == "review":
        saved_scope = ReviewSession.load(request.user).scope
        if isinstance(saved_scope, dict):
            part_slug = saved_scope.get("part")
            task_slug = saved_scope.get("task")

    # Views that route by task resolve the same row; the request-scoped cache
    # means the shell reads it back instead of querying for it again.
    return active_task_for_request(request, part_slug, task_slug)


def _active_nav_area(request):
    match = request.resolver_match
    route_name = match.url_name if match else ""
    if route_name == "dashboard":
        return "home"
    if route_name in LEARNING_ROUTES:
        return "learn"
    if route_name in COMPREHENSION_ROUTES:
        return "comprehension"
    if route_name in EXPRESSION_ROUTES:
        return "expression"
    if route_name in SIMULATION_ROUTES:
        return "simulation"
    if route_name in NOTES_ROUTES:
        return "notes"
    if route_name in STATS_ROUTES:
        return "stats"
    if route_name in {
        "review",
        "part_review",
        "task_review",
        "comprehension_vocabulary_review",
        "comprehension_oral_vocabulary_review",
        "revisit_list",
        "part_revisit_list",
        "task_revisit_list",
    }:
        data = request.POST if request.method == "POST" else request.GET
        scope = {
            key: (data.get(key) or "").strip()
            for key in ("kind", "content")
        }
        if not any(scope.values()) and route_name in {
            "review",
            "part_review",
            "task_review",
        }:
            saved_scope = ReviewSession.load(request.user).scope
            if isinstance(saved_scope, dict):
                scope.update(
                    {
                        key: (saved_scope.get(key) or "").strip()
                        for key in ("kind", "content")
                    }
                )
            if not any(scope.values()):
                return "expression"
        if route_name in {
            "comprehension_vocabulary_review",
            "comprehension_oral_vocabulary_review",
        }:
            return "comprehension"
        if route_name in {
            "part_review",
            "task_review",
            "part_revisit_list",
            "task_revisit_list",
        }:
            return "expression"
        if (
            scope["kind"] in {"spine", "theme_vocab"}
            or scope["content"] == "spine"
        ):
            return "expression"
        return ""
    return ""


def _offline_paths(access):
    paths = [
        reverse("study:task_detail", args=[part, task])
        for part in access.parts for task in access.task_slugs(part)
    ]
    if access.learn:
        paths.append(reverse("study:learn"))
    if ComprehensionMode.ECRITE in access.modes:
        paths.append(reverse("study:comprehension_overview"))
    if ComprehensionMode.ORALE in access.modes:
        paths.append(reverse("study:comprehension_oral_overview"))
    if access.simulations:
        paths.append(reverse("study:simulation"))
    return " ".join(paths)


def study_globals(request):
    """The handful of values every authenticated study page's shell needs.

    This runs on every page, so it stays free of aggregates. Individual pages
    compute the counts they display themselves.
    """
    match = request.resolver_match
    if (
        not request.user.is_authenticated
        or not match
        or match.namespace != "study"
    ):
        return _empty_globals()

    task = _explicit_task(request)
    account_admin = is_account_admin(request.user)
    access = getattr(request, "access", None) or access_for(request.user)
    return {
        "app_name": "Heureux",
        "annotation_task": task,
        "content_task": task,
        "active_nav_area": _active_nav_area(request),
        "nav_is_account_admin": account_admin,
        "access": access,
        "offline_paths": _offline_paths(access) if (
            not access.learn or access.restricted_practice or not access.simulations
        ) else None,
        "copilot_notice": copilot_notice(request),
        "nav_connect_github": (
            github_copilot.configuration() is not None and not github_copilot.active_link_id(request)
        ),
        "french_audio_enabled": settings.FRENCH_AUDIO_ENABLED,
        "french_audio_configured": bool(settings.ELEVENLABS_VOICE_ID),
        "translation_server_first": bool(settings.DEEPL_API_KEY),
        **({
            "default_collection_view": "table",
            "collection_view_preference": "vocabularyCollectionViewMode",
        } if match.url_name in VOCABULARY_COLLECTION_ROUTES else {}),
    }
