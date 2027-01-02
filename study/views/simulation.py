"""Entry points and subject selection for the simulation studios."""

import unicodedata
from dataclasses import dataclass
from operator import attrgetter, itemgetter

from django.core.paginator import Paginator
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_safe

from study.catalogue.loader import EE_WRITING_PRACTICE_WORD_LIMITS
from study.models import Task
from study.navigation.routing import subject_representatives, subject_selection_url, theme_boundary_navigation
from study.review.progress import progress_summary


TRACKS = {
    "ee": {
        "title": "Expression écrite", "icon": "pen-line", "code": "EE",
        "description": "Message, récit et comparaison de points de vue.",
    },
    "eo": {
        "title": "Expression orale", "icon": "microphone", "code": "EO",
        "description": "Interaction et expression d’un point de vue.",
    },
}
TASK_FORMATS = {
    "eo": (
        (2, "Interaction", "2 min + 3 min 30"),
        (3, "Expression d’un point de vue", "4 min 30 · sans préparation"),
    ),
    "ee": tuple(
        (number, title, "{}–{} mots".format(*EE_WRITING_PRACTICE_WORD_LIMITS[number]))
        for number, title in (
            (1, "Écrire un message"),
            (2, "Raconter une expérience"),
            (3, "Comparer deux points de vue"),
        )
    ),
}
PICKER_STATUSES = {"new": "Sans séance", "done": "Déjà pratiqués"}
MARKER_STATUSES = {"new": "Sans séance", "done": "Terminés", "not-done": "Non terminés", "retry": "À refaire"}
COMPREHENSION_STATUSES = {"new": "À commencer", "active": "En cours", "done": "Terminés", "retry": "À refaire"}
PICKER_ORDERS = {"recent": "Dernière séance", "least": "Moins pratiqués d’abord"}


@dataclass(frozen=True)
class PickerSubject:
    key: str | int
    title: str
    theme: str
    theme_label: str
    caption: str
    group: str | int
    family: str = ""
    family_label: str = ""
    theme_icon: str = ""


def _fold(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(c))


def _picker_selection(request, statuses, *, theme="", default_status=""):
    query = request.GET.get("q", "").strip()[:120]
    status = request.GET.get("etat", default_status)
    if status not in statuses:
        status = ""
    order = request.GET.get("tri", "")
    if order not in {"az", "za", *PICKER_ORDERS}:
        order = ""
    return {
        "query": query, "status": status, "order": order, "theme": theme,
        "active": bool(theme or query or status or order),
        "status_choices": statuses.items(), "extra_orders": PICKER_ORDERS.items(),
    }


def _picker_page(request, rows, order, *, title, latest, count, group, full_catalogue=False):
    if full_catalogue:
        positions = {group(row): index for index, row in enumerate(rows)}
    if order in {"az", "za"}:
        rows.sort(key=title, reverse=order == "za")
    elif order == "recent":
        def recency(row):
            date = latest(row)
            return date is not None, date
        rows.sort(key=recency, reverse=True)
    elif order == "least":
        rows.sort(key=count)
    if full_catalogue:
        # Practice keeps its theme and subtheme order, sorting only the subjects inside.
        rows.sort(key=lambda row: positions[group(row)])
        return Paginator(rows, len(rows) or 1).get_page(1)
    # Group before paginating, ranking each theme or batch by its first matching row.
    groups = {}
    for row in rows:
        theme, family = group(row)
        groups.setdefault(theme, {}).setdefault(family, []).append(row)
    rows = [row for families in groups.values() for members in families.values() for row in members]
    return Paginator(rows, 15).get_page(request.GET.get("page"))


def subject_picker_context(request, subjects, attempts, *, done_groups=None, retry_groups=None, full_catalogue=False):
    statuses = MARKER_STATUSES if done_groups is not None else PICKER_STATUSES
    if retry_groups is not None:
        statuses = {**statuses, "retry": MARKER_STATUSES["retry"]}
    selection = _picker_selection(
        request, statuses, theme=request.GET.get("theme", ""),
        default_status=request.GET.get("status", "") if done_groups is not None else "",
    )
    theme, status, order = selection["theme"], selection["status"], selection["order"]
    needle = _fold(selection["query"])
    deduplicate = request.GET.get("deduplicate", "1") == "1"
    themes, filtered = {}, []
    total, practiced_total, done_total, retry_total = set(), set(), set(), set()
    for subject in subjects:
        key = subject.group if deduplicate else subject.key
        themes[subject.theme] = subject.theme_label
        total.add(key)
        practiced = subject.key in attempts
        done = done_groups is not None and subject.group in done_groups
        retry = retry_groups is not None and subject.group in retry_groups
        if practiced:
            practiced_total.add(key)
        if done:
            done_total.add(key)
        if retry:
            retry_total.add(key)
        complete = done if done_groups is not None else practiced
        if ((theme and subject.theme != theme)
                or (status == "new" and practiced)
                or (status == "done" and not complete)
                or (status == "not-done" and done)
                or (status == "retry" and not retry)
                or (needle and needle not in _fold(
                    f"{subject.title} {subject.theme_label} {subject.family_label} {subject.caption}"
                ))):
            continue
        filtered.append(subject)
    if deduplicate:
        filtered = list(subject_representatives(filtered, key=attrgetter("group")).values())
    return {
        "page": _picker_page(
            request, filtered, order, title=lambda subject: _fold(subject.title),
            latest=lambda subject: attempts.get(subject.key, {}).get("latest"),
            count=lambda subject: attempts.get(subject.key, {}).get("count", 0),
            group=attrgetter("theme", "family"), full_catalogue=full_catalogue,
        ),
        "full_catalogue": full_catalogue,
        "total": len(total),
        "practiced_total": len(practiced_total), "done_total": len(done_total), "retry_total": len(retry_total),
        "directory_selection": {
            **selection,
            "themes": list(themes.items()) if full_catalogue else sorted(themes.items(), key=lambda item: _fold(item[1])),
            "unavailable_theme": theme and theme not in themes,
        },
    }


def comprehension_picker_context(request, tests, *, practice_allowed):
    statuses = COMPREHENSION_STATUSES
    if not practice_allowed:
        statuses = {key: label for key, label in statuses.items() if key != "retry"}
    selection = _picker_selection(request, statuses)
    status, order = selection["status"], selection["order"]
    needle = _fold(selection["query"])
    filtered = []
    for test in tests:
        active = test.active_simulation
        if active:
            test.latest_simulation_at = active.started_at
        test.simulation_progress = progress_summary(
            total=1, started=bool(active), completed=active is None and bool(test.simulation_count),
        )
        if status == "retry" and not test.marked_for_retry:
            continue
        if status and status != "retry" and status != test.simulation_progress.status:
            continue
        if needle and needle not in _fold(test.title) and needle != str(test.number):
            continue
        filtered.append(test)
    return {
        "page": _picker_page(
            request, filtered, order, title=attrgetter("number"),
            latest=attrgetter("latest_simulation_at"), count=attrgetter("simulation_count"),
            group=lambda test: (test.batch_number, ""),
        ),
        "total": len(tests), "retry_total": sum(test.marked_for_retry for test in tests) if practice_allowed else None,
        "directory_selection": selection, "test_picker": True,
    }


def picker_rows(context, attempts, row_for):
    page = context["page"]
    page.object_list = [
        {
            "title": subject.title, "caption": subject.caption,
            "theme": subject.theme, "theme_label": subject.theme_label, "theme_icon": subject.theme_icon,
            "family": subject.family, "family_label": subject.family_label,
            "count": attempts.get(subject.key, {}).get("count", 0),
            **row_for(subject),
        }
        for subject in page.object_list
    ]


def saved_session_context(request, sessions, row_for, *, total=None):
    paginator = Paginator(sessions, 8)
    if total is not None:
        paginator.count = total
    page = paginator.get_page(request.GET.get("seances"))
    page.object_list = [row_for(session) for session in page.object_list]
    return {"saved_sessions": page.object_list, "saved_sessions_page": page}


def render_subject_picker(request, context):
    template = (
        "study/simulation/subject_picker_results.html" if request.headers.get("X-Requested-With") == "fetch"
        else "study/simulation/subject_picker.html"
    )
    return render(request, template, {
        **context,
        "subject_deduplication_available": True,
        "deduplicate_subjects": request.GET.get("deduplicate", "1") == "1",
    })


def prompt_themes(prompts):
    return prompts.order_by("theme__order", "theme__name").values_list(
        "theme__slug", "theme__display_name",
    ).distinct()


def studio_navigation(request, picker_route, *, theme="", label="", themes=(), subjects_for_theme=None, selected=None):
    task_url = subject_selection_url(reverse(picker_route), request)
    if not theme:
        return {
            "session_task_url": task_url,
            "session_back_url": task_url,
            "session_back_label": "Choisir un sujet",
        }
    context = {
        "session_task_url": task_url,
        "session_theme_label": label,
        "session_back_url": subject_selection_url(reverse(picker_route, query={"theme": theme}), request),
        "session_back_label": label,
    }
    subjects = list(subjects_for_theme(theme))
    if request.GET.get("deduplicate", "1") == "1":
        representatives = subject_representatives(subjects, key=itemgetter(1))
        current_subject = next((row for row in subjects if row[0] == selected), None)
        if current_subject is not None:
            representatives[current_subject[1]] = current_subject
        subjects = representatives.values()
    choices = [
        {"label": title, "url": subject_selection_url(url, request), "position": index, "selected": key == selected}
        for index, (key, _, title, url) in enumerate(subjects, start=1)
    ]
    current = next((choice["position"] for choice in choices if choice["selected"]), None)
    if current is not None:
        context["theme_navigation"] = theme_boundary_navigation(
            request, themes, theme, position=current, total=len(choices),
            subjects=subjects_for_theme, subject_url=itemgetter(3),
        )
        context["session_subject_nav"] = {
            "position": current, "total": len(choices), "choices": choices,
            "previous": choices[current - 2] if current > 1 else None,
            "next": choices[current] if current < len(choices) else None,
        }
    return context


@require_safe
def hub(request):
    tracks = {slug: TRACKS[slug] for slug in request.access.simulation_parts}
    return render(request, "study/simulation/hub.html", {"tracks": tracks})


@require_safe
def track(request, part_slug):
    tasks = {
        task.slug: task for task in Task.objects.select_related("part").filter(
            part__slug=part_slug, part__is_active=True, part__available=True,
            slug__in=request.access.task_slugs(part_slug, simulation=True),
            is_active=True, available=True,
        )
    }
    rows = []
    for number, title, format_label in TASK_FORMATS[part_slug]:
        task = tasks.get(f"tache-{number}")
        if task is None:
            continue
        if part_slug == "ee":
            url = reverse(f"study:ee{number}_subject_picker")
        else:
            url = reverse(f"study:eo{number}_topic_picker")
        rows.append({
            "task": task, "title": title, "format": format_label, "url": url,
        })
    return render(request, "study/simulation/track.html", {
        "track": TRACKS[part_slug], "part_slug": part_slug, "rows": rows,
    })
