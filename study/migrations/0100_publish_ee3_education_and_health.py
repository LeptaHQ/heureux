"""Publish the selected answers, then reset the development EE3 catalogue once."""

import hashlib
from dataclasses import replace
from datetime import datetime, timezone

from django.db import migrations


REQUESTED_AT = datetime(2026, 12, 22, 21, 55, 22, 870000, tzinfo=timezone.utc)
THEMES = ("ee-tache-3-education", "ee-tache-3-sante-alimentation")


def publish_answers(apps, schema_editor):
    from study.catalogue import loader
    from study.expression.eo.history import variant_annotation_key
    from study.expression.personalization import effective_response
    from study.notes.anchors import _move_anchor

    def rows(name):
        return apps.get_model("study", name).objects.using(schema_editor.connection.alias)

    ee3 = rows("Response").filter(theme__task__part__slug="ee", theme__task__slug="tache-3")
    existing = rows("PersonalResponse").filter(response__in=ee3, updated_at__lte=REQUESTED_AT)
    copies = existing.select_for_update(of=("self",)).filter(
        user__username="corn", user__is_active=True, user__is_staff=True, user__is_superuser=True,
        is_active=True, response__is_active=True, response__theme__slug__in=THEMES,
    ).select_related("response")
    if copies:
        months = loader.load_ee_tache_three_months()
        sources = {item.content_key: item for month in months for item in month.combinaisons}
        bundled = {item.content_key: item for item in loader.parse_ee_tache_three_responses(months)}
    for copy in copies:
        response = copy.response
        key = response.content_key
        if key not in bundled or not copy.position.strip() or not copy.position_claire.strip():
            continue
        before = effective_response(response, None, personal=copy)
        public = replace(before, is_personal=False)

        body = loader._ee_tache_three_body(replace(
            sources[key], heading=public.reformulation, synthese=public.position,
            point_de_vue=public.position_claire,
        ))
        rows("Response").filter(pk=response.pk).update(
            reformulation=public.reformulation, position=public.position,
            position_claire=public.position_claire, body=body,
            body_hash=hashlib.sha256(body.encode()).hexdigest(),
        )
        # All publications already showed this one answer. Use the shared
        # response directly, leaving each question and its two documents alone.
        prompts = rows("Prompt").filter(response_id=response.pk, is_active=True)
        prompts.update(model_content={})
        for prompt in prompts.select_related("response"):
            for mark in rows("Annotation").filter(
                user_id=copy.user_id, source_key=variant_annotation_key(prompt, before),
            ):
                _move_anchor(mark, {"source_key": variant_annotation_key(prompt, public)})
        rows("ContentImportState").update_or_create(
            pk=f"ee3:{response.pk}", defaults={"fingerprint": bundled[key].body_hash},
        )

    rows("OralStateSnapshot").filter(
        response__in=ee3, kind="personal", created_at__lte=REQUESTED_AT,
    ).delete()
    existing.delete()


class Migration(migrations.Migration):
    dependencies = [("study", "0099_renumber_listening_tests")]
    operations = [migrations.RunPython(publish_answers, migrations.RunPython.noop)]
