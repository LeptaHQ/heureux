"""Publish Corn's requested EE3 updates without resetting other drafts."""

import hashlib
from dataclasses import replace
from datetime import datetime, timezone

from django.db import migrations
from django.db.models import Q


EDUCATION_REQUESTED_AT = datetime(2026, 12, 22, 23, 41, 22, 972000, tzinfo=timezone.utc)
ENVIRONMENT_REQUESTED_AT = datetime(2026, 12, 24, 2, 49, 57, 787000, tzinfo=timezone.utc)


def publish_answers(apps, schema_editor):
    from study.catalogue import loader, registry
    from study.expression.eo.history import variant_annotation_key
    from study.expression.personalization import effective_response
    from study.notes.anchors import _move_anchor

    def rows(name):
        return apps.get_model("study", name).objects.using(schema_editor.connection.alias)

    copies = rows("PersonalResponse").select_for_update(of=("self",)).filter(
        Q(response__theme__slug="ee-tache-3-education", updated_at__lte=EDUCATION_REQUESTED_AT)
        | Q(response__theme__slug="ee-tache-3-environnement", updated_at__lte=ENVIRONMENT_REQUESTED_AT),
        user__username="corn", user__is_active=True, user__is_staff=True, user__is_superuser=True,
        response__theme__task__part__slug="ee", response__theme__task__slug="tache-3",
        response__is_active=True, is_active=True,
    ).select_related("response")
    if not copies:
        return

    sources = registry.ee_tache_three_sources_by_key()
    bundled = {
        row.content_key: row.body_hash
        for row in loader.parse_ee_tache_three_responses(registry.ee_tache_three_months())
    }
    for saved in copies:
        key = saved.response.content_key
        if key not in bundled or not saved.position.strip() or not saved.position_claire.strip():
            continue

        before = effective_response(saved.response, None, personal=saved)
        public = replace(before, is_personal=False)
        _, source = sources[key]
        body = loader._ee_tache_three_body(replace(
            source, heading=saved.reformulation, synthese=saved.position, point_de_vue=saved.position_claire,
        ))
        rows("Response").filter(pk=saved.response_id).update(
            reformulation=saved.reformulation, position=saved.position, position_claire=saved.position_claire,
            body=body, body_hash=hashlib.sha256(body.encode()).hexdigest(),
        )
        prompts = rows("Prompt").filter(response_id=saved.response_id, is_active=True)
        prompts.update(model_content={})
        for prompt in prompts.select_related("response"):
            for mark in rows("Annotation").filter(
                user_id=saved.user_id, source_key=variant_annotation_key(prompt, before),
            ):
                _move_anchor(mark, {"source_key": variant_annotation_key(prompt, public)})

        # Track the bundled revision, not the previously published answer.
        rows("ContentImportState").update_or_create(
            pk=f"ee3:{saved.response_id}", defaults={"fingerprint": bundled[key]},
        )
        rows("OralStateSnapshot").filter(
            user_id=saved.user_id, response_id=saved.response_id, kind="personal",
            source_id=saved.pk, created_at__lte=saved.updated_at,
        ).delete()
        saved.delete()


class Migration(migrations.Migration):
    dependencies = [("study", "0101_restore_ee3_quebec_uniform")]
    operations = [migrations.RunPython(publish_answers, migrations.RunPython.noop)]
