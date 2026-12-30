"""Account grants for study routes and shared practice/exam endpoints."""

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.core.exceptions import PermissionDenied
from django.db.models import CharField, Exists, OuterRef, Q, Value
from django.db.models.functions import Cast, Concat
from django.db.models.lookups import StartsWith
from django.urls import reverse

from study.catalogue.retirement import retired_task_filter
from study.models import AccountAccess, Annotation, ComprehensionAttempt, ComprehensionMode, Phrase, PhraseTier, Task

from .permissions import is_account_admin


class AccountBackend(ModelBackend):
    def get_user(self, user_id):
        # Read current grants with the session user, not from a session snapshot.
        user = get_user_model().objects.select_related("feature_access").filter(pk=user_id).first()
        return user if user and self.user_can_authenticate(user) else None


def access_for(user):
    if user is not None and not is_account_admin(user):
        access = getattr(user, "feature_access", None)
        if access is not None:
            return access
    return AccountAccess()


def require_attempt_access(user, mode, *, simulation):
    access = access_for(user)
    if mode not in (access.simulation_modes if simulation else access.modes):
        raise PermissionDenied


def is_simulation_route(match, path):
    return (
        path.startswith("/simulation/") or match.url_name == "eo_tache_two_interaction"
        or (match.url_name or "").startswith(("eo_tache_two_live", "eo_tache_three_live"))
        or match.kwargs.get("target_type") == "training"
    )


def route_allowed(match, path, access):
    name = match.url_name
    if path.startswith("/apprendre/"):
        return access.learn
    if name == "expression":
        return bool(access.parts)
    if name == "comprehension_hub":
        return bool(access.modes)
    if name == "simulation":
        return access.simulations
    if name in {"reading_simulation", "listening_simulation"}:
        return match.kwargs["mode"] in access.simulation_modes
    if name == "offline_theme":
        return match.kwargs["task_slug"] in access.task_slugs(match.kwargs["part_slug"])
    if path.startswith(("/expression/", "/simulation/")):
        # Fixed audio, formulation and live routes don't all supply task kwargs.
        _, _, direction, task, *_ = path.split("/")
        part = "ee" if direction == "ecrite" else "eo"
        simulation = is_simulation_route(match, path)
        if not simulation and not access.restricted_practice:
            return True
        tasks = access.task_slugs(part, simulation=simulation)
        if name in {"task_notes", "task_annotation_study"}:
            # Simulation annotations share the task's notes folder, not its practice pages.
            return task in tasks or task in access.task_slugs(part, simulation=True)
        return task in tasks if "task_slug" in match.kwargs or task.startswith("tache-") else bool(tasks)
    if name in {"comprehension_notes", "comprehension_annotation_study"}:
        mode = match.kwargs.get("mode") or match.kwargs.get("comprehension")
        return mode not in ComprehensionMode.values or mode in access.modes or mode in access.simulation_modes
    if path.startswith(("/comprehension/ecrite/", "/comprehension/orale/")):
        mode = path.split("/")[2]
        # The start action or the owned attempt determines the grant in these views.
        if name in {
            "comprehension_start", "comprehension_oral_start",
            "comprehension_question", "comprehension_oral_question",
            "comprehension_results", "comprehension_oral_results",
            "reading_session_delete", "listening_session_delete",
        }:
            return mode in access.modes or mode in access.simulation_modes
        return mode in access.modes
    return True


def accessible_tasks(access):
    if not access.restricted_practice:
        return Task.objects.all()
    return Task.objects.filter(
        Q(part__slug="ee", slug__in=access.task_slugs("ee"))
        | Q(part__slug="eo", slug__in=access.task_slugs("eo"))
    )


def accessible_phrases(access):
    tasks = accessible_tasks(access).filter(is_active=True, part__is_active=True)
    sources = tasks.exclude(retired_task_filter(""))
    theme_sources = tasks.exclude(retired_task_filter("", theme_only=True))
    return Phrase.objects.filter(
        Q(source_questions__test__mode__in=access.modes, source_questions__test__is_active=True,
          source_questions__test__is_published=True, source_questions__is_active=True)
        | (Q(source_prompts__is_active=True, source_prompts__theme__is_active=True) & (
            Q(source_prompts__theme__task__in=theme_sources)
            | (~Q(tier=PhraseTier.THEME) & Q(source_prompts__theme__task__in=sources))
        ))
        | Q(vocabulary_theme__task__in=theme_sources, vocabulary_theme__is_active=True)
    )


def accessible_cards(cards, user):
    access = access_for(user)
    if not access.restricted_practice:
        return cards
    return cards.filter(
        Q(response__theme__task__in=accessible_tasks(access))
        | Q(phrase__in=accessible_phrases(access))
    )


def accessible_annotations(user):
    access = access_for(user)
    annotations = Annotation.objects.filter(user=user)
    if not access.learn:
        annotations = annotations.exclude(source_path__startswith=reverse("study:learn"))
    if access.restricted_practice:
        annotations = annotations.filter(
            Q(task=None) | Q(task__in=accessible_tasks(access))
            | Q(source_path__startswith="/simulation/")
            | Q(source_path__startswith=reverse("study:eo_tache_two_live"))
            | Q(source_path__startswith=reverse("study:eo_tache_three_live"))
        )
        for part, numbers in access.TASKS.items():
            enabled = access.task_slugs(part)
            for number in numbers:
                task = f"tache-{number}"
                if task in enabled:
                    continue
                practice_path = Q(source_path__startswith=reverse("study:task_detail", args=[part, task]))
                if part == "eo" and number in (2, 3):
                    live = "study:eo_tache_two_live" if number == 2 else "study:eo_tache_three_live"
                    practice_path &= ~Q(source_path__startswith=reverse(live))
                annotations = annotations.exclude(practice_path)
    for part, numbers in access.SIMULATION_TASKS.items():
        for number in numbers:
            if f"tache-{number}" not in access.task_slugs(part, simulation=True):
                prefix = reverse("study:simulation_track", args=[part]) + f"tache-{number}/"
                annotations = annotations.exclude(source_path__startswith=prefix)
                if part == "eo":
                    live = "study:eo_tache_two_live" if number == 2 else "study:eo_tache_three_live"
                    annotations = annotations.exclude(source_path__startswith=reverse(live))
    for mode in ComprehensionMode.values:
        practice, exam = mode in access.modes, mode in access.simulation_modes
        if practice and exam:
            continue
        base = f"/comprehension/{mode}/"
        area = Q(source_path__startswith=base)
        if not practice and not exam:
            annotations = annotations.exclude(area)
            continue
        # Both kinds of saved session use the same URL family. Match the owned
        # attempt in SQL so paginated note counts and individual actions agree.
        prefix = Concat(
            Value(base + "tests/"), "test__slug", Value("/tentatives/"),
            Cast("pk", CharField()), Value("/"), output_field=CharField(),
        )
        attempts = ComprehensionAttempt.objects.filter(
            StartsWith(OuterRef("source_path"), prefix), user=user, test__mode=mode, is_simulation=exam,
        )
        if practice:
            area &= Q(source_path__contains="/tentatives/")
        annotations = annotations.filter(~area | Exists(attempts))
    return annotations
