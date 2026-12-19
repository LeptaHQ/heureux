"""Publish the reviewed catalogue once, without making future edits public."""

import hashlib
import json
from copy import copy
from dataclasses import asdict

from django.conf import settings
from django.db import migrations


# Only the reviewed source → publication pairs that needed editorial changes.
# The fingerprints bind both texts to their subject without storing private text.
REVIEWED = {
    "0080600f031d24b1933fd7f46a725b49", "03d49f42c3ea94ef8dd17d2de9187d5c", "0e530e4d99e712de374f909f2920c99e",
    "0e942e71c4e488e762f55d315e915494", "0f3655b479b6095c5aedd92cf276395b", "12f9f1189ee208f81eaf7c8df350f204",
    "16b03ce8dba27fc00276e17e1e205c71", "1783258438ce2b97a343eb30f84b1bc9", "17fbda9352775bb79fc1105aff49a549",
    "1bcb0ad1e9fd1c2a4068e19c82611d74", "22585cd773cef41e9e33bb079e8b263e", "2c9cca8b6dd0dbd28a11fd97e7383cc2",
    "2e4af351617fe0e30a1f534915a81749", "312faf620ee974958db2caeaa3a58316", "32a5a6f9e258c67e134720a59021974b",
    "37b6b6ea000ace88eaa3e97cfd487743", "3b16873d1781d68cb94ed720fa895310", "3d5bbc1ca6702b3659c45ebbabf2a89c",
    "3dcc54e51e47dfd82929066ace62913b", "3f4042a7ececd9bc7063bd7ab088fdd2", "40316415790cc63d30c6da72a9263f54",
    "40a37142d22dd778ead40c104a07a248", "43a7f697b63c1d79550a9dbfe975adcf", "43bd2107a96f196beebebc6c76605ff4",
    "45ac7232c614c4b3b5befe9a3b65f403", "47596074ae356ea52f562f8b33cf66f8", "4ccb4e99b3af9319977f42de64895240",
    "514f4e8fea284ebfe9637e70c839b9b3", "57a72db4c4eacf835f767a8110578171", "5b6364fc3a1c79000a55a8b8a0b855eb",
    "651447148b70ab57e91fec7092d410af", "65676ba9a5e251f528216d9eb4b65195", "68fc29656b6208b03918020f7ab37edc",
    "6d0fdd4f748588febec3d63e2e05e019", "7253ae3644c50bc8cf14a06c0a1a6d9f", "748ece03ce033b446ee4e899df7efe8c",
    "8377487303b990731a4cb0844c104419", "84dfc40a64365c70358b72729ff94e79", "88ffcd7412a9d4d799e3ad479a554593",
    "89e1a96ace8c935830a622ff20555e92", "8a2cf516785ccdc61334c84a131da8b8", "8d6de9fe60fff7a066be5c3edcbbb458",
    "8e15ee430149e21cb0c173410601e0ca", "90e2eff12482e942202ebf129262ce16", "91beedd6b16f27ae848d0ea540c70b5c",
    "95995a67b088f595fbab1a0e6bfe955e", "965918342b0cd69777be370590d16a2d", "99cd7ce78d479fe83a46c12583aea1ff",
    "9d6eef102babb03cfb7bd2ebdb1e04a0", "a064d24cc095ee6a1c5142d3d86f8257", "a4a05b86fb472fa7f3c066b34da33e1e",
    "a892729e12930f3f9447c3e2e6e6d5e0", "a8e303d5d84c1008ef32b719e17844fb", "aaf88ccd8f6eedf4b5a7f14294a872d2",
    "abf9f101485bff1bb52df8ff30686a76", "b51396009abd485a2d0df97ac39e0a5f", "b8f52b54119698b05b3feb5f4d40e118",
    "bb01fadc9d363aec94a00eaed25b03da", "bc88e130cbdc55133f9a0600190eccdf", "bf55a79bff96328d664491240c16af1b",
    "c1ab3ba1dbc037a6986e6cce30b128dc", "c4faf2ac005819ecbd1425fc1e06fd1d", "c92fb44f5f26745a163289fa3b4b5aa3",
    "cfc24a5a3384648028eca5a62173176c", "d657644572ca9f9010c8b082a6806c19", "d7abd87ba42254aa69cbd211685b5dfd",
    "debdec9480b04798cd4d4631d8760bd3", "e062abbbc57d0a9408ca39faf8cd0ff3", "e3154ddc65c50774b9aa0922d48e75d5",
    "e5bb285ae4f258b8e9e586cee55568a8", "e8cab9745b3b417d9622135fd5d99b73", "e9720b3b771c468e835971fe02b51dcf",
    "eb30c62fd683f25b83b09f7480fd6b7e", "ec16c2c5a96bd731714bf759f16b3b1a", "ecf3c8e1ed4a94b9d53d1b04fa3f1993",
    "f01cdad3f2962aa03e47bf8de9e518cd", "f9e76ccd61cc2175b96e1cbef3886238", "fc61b33850e7d09e22a870f1590a18fb",
    "fcba1919416eabd9e5d23466bd4287af",
}


def _published(key, saved, model):
    if saved == model:
        return True
    pair = json.dumps([key, saved, model], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(pair.encode()).hexdigest()[:32] in REVIEWED


def _move_marks(marks, key, rendered, *, question_fields=None):
    from study.expression.ee.annotations import _anchor_values
    from study.expression.eo.annotations import current_anchor
    from study.notes.anchors import _project

    for mark in marks:
        values = {"source_key": key}
        if mark.quote and rendered is not None:
            if question_fields is not None:
                old, fields = question_fields
                if current_anchor(mark, old) != (mark.start_offset, mark.end_offset):
                    continue
                offsets = _project(mark, old, rendered, fields)
            else:
                if not (mark.prefix or mark.suffix) and rendered.text.count(mark.quote.encode("utf-16-le")) != 1:
                    continue
                offsets = current_anchor(mark, rendered)
            if offsets is None:
                continue
            values = _anchor_values(key, rendered, offsets)
        if mark.kind == "highlight" and not mark.hidden_on_source:
            duplicate = marks.model.objects.using(marks.db).filter(
                user_id=mark.user_id, kind="highlight", hidden_on_source=False,
                source_path=mark.source_path, source_key=key,
                start_offset=values.get("start_offset", mark.start_offset),
                end_offset=values.get("end_offset", mark.end_offset),
            ).exclude(pk=mark.pk)
            if duplicate.exists():
                continue
        if any(getattr(mark, field) != value for field, value in values.items()):
            marks.filter(pk=mark.pk).update(**values)


def _share_recordings(rows, author, sources):
    """Rekey only verified takes whose complete spoken text is now public."""
    from study.expression.eo.tache_3.audio import narration_fingerprint

    journals = rows("FrenchNarration")
    recordings = rows("EO3Narration")
    for take in journals.filter(owner_id=author, status__in=("ready", "superseded")).defer("audio"):
        group = take.target_group
        subject = group.rsplit("/", 1)[0] if group.startswith("ee/tache-2/") else group
        source = sources.get((subject, take.text))
        if source is None or take.pk != narration_fingerprint(
            group, take.text, author, take.voice_id, take.model_id,
        ):
            continue
        target = narration_fingerprint(source.group, source.text, None, take.voice_id, take.model_id)
        if recordings.filter(pk=target).exists() or journals.filter(pk=target).exists():
            continue
        recording = recordings.filter(
            pk=take.pk, group=group, voice_id=take.voice_id, model_id=take.model_id,
        ).exclude(audio=b"")
        if recording.update(fingerprint=target, group=source.group):
            journals.filter(pk=take.pk).update(
                fingerprint=target, target_group=source.group, owner_id=None,
            )


def _keep_private_edit(rows, edit):
    from study.expression.ee.annotations import rendered_writing_body

    answer, created = rows("PersonalWritingResponse").get_or_create(
        user_id=edit.user_id, sujet_id=edit.sujet_id,
        defaults={"body": edit.body, "created_at": edit.updated_at},
    )
    if created:
        rows("PersonalWritingResponse").filter(pk=answer.pk).update(updated_at=edit.updated_at)
    elif answer.body != edit.body:
        raise ValueError("Conflicting private writing answers; resolve them before removing overrides.")
    for number, version in enumerate(edit.sujet.versions, 1):
        digest = hashlib.sha256(json.dumps(version, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if edit.version_key == f"{digest}-1":
            prefix = f"writing-sujet:{edit.sujet_id}:"
            _move_marks(
                rows("Annotation").filter(user_id=edit.user_id, source_key=f"{prefix}model-{number}"),
                prefix + "personal", rendered_writing_body(edit.body),
            )
            break


def _writing(rows, author, sources):
    from study.catalogue import registry
    from study.expression.ee.annotations import rendered_writing_body
    from study.expression.ee.audio import response_sources
    from study.expression.ee.responses import writing_model_versions

    edits = rows("WritingResponseOverride").filter(is_deleted=False).exclude(body="")
    adopted = set()
    for number in (1, 2):
        subjects = rows("WritingSujet").filter(
            task__part__slug="ee", task__slug=f"tache-{number}",
        )
        by_slug = {s.slug: s for s in subjects}
        if not by_slug:
            continue
        catalogue = registry.ee_writing_sources_by_slug(number)
        activity = {}
        copies = rows("PersonalWritingResponse").filter(user_id=author, sujet__in=subjects)
        for item in [*copies.select_related("sujet"), *edits.filter(user_id=author, sujet__in=subjects).select_related("sujet")]:
            entry = catalogue.get(item.sujet.slug)
            canonical = by_slug.get(entry.canonical_slug) if entry else None
            if not canonical or not canonical.is_active:
                continue
            source = catalogue[canonical.slug]
            body = source.versions[0].body
            if not _published(source.source_key, item.body.strip().replace("\r\n", "\n"), body):
                continue
            start = getattr(item, "created_at", item.updated_at)
            first, last = activity.get(canonical.pk, (start, item.updated_at))
            activity[canonical.pk] = min(first, start), max(last, item.updated_at)
            if hasattr(item, "version_key"):
                adopted.add(item.pk)
            else:
                _move_marks(
                    rows("Annotation").filter(user_id=author, source_key=f"writing-sujet:{item.sujet_id}:personal"),
                    f"writing-sujet:{canonical.pk}:model-1", rendered_writing_body(body),
                )
                item.delete()
        for pk, (first, last) in activity.items():
            rows("WritingSujetAdoptedActivity").create(
                user_id=author, sujet_id=pk, started_at=first, latest_at=last,
            )
        for edit in edits.filter(sujet__in=subjects).exclude(pk__in=adopted).select_related("sujet"):
            _keep_private_edit(rows, edit)
        for sujet in by_slug.values():
            entry = catalogue.get(sujet.slug)
            versions = [asdict(v) for v in entry.versions] if entry else sujet.versions[:1]
            if sujet.versions != versions:
                subjects.filter(pk=sujet.pk).update(versions=versions)
            if entry is None or not sujet.is_active:
                continue
            canonical = by_slug.get(entry.canonical_slug)
            if canonical is None:
                continue
            version = asdict(catalogue[canonical.slug].versions[0])
            if canonical.pk in activity:
                _move_marks(
                    rows("Annotation").filter(user_id=author, source_key__startswith=f"writing-sujet:{sujet.pk}:model-"),
                    f"writing-sujet:{canonical.pk}:model-1", rendered_writing_body(version["body"]),
                )
            if number == 2 and canonical.pk in activity:
                canonical.model_versions = [version]
                cards = writing_model_versions(canonical)
                for source in response_sources(sujet, canonical, cards, None, None).values():
                    sources[source.group.rsplit("/", 1)[0], source.text] = source
    for edit in edits.exclude(sujet__task__part__slug="ee", sujet__task__slug__in=("tache-1", "tache-2")).select_related("sujet"):
        _keep_private_edit(rows, edit)


def _dialogue_marks(marks, response, before):
    from study.catalogue import registry
    from study.expression.eo.history import legacy_variant_annotation_key
    from study.expression.eo.tache_2.dialogues import dialogue_response
    from study.notes.anchors import _matching_fields, _render_questions, _unique_question_mapping

    prompts = list(response.prompts.filter(is_active=True).select_related("theme__task__part", "family"))
    for prompt in prompts:
        dialogue = registry.tache_two_dialogues().get(prompt.content_key)
        if not dialogue:
            continue
        # Calculate the learner's key without mistaking the newly matched questions
        # for an already-published dialogue.
        private = copy(prompt)
        private.model_content = {}
        old = legacy_variant_annotation_key(private, before)
        new = f"response:{prompt.content_key}:model"
        _move_marks(marks.filter(source_key=old + ":front"), new + ":front", None)
        history = registry.tache_two_location_history().get(dialogue.group)
        previous = history.revisions[-1] if history else dialogue
        after = dialogue_response(dialogue)
        for surface, suffix in (("detail", ""), ("back", ":back")):
            selected = marks.filter(source_key=old + suffix)
            if not selected.exists():
                continue
            original = _render_questions(prompt, before, surface, prompts, dialogue=previous)
            rendered = _render_questions(prompt, after, surface, prompts, dialogue=dialogue)
            fields = _matching_fields(before, after, original, rendered, _unique_question_mapping(before, after))
            _move_marks(selected, new + suffix, rendered, question_fields=(original, fields))


def _fields(value):
    fields = asdict(value)
    del fields["is_personal"]
    for argument in fields["arguments"]:
        argument.pop("annotation_id", None)
    return fields


def _structured_answers(rows, author, marks, sources):
    from study.catalogue import loader, registry
    from study.expression.eo.history import variant_annotation_key
    from study.expression.eo.tache_2.dialogues import dialogue_response
    from study.expression.eo.tache_3.audio import narration_source
    from study.expression.personalization import EffectiveResponse, effective_response
    from study.notes.anchors import _render_ee_tache_three_root

    answers = {
        data.content_key: EffectiveResponse(data.reformulation, data.position, data.position_claire, (), "", "", False)
        for data in loader.parse_ee_tache_three_responses()
    }
    copies = rows("PersonalResponse").filter(user_id=author, is_active=True).select_related("response")
    for item in copies:
        response = item.response
        key = response.content_key
        if key in answers:
            public = answers[key]
        elif response.semantic_group.startswith("eo/tache-3/"):
            model = registry.tache_three_public_models().get(response.semantic_group)
            if not model:
                continue
            public = model.response
        elif key.startswith("tache2:"):
            dialogue = registry.tache_two_dialogues().get(key)
            if not dialogue:
                continue
            public = dialogue_response(dialogue)
        else:
            continue
        before = effective_response(response, None, personal=item)
        if not _published(key, _fields(before), _fields(public)):
            continue
        if key in answers:
            rows("Response").filter(pk=response.pk).update(
                reformulation=public.reformulation, position=public.position, position_claire=public.position_claire,
            )
        elif key.startswith("tache2:"):
            _dialogue_marks(marks, response, before)
        else:
            # EO3 uses the same field anchors for the model and its edits.
            source = narration_source(model)
            sources[source.group, source.text] = source
        rows("OralStateSnapshot").filter(user_id=author, kind="personal", response_id=response.pk).delete()
        item.delete()

    # EE3 keys include both the exact text and whether it was personal. Resolve
    # selections against the incoming catalogue, before import replaces the DB text.
    written = marks.filter(source_key__startswith="response:ee-tache3:")
    if written.exists():
        still_private = copies.values("response_id")
        for prompt in rows("Prompt").filter(
            is_active=True, response__content_key__in=answers,
        ).exclude(response_id__in=still_private).select_related("response", "theme__task__part"):
            model = answers[prompt.response.content_key]
            key = variant_annotation_key(prompt, model)
            previous = written.filter(source_key__regex=rf"^response:{prompt.content_key}(:variant-[a-f0-9]{{16}})?$")
            if previous.exists():
                _move_marks(previous, key, _render_ee_tache_three_root(prompt, model))


def promote_models(apps, schema_editor):
    alias = schema_editor.connection.alias

    def rows(name):
        return apps.get_model("study", name).objects.using(alias)

    author = apps.get_model(settings.AUTH_USER_MODEL).objects.using(alias).filter(
        username__iexact="corn",
    ).values_list("pk", flat=True).first()
    sources = {}
    _writing(rows, author, sources)
    if author is not None:
        from study.catalogue.registry import eo_tache_one_model
        from study.expression.ee.annotations import rendered_writing_body

        marks = rows("Annotation").filter(user_id=author)
        _structured_answers(rows, author, marks, sources)
        for answer in rows("PersonalTaskResponse").filter(
            user_id=author, task__part__slug="eo", task__slug="tache-1",
        ):
            model = eo_tache_one_model()
            if _published("eo:tache-1", answer.body.strip().replace("\r\n", "\n"), model):
                _move_marks(
                    marks.filter(source_key="personal-response:eo:tache-1"),
                    "response:eo:tache-1:model", rendered_writing_body(model),
                )
                answer.delete()
        _share_recordings(rows, author, sources)


class Migration(migrations.Migration):
    dependencies = [("study", "0095_one_listening_bookmark")]
    operations = [
        migrations.RunPython(promote_models, migrations.RunPython.noop),
        migrations.DeleteModel(name="WritingResponseOverride"),
    ]
