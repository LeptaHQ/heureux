from threading import Event, Thread
from unittest.mock import patch

from django.db import connection, connections, transaction
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature, tag
from django.urls import reverse
from django.utils import timezone

from study.models import (
    Annotation, AnnotationKind, PersonalWritingResponse,
    WritingSujetCompletion,
)
from study.notes.anchors import AnnotationRootText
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

    def test_editor_updates_one_private_answer_without_changing_the_model(self):
        page = self.client.get(self.detail)
        self.assertContains(page, f'href="{self.editor}"')
        for body in (EDITED, EDITED + "\n\nÀ bientôt."):
            saved = self.client.post(self.editor, {"body": body})
            self.assertEqual(saved.status_code, 302)
            page = self.client.get(self.detail)
            self.assertEqual(page.context["response_copy_texts"], {"model-1": ORIGINAL, "personal": body})
            self.assertContains(page, f'data-annotation-source-key="{self.key}"', count=1)
            self.assertNotContains(page, "Voir la réponse modèle")
            self.assertEqual(PersonalWritingResponse.objects.get(user=self.user).body, body)
        self.sujet.refresh_from_db()
        self.assertEqual(self.sujet.model_versions[0]["body"], ORIGINAL)
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.get(self.detail).context["response_copy_texts"], {"model-1": ORIGINAL},
        )

    def test_editing_only_opening_paragraphs_keeps_all_other_highlight_ids_and_notes(self):
        PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=ORIGINAL + "\n\nÀ bientôt.")
        key = f"writing-sujet:{self.sujet.pk}:personal"
        annotations = [self.annotation(quote, key=key) for quote in QUOTES]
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
            self.assertEqual(saved["source_key"], key)
            self.assertEqual(saved["quote"], item.quote)
            self.assertEqual(
                rendered.slice(saved["start_offset"], saved["end_offset"]), item.quote,
            )
        after_note = Annotation.objects.values().get(pk=note.pk)
        for name in ("id", "body", "quote", "created_at", "completed_at", "study_later", "source_path"):
            self.assertEqual(after_note[name], original_note[name])
        self.assertTrue(WritingSujetCompletion.objects.filter(pk=completion.pk).exists())
        self.assertEqual(Annotation.objects.count(), len(annotations) + 1)

    def test_model_and_personal_highlights_stay_on_separate_visible_answers(self):
        annotations = [self.annotation(quote) for quote in QUOTES]
        personal = PersonalWritingResponse.objects.create(
            user=self.user, sujet=self.sujet, body=EDITED,
        )
        personal_key = f"writing-sujet:{self.sujet.pk}:personal"
        own_highlight = self.annotation("Bonjour Cédric,", body=EDITED, key=personal_key)
        page = self.client.get(self.detail)
        self.assertEqual(page.context["response_copy_texts"], {"personal": EDITED, "model-1": ORIGINAL})
        self.assertNotContains(page, "Voir la réponse modèle")
        self.assertContains(page, "data-annotation-root", count=2)
        highlights = self.highlights()
        self.assertEqual(set(highlights), {item.pk for item in annotations} | {own_highlight.pk})
        for item in annotations:
            self.assertEqual(highlights[item.pk]["source_key"], self.key)
        self.assertEqual(highlights[own_highlight.pk]["source_key"], personal_key)
        personal.refresh_from_db()
        self.assertEqual(personal.body, EDITED)
        directory = self.client.get(reverse("study:task_browse", args=["ee", "tache-1"]))
        self.assertEqual(directory.context["categories"][0]["sujets"][0]["version_count"], 2)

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
        self.assertContains(self.client.get(self.detail), "data-annotation-root", count=2)

    def test_existing_ee2_copy_can_be_edited_and_reset_without_losing_its_highlight(self):
        self._use_subject("tache-2")
        personal = PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=EDITED)
        key = f"writing-sujet:{self.sujet.pk}:personal"
        mark = self.annotation(QUOTES[1], body=EDITED, key=key)
        self.assertEqual(self.highlights()[mark.pk]["source_key"], key)

        updated = EDITED + "\n\nÀ très vite."
        saved = self.client.post(self.editor, {"body": updated}, follow=True)
        self.assertRedirects(saved, self.detail + "?saved=1")
        self.assertNotContains(saved, "Votre version personnelle a été enregistrée.")
        personal.refresh_from_db()
        self.assertEqual(personal.body, updated)
        self.assertEqual(saved.context["response_copy_texts"], {"personal": updated, "model-1": ORIGINAL})
        self.assertEqual(self.highlights()[mark.pk]["source_key"], key)

        self.assertRedirects(self.client.post(self.editor, {"action": "reset"}), self.detail + "?reset=1")
        self.assertEqual(self.client.get(self.detail).context["response_copy_texts"], {"model-1": ORIGINAL})
        highlight = self.highlights()[mark.pk]
        self.assertEqual(highlight["source_key"], self.key)
        self.assertEqual(rendered_body(ORIGINAL).slice(highlight["start_offset"], highlight["end_offset"]), mark.quote)

    def test_unchanged_short_quotes_and_utf16_offsets_survive_a_known_edit(self):
        before = "Bonjour 👋,\n\nTexte initial.\n\nOK.\n\nUn dernier paragraphe."
        after = before.replace("Texte initial.", "Une introduction beaucoup plus détaillée.")
        PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=before)
        mark = self.annotation("OK.", body=before, key=f"writing-sujet:{self.sujet.pk}:personal")
        self.assertEqual(self.client.post(self.editor, {"body": after}).status_code, 302)
        saved = self.highlights()[mark.pk]
        self.assertEqual(
            rendered_body(after).slice(saved["start_offset"], saved["end_offset"]), "OK.",
        )
        self.assertNotEqual(saved["start_offset"], mark.start_offset)

    def test_removed_and_ambiguous_quotes_remain_in_notes_not_on_unrelated_text(self):
        before = "Merci.\n\nMerci."
        PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=before)
        mark = self.annotation("Merci.", body=before, key=f"writing-sujet:{self.sujet.pk}:personal")
        self.assertEqual(self.client.post(self.editor, {"body": "Merci."}).status_code, 302)
        self.assertNotIn(mark.pk, self.highlights())
        mark.refresh_from_db()
        self.assertEqual(mark.quote, "Merci.")
        self.assertTrue(Annotation.objects.filter(pk=mark.pk).exists())

    def test_changed_opening_selection_is_retained_without_a_false_inline_highlight(self):
        quote = "J'espère que tu vas bien ! Le château se trouve à Kumasi."
        PersonalWritingResponse.objects.create(user=self.user, sujet=self.sujet, body=ORIGINAL)
        mark = self.annotation(quote, body=ORIGINAL, key=f"writing-sujet:{self.sujet.pk}:personal")
        self.assertEqual(self.client.post(self.editor, {"body": EDITED}).status_code, 302)
        self.assertNotIn(mark.pk, self.highlights())
        mark.refresh_from_db()
        self.assertEqual(mark.quote, quote)

    def test_subject_without_models_still_saves_one_private_answer(self):
        self.sujet.versions = []
        self.sujet.save(update_fields=["versions"])
        for body in ("Première réponse.", "Même réponse corrigée."):
            self.assertEqual(self.client.post(self.editor, {"body": body}).status_code, 302)
        self.assertEqual(PersonalWritingResponse.objects.get(user=self.user).body, body)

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

    def test_other_learners_annotations_are_not_changed(self):
        own = self.annotation(QUOTES[0])
        other = self.annotation(QUOTES[1])
        other.user = self.other
        other.save(update_fields=["user"])
        before = Annotation.objects.values().get(pk=other.pk)
        self.client.post(self.editor, {"body": EDITED})
        self.assertEqual(set(self.highlights()), {own.pk})
        self.assertEqual(Annotation.objects.values().get(pk=other.pk), before)


@skipUnlessDBFeature("has_select_for_no_key_update")
@tag("database-locking")
class Ee2ResetLockTests(TransactionTestCase):
    def test_in_flight_annotation_requests_see_the_reset_source(self):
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
        self.client.force_login(user)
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
                result = self.client.post(
                    reverse("study:writing_sujet_edit", args=["ee", task.slug, sujet.pk]), {"action": "reset"},
                )
                self.assertEqual(result.status_code, 302)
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
