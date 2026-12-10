from datetime import timedelta
from threading import Event, Thread
from unittest.mock import patch

from django.db import connection, connections, transaction
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature, tag
from django.urls import reverse
from django.utils import timezone

from study.expression.ee.adoption import adopt_ee2_defaults, preview_ee2_adoption
from study.expression.ee.responses import model_version_keys
from study.expression.overview import writing_occurrence_progress
from study.models import (
    Annotation, AnnotationKind, PersonalWritingResponse, WritingResponseOverride,
    WritingSujetCompletion, WrittenSubjectReset,
)
from study.notes.anchors import AnnotationRootText
from study.review.progress import writing_sujet_progress_by_id
from study.templatetags.study_markdown import render_markdown_prose

from . import factories


ORIGINAL = (
    "Salut Cédric,\n\n"
    "J'espère que tu vas bien ! Le château se trouve à Kumasi.\n\n"
    "Il est perché au sommet de la montagne qui domine la ville et offre une vue "
    "à couper le souffle. Impossible de le manquer : c'est un grand bâtiment blanc, "
    "visible de loin.\n\n"
    "Pour y accéder, des navettes partent de l'aéroport les vendredis et samedis, "
    "entre 8 h et 12 h ; il faut juste que tu sois à l'heure.\n\n"
    "Si tu te perds en route, n'hésite pas à m'appeler.\n\n"
    "Hâte de célébrer avec toi !\n\nC"
)
EDITED = ORIGINAL.replace(
    "Salut Cédric,\n\nJ'espère que tu vas bien ! Le château se trouve à Kumasi.",
    "Bonjour Cédric,\n\nJe suis ravi que tu viennes à mon mariage ! "
    "Voici les informations pour te rendre au château, à Kumasi.",
)
QUOTES = (
    "Il est perché au sommet de la montagne qui domine la ville et offre une vue "
    "à couper le souffle.",
    "Impossible de le manquer : c'est un grand bâtiment blanc, visible de loin.",
    "Pour y accéder, des navettes partent de l'aéroport les vendredis et samedis, "
    "entre 8 h et 12 h ; il faut juste que tu sois à l'heure.",
    "Si tu te perds en route, n'hésite pas à m'appeler.",
    "Hâte de célébrer avec toi !",
)


def rendered_body(body):
    return AnnotationRootText(
        f"<div data-annotation-root>{render_markdown_prose(body)}</div>"
    )


@tag("database-locking")
class WritingModelEditTests(TestCase):
    def setUp(self):
        self.part = factories.make_part("ee")
        self._use_subject("tache-1")
        self.user = factories.make_user("ee1-model-edit")
        self.other = factories.make_user("ee1-model-other")
        self.client.force_login(self.user)

    def _use_subject(self, task_slug):
        self.task = factories.make_task(self.part, task_slug)
        self.sujet = factories.make_writing_sujet(self.task, versions=(ORIGINAL,))
        self.detail = reverse(
            "study:writing_sujet_detail", args=["ee", task_slug, self.sujet.pk],
        )
        self.editor = reverse(
            "study:writing_sujet_edit", args=["ee", task_slug, self.sujet.pk],
        )
        self.key = f"writing-sujet:{self.sujet.pk}:model-1"

    def annotation(self, quote, *, body=ORIGINAL, key=None, **kwargs):
        rendered = rendered_body(body)
        position = rendered.text.index(quote.encode("utf-16-le")) // 2
        end = position + len(quote.encode("utf-16-le")) // 2
        return Annotation.objects.create(
            user=self.user, task=self.task, kind=AnnotationKind.HIGHLIGHT,
            source_path=self.detail, source_key=key or self.key, quote=quote,
            start_offset=position, end_offset=end,
            prefix=rendered.slice(max(0, position - 160), position),
            suffix=rendered.slice(end, end + 160), **kwargs,
        )

    def highlights(self):
        response = self.client.get(
            reverse("study:annotations_for_source"), {"source_path": self.detail},
        )
        self.assertEqual(response.status_code, 200)
        return {row["id"]: row for row in response.json()["highlights"]}

    def test_primary_model_editor_updates_one_model_without_creating_a_copy(self):
        page = self.client.get(self.detail)
        card = page.context["primary_version_card"]
        self.assertContains(page, f'href="{card["edit_url"]}"')
        for editor, body in ((self.editor, EDITED), (card["edit_url"], EDITED + "\n\nÀ bientôt.")):
            saved = self.client.post(editor, {"body": body})
            self.assertEqual(saved.status_code, 302)
            page = self.client.get(self.detail)
            self.assertEqual(page.context["response_copy_texts"], {"model-1": body})
            self.assertContains(page, f'data-annotation-source-key="{self.key}"', count=1)
            self.assertNotContains(page, "Voir la réponse modèle")
            self.assertFalse(PersonalWritingResponse.objects.filter(user=self.user).exists())
            self.assertEqual(WritingResponseOverride.objects.filter(user=self.user).count(), 1)
        self.sujet.refresh_from_db()
        self.assertEqual(self.sujet.model_versions[0]["body"], ORIGINAL)
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.get(self.detail).context["response_copy_texts"], {"model-1": ORIGINAL},
        )

    def test_editing_only_opening_paragraphs_keeps_all_other_highlight_ids_and_notes(self):
        annotations = [self.annotation(quote) for quote in QUOTES]
        note = Annotation.objects.create(
            user=self.user, task=None, kind=AnnotationKind.NOTE, body="Keep my note.",
            quote=QUOTES[-1], source_path=self.editor, source_key=self.key,
            completed_at=timezone.now(), study_later=True,
        )
        original_note = Annotation.objects.values().get(pk=note.pk)
        completion = WritingSujetCompletion.objects.create(user=self.user, sujet=self.sujet)
        self.assertEqual(self.client.post(self.editor, {"body": EDITED}).status_code, 302)
        highlights = self.highlights()
        self.assertEqual(set(highlights), {item.pk for item in annotations})
        rendered = rendered_body(EDITED)
        for item in annotations:
            saved = highlights[item.pk]
            self.assertEqual(saved["source_key"], self.key)
            self.assertEqual(saved["quote"], item.quote)
            self.assertEqual(
                rendered.slice(saved["start_offset"], saved["end_offset"]), item.quote,
            )
        after_note = Annotation.objects.values().get(pk=note.pk)
        for name in ("id", "body", "quote", "created_at", "completed_at", "study_later", "source_path"):
            self.assertEqual(after_note[name], original_note[name])
        self.assertTrue(WritingSujetCompletion.objects.filter(pk=completion.pk).exists())
        self.assertEqual(Annotation.objects.count(), len(annotations) + 1)

    def test_existing_personal_copy_is_shown_once_and_inherits_unchanged_model_highlights(self):
        annotations = [self.annotation(quote) for quote in QUOTES]
        personal = PersonalWritingResponse.objects.create(
            user=self.user, sujet=self.sujet, body=EDITED,
        )
        personal_key = f"writing-sujet:{self.sujet.pk}:personal"
        own_highlight = self.annotation("Bonjour Cédric,", body=EDITED, key=personal_key)
        page = self.client.get(self.detail)
        self.assertEqual(page.context["response_copy_texts"], {"personal": EDITED})
        self.assertNotContains(page, "Voir la réponse modèle")
        self.assertContains(page, "data-annotation-root", count=1)
        highlights = self.highlights()
        self.assertEqual(set(highlights), {item.pk for item in annotations} | {own_highlight.pk})
        for item in annotations:
            self.assertEqual(highlights[item.pk]["source_key"], personal_key)
        personal.refresh_from_db()
        self.assertEqual(personal.body, EDITED)
        self.assertFalse(WritingResponseOverride.objects.exists())
        directory = self.client.get(reverse("study:task_browse", args=["ee", "tache-1"]))
        self.assertEqual(directory.context["categories"][0]["sujets"][0]["version_count"], 1)

    def test_existing_copy_can_be_edited_again_without_losing_recovered_highlights(self):
        annotations = [self.annotation(quote) for quote in QUOTES]
        personal = PersonalWritingResponse.objects.create(
            user=self.user, sujet=self.sujet, body=EDITED,
        )
        changed = EDITED.replace("Bonjour Cédric,", "Bonjour Cédric et toute la famille,")
        self.assertEqual(self.client.post(self.editor, {"body": changed}).status_code, 302)
        highlights = self.highlights()
        self.assertEqual(set(highlights), {item.pk for item in annotations})
        personal.refresh_from_db()
        self.assertEqual(personal.body, changed)
        self.assertEqual(PersonalWritingResponse.objects.count(), 1)
        self.assertFalse(WritingResponseOverride.objects.exists())
        self.assertContains(self.client.get(self.detail), "data-annotation-root", count=1)

    def test_existing_ee2_copy_can_be_edited_and_reset_without_losing_its_highlight(self):
        self._use_subject("tache-2")
        mark = self.annotation(QUOTES[1])
        personal = PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=EDITED)
        key = f"writing-sujet:{self.sujet.pk}:personal"
        self.assertEqual(self.highlights()[mark.pk]["source_key"], key)

        updated = EDITED + "\n\nÀ très vite."
        saved = self.client.post(self.editor, {"body": updated}, follow=True)
        self.assertRedirects(saved, self.detail + "?saved=1")
        self.assertNotContains(saved, "Votre version personnelle a été enregistrée.")
        personal.refresh_from_db()
        self.assertEqual(personal.body, updated)
        self.assertEqual(saved.context["response_copy_texts"], {"personal": updated})
        self.assertEqual(self.highlights()[mark.pk]["source_key"], key)

        self.assertRedirects(self.client.post(self.editor, {"action": "reset"}), self.detail + "?reset=1")
        self.assertEqual(self.client.get(self.detail).context["response_copy_texts"], {"model-1": ORIGINAL})
        highlight = self.highlights()[mark.pk]
        self.assertEqual(highlight["source_key"], self.key)
        self.assertEqual(rendered_body(ORIGINAL).slice(highlight["start_offset"], highlight["end_offset"]), mark.quote)

    def test_unchanged_short_quotes_and_utf16_offsets_survive_a_known_edit(self):
        before = "Bonjour 👋,\n\nTexte initial.\n\nOK.\n\nUn dernier paragraphe."
        after = before.replace("Texte initial.", "Une introduction beaucoup plus détaillée.")
        self.sujet.versions = [{"body": before}]
        self.sujet.save(update_fields=["versions"])
        mark = self.annotation("OK.", body=before)
        self.assertEqual(self.client.post(self.editor, {"body": after}).status_code, 302)
        saved = self.highlights()[mark.pk]
        self.assertEqual(
            rendered_body(after).slice(saved["start_offset"], saved["end_offset"]), "OK.",
        )
        self.assertNotEqual(saved["start_offset"], mark.start_offset)

    def test_removed_and_ambiguous_quotes_remain_in_notes_not_on_unrelated_text(self):
        before = "Merci.\n\nMerci."
        self.sujet.versions = [{"body": before}]
        self.sujet.save(update_fields=["versions"])
        mark = self.annotation("Merci.", body=before)
        self.assertEqual(self.client.post(self.editor, {"body": "Merci."}).status_code, 302)
        self.assertNotIn(mark.pk, self.highlights())
        mark.refresh_from_db()
        self.assertEqual(mark.quote, "Merci.")
        self.assertTrue(Annotation.objects.filter(pk=mark.pk).exists())

    def test_changed_opening_selection_is_retained_without_a_false_inline_highlight(self):
        quote = "J'espère que tu vas bien ! Le château se trouve à Kumasi."
        mark = self.annotation(quote, body=ORIGINAL)
        self.assertEqual(self.client.post(self.editor, {"body": EDITED}).status_code, 302)
        self.assertNotIn(mark.pk, self.highlights())
        mark.refresh_from_db()
        self.assertEqual(mark.quote, quote)

    def test_independently_edited_models_are_not_overwritten_by_copy_consolidation(self):
        card = self.client.get(self.detail).context["primary_version_card"]
        WritingResponseOverride.objects.create(
            user=self.user, sujet=self.sujet, version_key=card["key"],
            body="Une autre réponse déjà modifiée séparément.",
        )
        personal = PersonalWritingResponse.objects.create(
            user=self.user, sujet=self.sujet, body=EDITED,
        )
        page = self.client.get(self.detail)
        self.assertEqual(page.context["response_copy_texts"], {
            "personal": personal.body, "model-1": "Une autre réponse déjà modifiée séparément.",
        })

    def test_subject_without_models_still_saves_one_private_answer(self):
        self.sujet.versions = []
        self.sujet.save(update_fields=["versions"])
        for body in ("Première réponse.", "Même réponse corrigée."):
            self.assertEqual(self.client.post(self.editor, {"body": body}).status_code, 302)
        self.assertEqual(PersonalWritingResponse.objects.get(user=self.user).body, body)
        self.assertFalse(WritingResponseOverride.objects.exists())

    def test_annotation_failure_rolls_back_the_response_and_copy_recovery_together(self):
        mark = self.annotation(QUOTES[0])
        PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=EDITED)
        original = Annotation.objects.values().get(pk=mark.pk)
        with patch(
            "study.views.library.preserve_edited_writing_annotations",
            side_effect=RuntimeError("Regression probe"),
        ):
            with self.assertRaisesMessage(RuntimeError, "Regression probe"):
                self.client.post(self.editor, {"body": EDITED + "\n\nÀ bientôt."})
        self.assertEqual(Annotation.objects.values().get(pk=mark.pk), original)
        self.assertEqual(PersonalWritingResponse.objects.get(user=self.user).body, EDITED)
        self.assertFalse(WritingResponseOverride.objects.exists())

    def test_other_learners_annotations_are_not_changed(self):
        own = self.annotation(QUOTES[0])
        other = self.annotation(QUOTES[1])
        other.user = self.other
        other.save(update_fields=["user"])
        before = Annotation.objects.values().get(pk=other.pk)
        self.client.post(self.editor, {"body": EDITED})
        self.assertEqual(set(self.highlights()), {own.pk})
        self.assertEqual(Annotation.objects.values().get(pk=other.pk), before)

    def adoption_preview(self):
        response = self.client.get(reverse("study:settings"), {"section": "donnees", "ee2_defaults": "preview"})
        self.assertEqual(response.status_code, 200)
        return response.context["ee2_defaults_preview"]

    def adopt(self, preview, *, pin="123456"):
        return self.client.post(reverse("study:settings"), {
            "action": "adopt_ee2_defaults", "snapshot": preview["snapshot"], "current_pin": pin,
        })

    def test_adopting_identical_ee2_models_relinks_selections_and_clears_only_own_copies(self):
        ee1 = PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=EDITED)
        self._use_subject("tache-2")
        body = "Bonjour 👋,\r\n\r\n" + ORIGINAL
        self.sujet.versions = [{"body": body}, {"body": EDITED}]
        self.sujet.save(update_fields=["versions"])
        personal_key = f"writing-sujet:{self.sujet.pk}:personal"
        own = PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=body)
        other = PersonalWritingResponse.objects.create(user=self.other, sujet=self.sujet, body=body)
        primary, alternative = model_version_keys(self.sujet.model_versions)
        hidden = WritingResponseOverride.objects.create(
            user=self.user, sujet=self.sujet, version_key=primary, is_deleted=True,
        )
        retired_hide = WritingResponseOverride.objects.create(
            user=self.user, sujet=self.sujet, version_key=model_version_keys([{"body": "Retired."}])[0],
            is_deleted=True,
        )
        edit = WritingResponseOverride.objects.create(
            user=self.user, sujet=self.sujet, version_key=alternative, body=EDITED,
        )
        highlight = self.annotation(QUOTES[0], body=body, key=personal_key)
        note = Annotation.objects.create(
            user=self.user, kind=AnnotationKind.NOTE, source_key=personal_key, source_path=self.editor,
            body="Keep this note.", is_pinned=True, study_later=True,
        )
        detached = self.annotation("Bonjour 👋,", body=body, key=personal_key)
        Annotation.objects.filter(pk=detached.pk).update(quote="An excerpt from an earlier edit.")
        original_annotations = {row["id"]: row for row in Annotation.objects.values()}
        progress = WritingSujetCompletion.objects.create(user=self.user, sujet=self.sujet)

        preview = self.adoption_preview()
        self.assertEqual((preview["answers"], preview["hidden"]), (2, 2))
        self.assertEqual(self.adopt(preview).status_code, 302)

        self.assertFalse(PersonalWritingResponse.objects.filter(pk=own.pk).exists())
        self.assertEqual(set(PersonalWritingResponse.objects.values_list("pk", flat=True)), {other.pk, ee1.pk})
        self.assertFalse(WritingResponseOverride.objects.filter(pk__in=[hidden.pk, retired_hide.pk, edit.pk]).exists())
        self.assertTrue(WritingSujetCompletion.objects.filter(pk=progress.pk).exists())
        self.assertEqual(
            self.client.get(self.detail).context["response_copy_texts"],
            {"model-1": body, "model-2": EDITED},
        )
        anchor = self.highlights()[highlight.pk]
        self.assertEqual(anchor["source_key"], self.key)
        self.assertEqual(rendered_body(body).slice(anchor["start_offset"], anchor["end_offset"]), highlight.quote)
        updated_annotations = {row["id"]: row for row in Annotation.objects.values()}
        self.assertEqual(updated_annotations.keys(), original_annotations.keys())
        self.assertEqual(updated_annotations[detached.pk], original_annotations[detached.pk])
        for pk in (highlight.pk, note.pk):
            after = updated_annotations[pk]
            self.assertEqual(after["source_key"], self.key)
            for field in ("body", "quote", "is_pinned", "study_later", "created_at", "source_path"):
                self.assertEqual(after[field], original_annotations[pk][field])
        self.assertEqual(self.adopt(preview).status_code, 409)

        for kind in (AnnotationKind.HIGHLIGHT, AnnotationKind.NOTE):
            response = self.client.post(reverse("study:annotation_create"), {
                "kind": kind, "quote": highlight.quote, "body": "From an open tab.",
                "task_id": self.task.pk, "source_path": self.detail, "source_key": personal_key,
                "start_offset": highlight.start_offset, "end_offset": highlight.end_offset,
            })
            self.assertEqual(response.status_code, 409)
        self.assertEqual(set(Annotation.objects.values_list("pk", flat=True)), original_annotations.keys())
        self.assertEqual(self.client.post(self.editor, {
            "body": "An edit from an open personal editor.", "private_source": "personal",
        }).status_code, 409)
        self.assertRedirects(self.client.post(self.editor, {"body": body}), self.detail)
        self.assertFalse(WritingResponseOverride.objects.filter(user=self.user).exists())
        self.client.force_login(factories.make_user())
        fresh = self.client.get(self.detail)
        self.assertEqual(fresh.context["response_copy_texts"]["model-1"], body)
        self.assertEqual(fresh.context["writing_progress"].status, "new")
        self.assertEqual(self.highlights(), {})

    def test_adoption_rejects_another_owner_or_changed_inventory(self):
        self._use_subject("tache-2")
        personal = PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=ORIGINAL)
        PersonalWritingResponse.objects.create(user=self.other, sujet=self.sujet, body=ORIGINAL)
        preview = self.adoption_preview()
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(reverse("study:settings"), {
            "action": "adopt_ee2_defaults", "snapshot": preview["snapshot"], "current_pin": "123456",
        }).status_code, 403)
        self.assertEqual(self.adopt(preview, pin="654321").status_code, 400)
        self.client.force_login(self.other)
        self.assertEqual(self.adopt(preview).status_code, 409)
        self.client.force_login(self.user)
        PersonalWritingResponse.objects.filter(pk=personal.pk).update(body=EDITED)
        self.assertEqual(self.adopt(preview).status_code, 409)
        self.assertIsNone(self.adoption_preview())
        self.assertEqual(PersonalWritingResponse.objects.get(pk=personal.pk).body, EDITED)
        self.assertEqual(PersonalWritingResponse.objects.get(user=self.other).body, ORIGINAL)

    def test_adoption_keeps_draft_only_progress_and_applies_reset_cutoffs(self):
        self._use_subject("tache-2")
        self.sujet.versions.append({"body": EDITED})
        self.sujet.save(update_fields=["versions"])
        personal = PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=ORIGINAL)
        edit = WritingResponseOverride.objects.create(
            user=self.user, sujet=self.sujet, version_key=model_version_keys(self.sujet.model_versions)[1],
            body=EDITED,
        )
        hidden = factories.make_writing_sujet(self.task)
        WritingResponseOverride.objects.create(
            user=self.user, sujet=hidden, version_key=model_version_keys(hidden.model_versions)[0], is_deleted=True,
        )
        now = timezone.now()
        created_at = now - timedelta(days=4)
        edited_at = now - timedelta(days=2)
        PersonalWritingResponse.objects.filter(pk=personal.pk).update(
            created_at=created_at, updated_at=now - timedelta(days=1),
        )
        WritingResponseOverride.objects.filter(pk=edit.pk).update(updated_at=edited_at)
        weights = {self.sujet.pk: 2, hidden.pk: 1}
        self.assertEqual(self.adopt(self.adoption_preview()).status_code, 302)

        def progress():
            return writing_sujet_progress_by_id(
                self.user, weights, task_id=self.task.pk, with_started_at=True,
            )

        first = progress()
        main = first[self.sujet.pk]
        self.assertEqual((main.status, main.started_at, main.is_personalized), ("active", created_at, False))
        self.assertEqual(first[hidden.pk].status, "new")
        self.assertEqual(writing_occurrence_progress(self.user, self.task, weights).started, 2)
        other = writing_sujet_progress_by_id(self.other, weights, task_id=self.task.pk, with_started_at=True)
        self.assertEqual((other[self.sujet.pk].status, other[self.sujet.pk].started_at), ("new", None))
        self.assertEqual(writing_occurrence_progress(self.other, self.task, weights).started, 0)

        WrittenSubjectReset.objects.create(user=self.user, sujet=self.sujet, reset_at=now - timedelta(days=3))
        self.assertEqual(progress()[self.sujet.pk].started_at, edited_at)

        reset = self.client.post(
            reverse("study:writing_sujet_completion", args=["ee", self.task.slug, self.sujet.pk]),
            {"action": "reset", "completed": "0"}, HTTP_X_REQUESTED_WITH="fetch",
        )
        self.assertEqual(reset.json()["sujet"]["status"], "new")
        self.assertIsNone(progress()[self.sujet.pk].started_at)
        self.assertEqual(writing_occurrence_progress(self.user, self.task, weights).started, 0)

    def test_adoption_refuses_unmatched_historical_overrides(self):
        self._use_subject("tache-2")
        row = WritingResponseOverride.objects.create(
            user=self.user, sujet=self.sujet, version_key=model_version_keys([{"body": EDITED}])[0],
            body=EDITED,
        )
        self.assertIsNone(self.adoption_preview())
        self.assertTrue(WritingResponseOverride.objects.filter(pk=row.pk).exists())

    def test_adoption_rolls_back_instead_of_merging_colliding_highlights(self):
        self._use_subject("tache-2")
        personal = PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=ORIGINAL)
        key = f"writing-sujet:{self.sujet.pk}:personal"
        self.annotation(QUOTES[0], key=key)
        self.annotation(QUOTES[1], key=key)
        self.annotation(QUOTES[1])
        before = list(Annotation.objects.order_by("pk").values())

        self.assertEqual(self.adopt(self.adoption_preview()).status_code, 409)

        self.assertTrue(PersonalWritingResponse.objects.filter(pk=personal.pk).exists())
        self.assertEqual(list(Annotation.objects.order_by("pk").values()), before)


@skipUnlessDBFeature("has_select_for_no_key_update")
@tag("database-locking")
class Ee2AdoptionLockTests(TransactionTestCase):
    def test_in_flight_annotation_requests_see_the_adopted_source(self):
        user = factories.make_user()
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        sujet = factories.make_writing_sujet(task, versions=(ORIGINAL,))
        path = reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
        key = f"writing-sujet:{sujet.pk}:personal"
        PersonalWritingResponse.objects.create(user=user, sujet=sujet, body=ORIGINAL)
        mark = Annotation.objects.create(
            user=user, task=task, kind=AnnotationKind.HIGHLIGHT, quote="Salut Cédric,",
            source_path=path, source_key=key, start_offset=0, end_offset=len("Salut Cédric,"),
        )
        snapshot = preview_ee2_adoption(user)["snapshot"]
        create, recover = Client(), Client()
        create.force_login(user)
        recover.force_login(user)
        requests = (
            lambda: create.post(reverse("study:annotation_create"), {
                "kind": AnnotationKind.NOTE, "quote": mark.quote, "body": "An open tab.",
                "task_id": task.pk, "source_path": path, "source_key": key,
                "start_offset": mark.start_offset, "end_offset": mark.end_offset,
            }),
            lambda: recover.get(reverse("study:annotations_for_source"), {"source_path": path}),
        )
        attempted, finished = [Event(), Event()], [Event(), Event()]
        responses, errors = {}, []

        def annotate(index):
            def observe(execute, sql, params, many, context):
                if "FOR NO KEY UPDATE" in sql and '"study_writingsujet"' in sql:
                    attempted[index].set()
                return execute(sql, params, many, context)

            try:
                with connection.execute_wrapper(observe):
                    responses[index] = requests[index]()
            except BaseException as error:
                errors.append(error)
            finally:
                connections.close_all()
                finished[index].set()

        workers = [Thread(target=annotate, args=(index,)) for index in range(len(requests))]
        try:
            with transaction.atomic():
                adopt_ee2_defaults(user, snapshot)
                for worker in workers:
                    worker.start()
                for event in attempted:
                    self.assertTrue(event.wait(10), errors)
                for event in finished:
                    self.assertFalse(event.wait(0.2), errors)
        finally:
            for worker in workers:
                if worker.ident is not None:
                    worker.join(15)

        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual([responses[index].status_code for index in range(len(requests))], [409, 200])
        self.assertEqual(Annotation.objects.count(), 1)
        anchors = responses[1].json()["highlights"]
        self.assertEqual([(a["id"], a["source_key"]) for a in anchors], [(mark.pk, f"writing-sujet:{sujet.pk}:model-1")])
