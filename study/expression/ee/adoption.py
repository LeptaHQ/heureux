"""Use already identical EE2 models without discarding learner annotations."""

import hashlib
import json
from dataclasses import dataclass

from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from study.accounts.services import acquire_study_data_lock
from study.expression.ee.annotations import _anchor_values, rendered_writing_body
from study.expression.ee.audio import model_audio_publications, publish_model_audio
from study.expression.ee.responses import model_version_keys
from study.expression.eo.annotations import current_anchor
from study.expression.eo.tache_3.audio import NarrationError
from study.learning.practice import lock_course_user
from study.models import (
    Annotation, AnnotationKind, PersonalWritingResponse, WritingResponseOverride,
    WritingSujet, WritingSujetAdoptedActivity,
)


_SIGNING_SALT = "ee2-shared-defaults"


class AdoptionUnavailable(Exception):
    pass


def _fingerprint(value):
    encoded = json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class _Plan:
    personal: list
    overrides: list
    moves: list
    recordings: list
    inventory: str
    revision: str

    def approval(self, user):
        return [user.pk, self.inventory, self.revision]


@sensitive_variables()
def _plan(user, *, lock=False):
    sujets = WritingSujet.objects.filter(task__part__slug="ee", task__slug="tache-2").only(
        "pk", "task_id", "slug", "prompt", "is_active", "versions",
    ).order_by("pk")
    if lock:
        sujets = sujets.select_for_update(of=("self",), no_key=True)
    sujets = {sujet.pk: sujet for sujet in sujets}
    personal = list(PersonalWritingResponse.objects.filter(user=user, sujet_id__in=sujets).order_by("pk"))
    overrides = list(WritingResponseOverride.objects.filter(user=user, sujet_id__in=sujets).order_by("pk"))
    if not personal and not overrides:
        return None

    models, keys = {}, {}
    for pk in {row.sujet_id for row in personal + overrides}:
        sujet = sujets[pk]
        if not sujet.is_active or not sujet.model_versions:
            raise AdoptionUnavailable
        models[pk] = sujet.model_versions
        keys[pk] = model_version_keys(models[pk])
    for row in personal:
        if row.body != models[row.sujet_id][0]["body"]:
            raise AdoptionUnavailable
    for row in overrides:
        if row.is_deleted:
            if row.body:
                raise AdoptionUnavailable
            continue
        current_keys = keys[row.sujet_id]
        if (
            row.version_key not in current_keys
            or row.body != models[row.sujet_id][current_keys.index(row.version_key)]["body"]
        ):
            raise AdoptionUnavailable

    sources = {f"writing-sujet:{row.sujet_id}:personal": row for row in personal}
    annotations = Annotation.objects.filter(
        Q(task_id__in={sujets[row.sujet_id].task_id for row in personal}) | Q(task__isnull=True),
        user=user, source_key__in=sources,
    ).order_by("pk")
    if lock:
        annotations = annotations.select_for_update(of=("self",))
    markers = list(annotations.values())
    rendered = {}
    moves = []
    for marker in markers:
        row = sources[marker["source_key"]]
        target = f"writing-sujet:{row.sujet_id}:model-1"
        annotation = Annotation(**marker)
        if not annotation.quote:
            if annotation.kind != AnnotationKind.NOTE:
                continue
            values = {"source_key": target}
        else:
            if row.pk not in rendered:
                rendered[row.pk] = rendered_writing_body(row.body)
            text = rendered[row.pk]
            offsets = current_anchor(annotation, text)
            if offsets is None:
                continue
            values = _anchor_values(target, text, offsets)
        for field, value in values.items():
            setattr(annotation, field, value)
        moves.append(annotation)

    def exported_row(row, extra):
        return {
            "part": "ee", "task": "tache-2", "sujet": sujets[row.sujet_id].slug,
            "body": row.body, "updated_at": row.updated_at, **extra,
        }

    inventory = _fingerprint({
        "personal": sorted(
            (exported_row(row, {"created_at": row.created_at}) for row in personal),
            key=lambda row: row["sujet"],
        ),
        "overrides": sorted(
            (exported_row(row, {"version_key": row.version_key, "is_deleted": row.is_deleted}) for row in overrides),
            key=lambda row: (row["sujet"], row["version_key"]),
        ),
    })
    recordings = model_audio_publications(
        user, sujets.values(), {row.sujet_id for row in personal + overrides}, lock=lock,
    )
    revision = _fingerprint([
        keys, [row.pk for row in personal], [row.pk for row in overrides], markers,
        [(fingerprint, source.group, source.text) for fingerprint, source in recordings],
    ])
    return _Plan(personal, overrides, moves, recordings, inventory, revision)


def preview_ee2_adoption(user):
    plan = _plan(user)
    if plan is None:
        return None
    hidden = sum(row.is_deleted for row in plan.overrides)
    return {
        "answers": len(plan.personal) + len(plan.overrides) - hidden,
        "hidden": hidden,
        "recordings": len(plan.recordings),
        "snapshot": signing.dumps(plan.approval(user), salt=_SIGNING_SALT),
    }


@sensitive_variables()
def adopt_ee2_defaults(user, snapshot):
    if len(snapshot) > 320:
        raise AdoptionUnavailable
    try:
        approved = signing.loads(snapshot, salt=_SIGNING_SALT, max_age=600)
        if not isinstance(approved, list) or len(approved) != 3 or approved[0] != user.pk:
            raise AdoptionUnavailable
        with transaction.atomic():
            acquire_study_data_lock()
            lock_course_user(user)
            plan = _plan(user, lock=True)
            if plan is None or approved != plan.approval(user):
                raise AdoptionUnavailable
            now = timezone.now()
            for annotation in plan.moves:
                annotation.updated_at = now
            moved = Annotation.objects.bulk_update(
                plan.moves, ["source_key", "start_offset", "end_offset", "prefix", "suffix", "updated_at"],
                batch_size=80,
            )
            if moved != len(plan.moves):
                raise AdoptionUnavailable
            publish_model_audio(user, plan.recordings)
            WritingSujetAdoptedActivity.objects.bulk_create([
                WritingSujetAdoptedActivity(
                    user=user, sujet_id=row.sujet_id,
                    started_at=row.created_at, latest_at=row.updated_at,
                )
                for row in plan.personal
            ] + [
                WritingSujetAdoptedActivity(
                    user=user, sujet_id=row.sujet_id,
                    started_at=row.updated_at, latest_at=row.updated_at,
                )
                for row in plan.overrides if row.body
            ])
            PersonalWritingResponse.objects.filter(user=user, pk__in=[row.pk for row in plan.personal]).delete()
            WritingResponseOverride.objects.filter(user=user, pk__in=[row.pk for row in plan.overrides]).delete()
    except (signing.BadSignature, IntegrityError, NarrationError) as error:
        # A conflicting highlight must never be merged or discarded.
        raise AdoptionUnavailable from error
