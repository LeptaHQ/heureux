"""Publish only the 27 EE3 answers selected from Corn's account."""

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone

from django.db import migrations


REQUESTED_AT = datetime(2027, 1, 2, 20, 31, 47, 760000, tzinfo=timezone.utc)

# Bind each publication to the exact saved revision, not a whole theme or future drafts.
REVISIONS = {
    "ee-tache3:aout:combinaison-1": "1f3db27d496d76ae361bb5e202f5c636",
    "ee-tache3:aout:combinaison-15": "941b39d3ac88aa2ffb38bfdc8297b24a",
    "ee-tache3:aout:combinaison-18": "5a773a59aa931ccf934aa5bd7ba82715",
    "ee-tache3:aout:combinaison-19": "1e650ed4d1b540dc44606e88c9633227",
    "ee-tache3:aout:combinaison-8": "c529b405d32885062f8ebc92d00f7a31",
    "ee-tache3:avril:combinaison-10": "c83e914d98642a1e5ab3890c34349b60",
    "ee-tache3:avril:combinaison-13": "af68b08a11edd5c61076b209f1d5c577",
    "ee-tache3:avril:combinaison-15": "d91ff60cf3cf9b21bac0fe4ef41d7b03",
    "ee-tache3:avril:combinaison-16": "398e504a8c3d1b8d6c07b73d68570189",
    "ee-tache3:avril:combinaison-5": "c23d9587f71f11c3de2801635e389b80",
    "ee-tache3:avril:combinaison-6": "8db9d3a483d86fc3c38d3167a5aa0e0c",
    "ee-tache3:avril:combinaison-7": "b3c25a9b482f7327c75e50cd20688f1c",
    "ee-tache3:decembre:combinaison-16": "9633deefc791a7e31abbbaabecaf61d2",
    "ee-tache3:decembre:combinaison-3": "1462daf5c179deaf8bd77463967e5586",
    "ee-tache3:janvier:combinaison-12": "535f44a3294c0f853c58e9667075e41e",
    "ee-tache3:janvier:combinaison-18": "8f3d9243d0dd8a0d36ddc60c19d9af43",
    "ee-tache3:janvier:combinaison-2": "22197ee53de4f373e5d1b2ddc6a226ea",
    "ee-tache3:janvier:combinaison-6": "e6ae71ab96ecb1905879b4a1b5a9cd9a",
    "ee-tache3:juillet:combinaison-44": "e654304eba60b283668062989e28c439",
    "ee-tache3:juillet:combinaison-6": "a67d9c7da3912f9338de3eae80b4fa4f",
    "ee-tache3:juillet:combinaison-9": "dc29d0d48054db64355cc29f3dba7b8c",
    "ee-tache3:juin:combinaison-1": "79e999971593ddc5d15a471055c24782",
    "ee-tache3:mai:combinaison-3": "b6266e00b16d9fe68f47874e6ed4062a",
    "ee-tache3:mai:combinaison-5": "d0196f79f6ad33bf2afbfd9014c3f4cc",
    "ee-tache3:mai:combinaison-6": "0fb4c85bd9fffed55dc72a5855ecc9f2",
    "ee-tache3:novembre:combinaison-4": "89b592fd1c2265d4f8e6c408a0fde249",
    "ee-tache3:octobre:combinaison-4": "a2ca717ba9d7c58e9737c22398ca1268",
}


def revision(saved):
    fields = [
        saved.reformulation, saved.position, saved.position_claire,
        saved.arguments, saved.nuance, saved.conclusion,
    ]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]


def publish_answers(apps, schema_editor):
    from study.catalogue import loader, registry
    from study.expression.eo.history import variant_annotation_key
    from study.expression.personalization import effective_response
    from study.notes.anchors import _move_anchor

    def rows(name):
        return apps.get_model("study", name).objects.using(schema_editor.connection.alias)

    copies = rows("PersonalResponse").select_for_update(of=("self",)).filter(
        user__username="corn", user__is_active=True, user__is_staff=True, user__is_superuser=True,
        response__theme__task__part__slug="ee", response__theme__task__slug="tache-3",
        response__content_key__in=REVISIONS, response__is_active=True,
        is_active=True, updated_at__lte=REQUESTED_AT,
    ).select_related("response")
    if not copies:
        return

    sources = registry.ee_tache_three_sources_by_key()
    bundled = {row.content_key: row.body_hash for row in loader.parse_ee_tache_three_responses()}
    for saved in copies:
        key = saved.response.content_key
        if key not in bundled or revision(saved) != REVISIONS[key]:
            continue
        before = effective_response(saved.response, None, personal=saved)
        public = replace(before, is_personal=False)
        body = loader._ee_tache_three_body(replace(
            sources[key][1], heading=saved.reformulation, synthese=saved.position,
            point_de_vue=saved.position_claire,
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
        rows("ContentImportState").update_or_create(
            pk=f"ee3:{saved.response_id}", defaults={"fingerprint": bundled[key]},
        )
        rows("OralStateSnapshot").filter(
            user_id=saved.user_id, response_id=saved.response_id, kind="personal",
            source_id=saved.pk, created_at__lte=saved.updated_at,
        ).delete()
        saved.delete()


class Migration(migrations.Migration):
    dependencies = [("study", "0105_study_page_usage")]
    operations = [migrations.RunPython(publish_answers, migrations.RunPython.noop)]
