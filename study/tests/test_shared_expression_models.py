import hashlib
import json
from importlib import import_module
from unittest.mock import patch

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from study.catalogue import registry
from study.catalogue.loader import WritingSujetData, WritingVersionData
from study.expression.ee.responses import writing_model_versions
from study.models import (
    Annotation, AnnotationKind, FrenchNarration, PersonalWritingResponse, WritingSujetAdoptedActivity,
)
from study.review.progress import writing_sujet_progress_by_id

from . import factories
from .test_eo3_audio import AUDIO, ON_DEMAND_SETTINGS
from .test_saved_audio import saved_writing_take


BEFORE = [("study", "0095_one_listening_bookmark")]
AFTER = [("study", "0096_shared_expression_models")]


class SharedExpressionModelMigrationTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate(BEFORE)
        self.overrides = executor.loader.project_state(BEFORE).apps.get_model("study", "WritingResponseOverride")
        self.author = factories.make_user("Corn")
        self.catalogue = {}

    def subject(self, task, slug, body):
        sujet = factories.make_writing_sujet(task, slug=slug, versions=("Ancien modèle.", "Autre version."))
        self.catalogue[slug] = WritingSujetData(
            category=sujet.category, category_label=sujet.category_label, slug=slug, order=sujet.order,
            prompt=sujet.prompt, source_key=f"ee:{slug}", canonical_slug=slug, versions=(WritingVersionData(body),),
        )
        return sujet

    def migrate(self):
        with patch.object(registry, "ee_writing_sources_by_slug", return_value=self.catalogue):
            MigrationExecutor(connection).migrate(AFTER)
        self.assertNotIn(self.overrides._meta.db_table, connection.introspection.table_names())

    @override_settings(**ON_DEMAND_SETTINGS)
    def test_promoted_answer_keeps_private_marks_and_activity_but_shares_only_matching_audio(self):
        task = factories.make_task(factories.make_part("ee"), "tache-2")
        body = "Bonjour, voici mon récit."
        sujet = self.subject(task, "recit", body)
        path = reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk])
        answer = PersonalWritingResponse.objects.create(user=self.author, sujet=sujet, body="Mon brouillon.")
        earlier = saved_writing_take(sujet, personal=answer)
        answer.body = body
        answer.save()
        take = saved_writing_take(sujet, personal=answer)
        mark = Annotation.objects.create(
            user=self.author, task=task, kind=AnnotationKind.HIGHLIGHT, source_path=path,
            source_key=f"writing-sujet:{sujet.pk}:personal", quote="Bonjour", start_offset=0, end_offset=7,
            body="Mon commentaire.", study_later=True,
        )

        self.migrate()

        self.assertFalse(PersonalWritingResponse.objects.exists())
        activity = WritingSujetAdoptedActivity.objects.get(user=self.author, sujet=sujet)
        self.assertEqual((activity.started_at, activity.latest_at), (answer.created_at, answer.updated_at))
        mark.refresh_from_db()
        self.assertEqual(mark.source_key, f"writing-sujet:{sujet.pk}:model-1")
        self.assertEqual((mark.user, mark.body, mark.study_later), (self.author, "Mon commentaire.", True))
        self.assertEqual(FrenchNarration.objects.get(pk=earlier.fingerprint).owner, self.author)
        shared = FrenchNarration.objects.get(owner=None)
        self.assertEqual(shared.text, take.text)
        self.assertNotEqual(shared.pk, take.fingerprint)
        for user in (self.author, factories.make_user()):
            self.client.force_login(user)
            page = self.client.get(path)
            self.assertEqual(page.context["response_copy_texts"], {"model-1": body})
            player = page.context["model_audio"]
            self.assertIn(shared.pk, player["url"])
            self.assertEqual(self.client.get(player["url"]).content, AUDIO)
            progress = writing_sujet_progress_by_id(user, [sujet.pk])[sujet.pk]
            self.assertFalse(progress.is_personalized)
            self.assertEqual(progress.status, "active" if user == self.author else "new")

    def test_reviewed_edit_is_adopted_only_for_its_subject_and_other_text_stays_private(self):
        task = factories.make_task(factories.make_part("ee"), "tache-1")
        saved, public = "Texte avant relecture.", "Texte après relecture."
        approved = self.subject(task, "invitation", public)
        other = self.subject(task, "message", public)
        for sujet in (approved, other):
            self.overrides.objects.create(
                user_id=self.author.pk, sujet_id=sujet.pk, version_key=writing_model_versions(sujet)[0]["key"],
                body=saved,
            )
        pair = json.dumps([self.catalogue[approved.slug].source_key, saved, public], ensure_ascii=False)
        migration = import_module("study.migrations.0096_shared_expression_models")
        with patch.object(migration, "REVIEWED", {hashlib.sha256(pair.encode()).hexdigest()[:32]}):
            self.migrate()

        approved.refresh_from_db()
        self.assertEqual([version["body"] for version in approved.versions], [public])
        self.assertEqual(WritingSujetAdoptedActivity.objects.get(user=self.author).sujet, approved)
        private = PersonalWritingResponse.objects.get(user=self.author)
        self.assertEqual((private.sujet, private.body), (other, saved))
