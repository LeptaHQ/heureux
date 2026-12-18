"""One-time, owner-approved correction of the 16 reviewed EE3 personal opinions."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, F, Max, Min

from study.accounts.services import acquire_study_data_lock
from study.catalogue.loader import EE_TACHE_THREE_CONTENT_PREFIX
from study.expression.ee.adoption import _fingerprint
from study.expression.eo.history import save_personal
from study.models import Annotation, AnnotationKind, PersonalResponse
from study.notes.anchors import preserve_ee_tache_three_highlights


# Compare the reviewed export without shipping any names, personal writing or notes.
# The activity window only narrows the lookup; it never authorizes a write.
ACTIVITY_WINDOW = "311c110ff976ed853322bf3ff7869d382f0a67e1778e192acb98453fc7b4178b"
APPROVED_BEFORE = "acbebf9b3a90cec013532e3a04c2e8219a4921718d81eaba9b82aac39eba2107"
EXPECTED_AFTER = "6ffa029118ba5a94e6bdcb0ba19d07380df59bcdc03f1496a0bb0ed3994a1fb5"


def _receipt(user, copies, *, after=False):
    answers = list(copies.order_by("response__content_key").values(
        "source_prompt_id", "is_active", "reformulation", "position", "position_claire",
        "arguments", "nuance", "conclusion", "created_at", "updated_at",
        response_key=F("response__content_key"), published=F("response__position_claire"),
    ))
    if after:
        for answer in answers:
            del answer["updated_at"]
    highlights = list(Annotation.objects.select_for_update().filter(
        user=user, kind=AnnotationKind.HIGHLIGHT,
        source_key__startswith=f"response:{EE_TACHE_THREE_CONTENT_PREFIX}",
    ).order_by("pk").values(
        "id", "kind", "source_key", "source_path", "start_offset", "end_offset",
        "quote", "prefix", "suffix", "hidden_on_source",
    ))
    return _fingerprint([user.get_username().casefold(), answers, highlights])


class Command(BaseCommand):
    help = "Apply the reviewed EE3 opinion corrections only to the exact approved account snapshot."

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.ON_RENDER:
            return
        acquire_study_data_lock()
        active = PersonalResponse.objects.filter(
            is_active=True, response__content_key__startswith=EE_TACHE_THREE_CONTENT_PREFIX,
            response__theme__task__part__slug="ee", response__theme__task__slug="tache-3",
        )
        windows = active.order_by().values("user_id").annotate(
            first=Min("created_at"), last=Max("updated_at"), size=Count("pk"),
        ).filter(size=16)
        matches = [
            row["user_id"] for row in windows
            if _fingerprint([row["first"], row["last"]]) == ACTIVITY_WINDOW
        ]
        if len(matches) != 1:
            return
        user = get_user_model().objects.select_for_update(no_key=True).only(
            "pk", "username",
        ).filter(pk=matches[0], is_active=True).first()
        if user is None:
            return
        copies = active.filter(user=user)
        rows = list(copies.select_related("response", "source_prompt").select_for_update(
            of=("self", "response", "source_prompt"),
        ).filter(
            response__is_active=True, source_prompt__is_active=True,
            source_prompt__is_canonical=True, source_prompt__response_id=F("response_id"),
        ).order_by("pk"))
        if len(rows) != 16 or _receipt(user, copies) != APPROVED_BEFORE:
            return
        for row in rows:
            with preserve_ee_tache_three_highlights(row.response, user, selected_prompt=row.source_prompt):
                save_personal(
                    row.response, user, {"position_claire": row.response.position_claire},
                    source_prompt=row.source_prompt,
                )
        if _receipt(user, copies, after=True) != EXPECTED_AFTER:
            raise CommandError("Unexpected EE3 response or highlight changes; all edits rolled back.")
        self.stdout.write("Applied the approved EE3 opinions and retained the previous answers.")
