"""Keep EE1 and EE2 selections on the same, current writing response."""

import re
from contextlib import contextmanager

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from study.models import Annotation, AnnotationKind, PersonalWritingResponse, WritingSujet
from study.notes.anchors import AnnotationRootText, _move_anchor, _project_unchanged_annotation
from study.expression.eo.annotations import current_anchor
from study.templatetags.study_markdown import render_markdown_prose


WRITING_KEY = re.compile(r"writing-sujet:(?P<sujet>\d+):(?P<version>personal|model-1)")


class WritingSourceChanged(Exception):
    pass


@contextmanager
def lock_ee2_personal_annotation_source(annotation):
    match = WRITING_KEY.fullmatch(annotation.source_key)
    if match is None or match["version"] != "personal":
        yield
        return
    with transaction.atomic():
        sujet = WritingSujet.objects.select_for_update(of=("self",), no_key=True).filter(
            pk=int(match["sujet"]), task__part__slug="ee", task__slug="tache-2",
        ).only("pk").first()
        if sujet is not None and not PersonalWritingResponse.objects.filter(
            user_id=annotation.user_id, sujet=sujet,
        ).exists():
            raise WritingSourceChanged("Cette réponse a changé. Actualisez la page avant de réessayer.")
        yield


def rendered_writing_body(body):
    return AnnotationRootText(
        f"<div data-annotation-root>{render_markdown_prose(body)}</div>"
    )


def _save_anchor(annotation, values):
    if all(getattr(annotation, name) == value for name, value in values.items()):
        return
    if annotation.kind == AnnotationKind.HIGHLIGHT:
        _move_anchor(annotation, values)
    else:
        Annotation.objects.filter(pk=annotation.pk).update(**values, updated_at=timezone.now())


def _anchor_values(key, rendered, offsets):
    start, end = offsets
    return {
        "source_key": key, "start_offset": start, "end_offset": end,
        "prefix": rendered.slice(max(0, start - 160), start),
        "suffix": rendered.slice(end, end + 160),
    }


@transaction.atomic
def preserve_edited_writing_annotations(user, sujet, key, before_body, after_body, *, target_key=None):
    """Project selections through a known edit, without storing response history."""
    target_key = target_key or key
    if before_body == after_body and key == target_key:
        return
    before, after = rendered_writing_body(before_body), rendered_writing_body(after_body)
    annotations = Annotation.objects.select_for_update(of=("self",)).filter(
        Q(task_id=sujet.task_id) | Q(task_id__isnull=True),
        user=user, source_key=key,
    ).order_by("pk")
    for annotation in annotations:
        if not annotation.quote:
            if target_key != key and annotation.kind == AnnotationKind.NOTE:
                _save_anchor(annotation, {"source_key": target_key})
            continue
        offsets = _project_unchanged_annotation(
            annotation, before, after, validate_context=True,
        )
        if (
            offsets is not None
            and before.text.count(annotation.quote.encode("utf-16-le")) > 1
            and current_anchor(annotation, after) != offsets
        ):
            continue
        if offsets is not None:
            _save_anchor(annotation, _anchor_values(target_key, after, offsets))


@transaction.atomic
def preserve_writing_response_annotations(user, source_filter, *, ee2_sujet_id=None):
    """Recover unchanged selections from a former copy; retain all other Notes."""
    if ee2_sujet_id is not None:
        # Match the order of response edits: subject, then annotations.
        WritingSujet.objects.select_for_update(no_key=True).only("pk").filter(pk=ee2_sujet_id).first()
        source_filter &= Q(source_key__startswith=f"writing-sujet:{ee2_sujet_id}:")
    annotations = list(
        Annotation.objects.select_for_update(of=("self",)).filter(
            source_filter, user=user, source_key__startswith="writing-sujet:",
        ).order_by("pk")
    )
    grouped = {}
    for annotation in annotations:
        match = WRITING_KEY.fullmatch(annotation.source_key)
        if match is not None:
            grouped.setdefault(int(match["sujet"]), []).append((annotation, match["version"]))
    if not grouped:
        return set()
    sujets = list(WritingSujet.objects.filter(
        pk__in=grouped, is_active=True, task__part__slug="ee", task__slug__in=("tache-1", "tache-2"),
    ))
    personal = {
        item.sujet_id: item
        for item in PersonalWritingResponse.objects.filter(user=user, sujet__in=sujets)
    }
    unresolved = set()
    for sujet in sujets:
        bodies = {"model-1": version["body"] for version in sujet.model_versions}
        own = personal.get(sujet.pk)
        if own is not None:
            bodies["personal"] = own.body
        rendered = {}
        for annotation, version in grouped[sujet.pk]:
            if annotation.task_id not in {None, sujet.task_id}:
                continue
            body = bodies.get(version)
            if body is None or not annotation.quote:
                continue
            if version not in rendered:
                rendered[version] = rendered_writing_body(body)
            text = rendered[version]
            offsets = current_anchor(annotation, text)
            if offsets is None:
                unresolved.add(annotation.pk)
                continue
            _save_anchor(annotation, _anchor_values(annotation.source_key, text, offsets))
    return unresolved
