"""Home and expression navigation."""

from django.db.models import Exists, OuterRef
from django.shortcuts import render

from ..accounts.access import accessible_tasks
from ..models import ExamPart


def dashboard(request):
    return render(request, "study/dashboard/dashboard.html")


def expression_paths(parts):
    paths = [
        {
            "part": part,
            "available": bool(part.available and has_tasks),
            "title": {"ee": "Écrite", "eo": "Orale"}.get(part.slug, part.name),
            "description": {
                "ee": "Rédiger des messages, des récits et des textes argumentés.",
                "eo": "Se présenter, échanger et défendre un point de vue.",
            }.get(part.slug, part.name),
        }
        for part, has_tasks in parts
    ]
    paths.sort(key=lambda path: (
        {"ee": 0, "eo": 1}.get(path["part"].slug, 2), path["part"].order,
    ))
    return paths


def expression_hub(request):
    parts = ExamPart.objects.filter(is_active=True, slug__in=request.access.parts).annotate(
        has_tasks=Exists(accessible_tasks(request.access).filter(part_id=OuterRef("pk"), is_active=True)),
    )
    paths = expression_paths((part, part.has_tasks) for part in parts)
    return render(request, "study/expression/expression_hub.html", {"paths": paths})
