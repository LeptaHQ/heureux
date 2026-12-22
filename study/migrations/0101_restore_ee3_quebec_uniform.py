"""Keep Corn's Québec uniform answer when reverting the bundled rewrite."""

import hashlib
from dataclasses import replace
from datetime import datetime, timezone

from django.db import migrations


SUBJECT = "ee-tache3:decembre:combinaison-10"
REWRITE = "824ffea2257918d32a717f277be386ae24e17edbbc6d71ff181557139916f3b2"
RESTORED = "f15324634387b6c288311ca07e69a85218565999194c7759f97411dcd460da79"
REQUESTED_AT = datetime(2026, 12, 22, 22, 14, 3, 100000, tzinfo=timezone.utc)


def restore_uniform(apps, schema_editor):
    def rows(name):
        return apps.get_model("study", name).objects.using(schema_editor.connection.alias)

    response = rows("Response").filter(content_key=SUBJECT, is_active=True).first()
    if response is None:
        return

    marker = f"ee3:{response.pk}"
    # 0100 may already have published the answer and removed its private copy.
    rows("ContentImportState").filter(pk=marker, fingerprint=REWRITE).update(fingerprint=RESTORED)
    saved = rows("PersonalResponse").select_for_update(of=("self",)).filter(
        response=response, user__username="corn", user__is_active=True,
        user__is_staff=True, user__is_superuser=True, is_active=True, updated_at__lte=REQUESTED_AT,
    ).first()
    if not saved or not saved.position.strip() or not saved.position_claire.strip():
        return

    from study.catalogue import loader
    from study.expression.eo.history import variant_annotation_key
    from study.expression.personalization import effective_response
    from study.notes.anchors import _move_anchor

    source = next(
        item for month in loader.load_ee_tache_three_months()
        for item in month.combinaisons if item.content_key == SUBJECT
    )
    body = loader._ee_tache_three_body(replace(
        source, heading=saved.reformulation, synthese=saved.position, point_de_vue=saved.position_claire,
    ))
    rows("Response").filter(pk=response.pk).update(
        reformulation=saved.reformulation, position=saved.position, position_claire=saved.position_claire,
        body=body, body_hash=hashlib.sha256(body.encode()).hexdigest(),
    )
    prompt = rows("Prompt").get(content_key=SUBJECT, response=response)
    before = effective_response(response, None, personal=saved)
    public_key = variant_annotation_key(prompt, replace(before, is_personal=False))
    for mark in rows("Annotation").filter(user_id=saved.user_id, source_key=variant_annotation_key(prompt, before)):
        _move_anchor(mark, {"source_key": public_key})
    rows("ContentImportState").update_or_create(pk=marker, defaults={"fingerprint": RESTORED})
    rows("OralStateSnapshot").filter(
        response=response, user_id=saved.user_id, kind="personal", created_at__lte=REQUESTED_AT,
    ).delete()
    saved.delete()


class Migration(migrations.Migration):
    dependencies = [("study", "0100_publish_ee3_education_and_health")]
    operations = [migrations.RunPython(restore_uniform, migrations.RunPython.noop)]
