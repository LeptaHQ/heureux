"""Regression coverage for legacy writing identities during isolated imports."""

from io import StringIO
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from study.catalogue import loader as content
from study.management.commands.import_content import Command
from study.models import (
    Annotation, AnnotationKind, PersonalWritingResponse,
    WritingSujet, WritingSujetCompletion,
)

from . import factories


class WritingImportIdentityTests(TestCase):
    def setUp(self):
        self.user = factories.make_user()
        self.task = factories.make_task(factories.make_part("ee"), "tache-1")
        self.canonical = factories.make_writing_sujet(
            self.task, slug="janvier-combinaison-1",
            versions=("Original main.", "Original alternative."),
        )
        self.alias = factories.make_writing_sujet(
            self.task, slug="janvier-combinaison-2", versions=("Original alternative.",),
        )
        self.categories = (content.WritingCategoryData(
            slug="invitations", label="Invitations", order=1,
            sujets=tuple(
                content.WritingSujetData(
                    category="invitations", category_label="Invitations",
                    slug=sujet.slug, order=index, prompt=sujet.prompt,
                    versions=(
                        tuple(content.WritingVersionData(version["body"]) for version in sujet.versions)
                        if sujet == self.canonical else ()
                    ),
                    source_key=f"ee-tache1:janvier:combinaison-{index}",
                    canonical_slug=self.canonical.slug,
                )
                for index, sujet in enumerate((self.canonical, self.alias), 1)
            ),
        ),)
        self.command = Command(stdout=StringIO())

    def import_sujets(self):
        self.command._import_writing_sujets(
            self.categories, {"ee/tache-1": self.task}
        )
        self.canonical.refresh_from_db()
        self.alias.refresh_from_db()

    def highlight(self, sujet, key, quote):
        return Annotation.objects.create(
            user=self.user, task=self.task, kind=AnnotationKind.HIGHLIGHT,
            quote=quote, start_offset=0, end_offset=len(quote), body=f"Note for {quote}",
            source_key=f"writing-sujet:{sujet.pk}:{key}",
            source_path=reverse(
                "study:writing_sujet_detail", args=["ee", "tache-1", sujet.pk]
            ),
        )

    def test_unmatched_alias_model_highlight_does_not_attach_to_an_unrelated_model(self):
        self.alias.versions = [{"body": "Retired alias model."}]
        self.alias.save(update_fields=["versions"])
        highlight = self.highlight(self.alias, "model-1", "Retired")
        before = Annotation.objects.values().get(pk=highlight.pk)
        for _ in range(2):
            self.import_sujets()
            self.assertEqual(Annotation.objects.values().get(pk=highlight.pk), before)

    def test_conflicting_personal_drafts_and_their_highlights_are_both_preserved(self):
        for sujet, body in (
            (self.canonical, "Existing canonical draft."),
            (self.alias, "Newer different alias draft."),
        ):
            PersonalWritingResponse.objects.create(user=self.user, sujet=sujet, body=body)
            self.highlight(sujet, "personal", body[:7])
        drafts = list(PersonalWritingResponse.objects.order_by("pk").values())
        marks = list(Annotation.objects.order_by("pk").values())
        for _ in range(2):
            self.import_sujets()
            self.assertEqual(list(PersonalWritingResponse.objects.order_by("pk").values()), drafts)
            self.assertEqual(list(Annotation.objects.order_by("pk").values()), marks)
            self.assertFalse(WritingSujetCompletion.objects.exists())

    def test_moving_one_users_draft_does_not_move_another_users_conflicting_marks(self):
        other = factories.make_user()
        for user, sujet in (
            (self.user, self.canonical), (self.user, self.alias), (other, self.alias),
        ):
            PersonalWritingResponse.objects.create(user=user, sujet=sujet, body=f"Draft {user.pk}/{sujet.pk}")
        retained = self.highlight(self.alias, "personal", "Retained")
        moved = self.highlight(self.alias, "personal:paragraph", "Moved")
        moved.user = other
        moved.save(update_fields=["user"])
        for _ in range(2):
            self.import_sujets()
            retained.refresh_from_db()
            moved.refresh_from_db()
            self.assertEqual(retained.source_key, f"writing-sujet:{self.alias.pk}:personal")
            self.assertEqual(moved.source_key, f"writing-sujet:{self.canonical.pk}:personal:paragraph")

    def test_failed_writing_reconciliation_rolls_back_the_shared_import(self):
        before = list(WritingSujet.objects.order_by("pk").values())
        with patch.object(self.command, "_reconcile_writing_sujet_state", side_effect=ValueError("invalid keys")):
            with self.assertRaisesMessage(ValueError, "invalid keys"):
                self.import_sujets()
        self.assertEqual(list(WritingSujet.objects.order_by("pk").values()), before)
