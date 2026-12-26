from datetime import timedelta
from unittest.mock import ANY, patch

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from study.catalogue import registry as catalogue
from study.models import (
    WritingSimulationAttempt, WritingSimulationAttemptStatus, WritingSimulationEvaluationStatus,
    WrittenResponseCompletion,
)
from study.simulation import evaluation, writing_evaluation
from study.views import writing_simulation

from . import factories


class EE3SimulationTests(TestCase):
    def setUp(self):
        task = factories.make_task(factories.make_part("ee"), "tache-3")
        theme = factories.make_theme("debats-ee3", task=task)
        sources = catalogue.ee_tache_three_sources_by_key()
        self.valid = next(source for _, source in sources.values() if source.has_usable_documents)
        self.invalid = next(source for _, source in sources.values() if not source.has_usable_documents)
        self.prompt, self.invalid_prompt = [
            self.make_prompt(theme, source) for source in (self.valid, self.invalid)
        ]
        self.user = factories.make_user("ee3-simulation-owner")
        self.client.force_login(self.user)
        self.start_url = reverse("study:ee3_simulation_start")

    @staticmethod
    def make_prompt(theme, source):
        prompt = factories.make_response(theme=theme).prompts.get()
        prompt.content_key = source.content_key
        prompt.text = source.sujet
        prompt.save(update_fields=["content_key", "text"])
        return prompt

    def start(self):
        self.client.post(self.start_url, {"sujet_id": self.prompt.pk})
        attempt = WritingSimulationAttempt.objects.get(user=self.user)
        return attempt, reverse("study:ee3_simulation_attempt", args=[attempt.pk])

    def test_theme_arrow_skips_a_theme_without_usable_documents(self):
        task = self.prompt.theme.task
        self.invalid_prompt.theme = factories.make_theme("documents-manquants", order=2, task=task)
        self.invalid_prompt.save(update_fields=["theme"])
        theme = factories.make_theme("autre-debat", order=3, task=task)
        source = next(source for _, source in catalogue.ee_tache_three_sources_by_key().values()
                      if source.has_usable_documents and source != self.valid)
        first = self.make_prompt(theme, source)
        page = self.client.get(reverse("study:ee3_simulation"), {"sujet_id": self.prompt.pk})
        url = page.context["theme_navigation"]["next"]["url"]
        self.assertEqual(url, reverse("study:ee3_simulation", query={"sujet_id": first.pk}))
        self.assertEqual(self.client.get(url).context["documents"], (source.document1, source.document2))

    def test_practice_documents_are_frozen_without_editorial_notes(self):
        _, source = catalogue.ee_tache_three_sources_by_key()["ee-tache3:mai:combinaison-1"]
        self.prompt = self.make_prompt(self.prompt.theme, source)
        setup = self.client.get(reverse("study:ee3_simulation", query={"sujet_id": self.prompt.pk}))
        self.assertNotContains(setup, "adaptée pour l’entraînement")
        attempt, url = self.start()
        self.assertEqual(attempt.snapshot["documents"], [source.document1, source.document2])
        self.assertNotIn("source_note", attempt.snapshot)
        self.assertNotContains(self.client.get(url), "adaptée pour l’entraînement")

    @override_settings(EE3_SIMULATION_MINUTES=30, GROQ_API_KEY="fixture-groq-key")
    def test_selected_sources_and_each_section_are_frozen_submitted_and_graded(self):
        picker = self.client.get(reverse("study:ee3_subject_picker"))
        self.assertTemplateUsed(picker, "study/simulation/subject_picker_table.html")
        self.assertContains(picker, reverse("study:ee3_simulation", query={"sujet_id": self.prompt.pk}))
        self.assertNotContains(picker, reverse("study:ee3_simulation", query={"sujet_id": self.invalid_prompt.pk}))
        self.assertNotContains(picker, f'data-subject-retry-key="response:{self.invalid_prompt.response_id}"')
        self.assertEqual(self.client.post(self.start_url, {"sujet_id": self.invalid_prompt.pk}).status_code, 404)
        setup = self.client.get(reverse("study:ee3_simulation", query={"sujet_id": self.prompt.pk}))
        self.assertContains(setup, self.valid.sujet)
        self.assertEqual(setup.context["documents"], (self.valid.document1, self.valid.document2))
        self.assertContains(setup, '<details class="ee1-source-documents" open>')
        self.assertFalse(WritingSimulationAttempt.objects.filter(user=self.user).exists())
        attempt, url = self.start()
        self.assertEqual(attempt.deadline_at - attempt.started_at, timedelta(minutes=30))
        self.assertEqual(attempt.prompt_id, self.prompt.pk)
        self.assertEqual(attempt.snapshot["documents"], [self.valid.document1, self.valid.document2])
        self.prompt.text = "Nouveau sujet"
        self.prompt.save(update_fields=["text"])
        page = self.client.get(url)
        self.assertTemplateUsed(page, "study/simulation/writing_simulation_attempt.html")
        self.assertContains(page, self.valid.sujet)
        self.assertContains(page, "Document 1")
        self.assertContains(page, "Document 2")
        self.assertContains(page, "40–60")
        self.assertContains(page, "80–120")
        self.assertNotContains(page, "Nouveau sujet")
        revision = page.context["draft_revision"]

        synthesis = " ".join(["synthèse"] * 40)
        position = " ".join(["opinion"] * 80)
        for data, error in (
            ({"body": synthesis.rsplit(maxsplit=1)[0], "position_body": position + " opinion"}, "entre 40 et 60 mots"),
            ({"body": synthesis + " synthèse", "position_body": position.rsplit(maxsplit=1)[0]}, "entre 80 et 120 mots"),
        ):
            rejected = self.client.post(url, {"action": "submit", "draft_revision": revision, **data})
            self.assertContains(rejected, error, status_code=400)

        with patch.object(writing_simulation.evaluations, "wake") as wake, self.captureOnCommitCallbacks(execute=True):
            submitted = self.client.post(url, {
                "action": "submit", "body": synthesis, "position_body": position, "evaluation_consent": "groq",
                "draft_revision": revision,
            })
        self.assertRedirects(submitted, url)
        attempt.refresh_from_db()
        self.assertEqual((attempt.body, attempt.position_body, attempt.word_count), (synthesis, position, 120))
        self.assertEqual(attempt.evaluation_status, WritingSimulationEvaluationStatus.PROCESSING)
        wake.assert_called_once_with("groq")
        job, _ = writing_simulation._claim_evaluation(copilot=False)
        with (
            patch.object(writing_evaluation, "score", return_value={"score": 12}) as score,
            patch("study.views.writing_simulation.connections.close_all"),
        ):
            job.run()
        score.assert_called_once_with(
            task_number=3, provider="groq", subject=self.valid.sujet, response=synthesis, position=position,
            documents=[self.valid.document1, self.valid.document2], word_count=120, word_min=120, word_max=180, timings=ANY,
        )
        result = self.client.get(url)
        self.assertContains(result, position)
        self.assertContains(result, self.valid.sujet)
        self.assertContains(result, "Dans une première partie de 40 à 60 mots")
        self.assertEqual(result.context["session_subject_nav"]["total"], 1)
        self.assertEqual(self.client.get(reverse("study:export_account")).json()["writing_simulation_attempts"][0]["position_body"], position)

    @override_settings(GROQ_API_KEY="fixture-groq-key")
    def test_optional_title_counts_only_toward_the_total_and_survives_draft_conflicts(self):
        attempt, url = self.start()
        timer = reverse("study:ee3_simulation_timer", args=[attempt.pk])
        draft = {
            "title": "Lire autrement", "body": " ".join(["texte"] * 60), "position_body": " ".join(["avis"] * 118),
        }
        self.client.post(url, {
            **draft, "title": "", "action": "save", "draft_revision": self.client.get(url).context["draft_revision"],
        })
        revision = self.client.get(url).context["draft_revision"]
        self.assertRedirects(self.client.post(timer, {
            **draft, "timer_minutes": "7", "timer_seconds": "30", "draft_revision": revision,
        }), url)
        page = self.client.get(url)
        self.assertEqual(page.context["word_count"], 180)
        conflict = self.client.post(url, {**draft, "title": "Autre titre", "action": "save", "draft_revision": revision})
        self.assertContains(conflict, "Autre titre", status_code=409)
        attempt.refresh_from_db()
        self.assertEqual(attempt.title, draft["title"])

        submission = {
            **draft, "action": "submit", "draft_revision": page.context["draft_revision"], "evaluation_consent": "groq",
        }
        with patch.object(writing_simulation.evaluations, "wake") as wake, self.captureOnCommitCallbacks(execute=True):
            rejected = self.client.post(url, {**submission, "title": "Lire autrement demain"})
            self.assertContains(rejected, "entre 120 et 180 mots, titre compris", status_code=400)
            self.assertContains(rejected, "Lire autrement demain", status_code=400)
            self.assertRedirects(self.client.post(url, submission), url)
        wake.assert_called_once_with("groq")
        attempt.refresh_from_db()
        self.assertEqual(attempt.word_count, 180)
        result = self.client.get(url)
        self.assertEqual(result.context["response_copy"], "\n\n".join(draft.values()))
        self.assertContains(result, "Synthèse neutre · 60 / 40–60 mots")
        exported = self.client.get(reverse("study:export_account")).json()["writing_simulation_attempts"][0]
        self.assertEqual((exported["sujet"], exported["title"]), (self.valid.content_key, draft["title"]))
        job, _ = writing_simulation._claim_evaluation(copilot=False)
        with (
            patch.object(writing_evaluation, "score", return_value={"score": 12}) as score,
            patch("study.views.writing_simulation.connections.close_all"),
        ):
            job.run()
        self.assertEqual(score.call_args.kwargs["title"], draft["title"])
        self.assertEqual(score.call_args.kwargs["response"], draft["body"])
        attempt.title = "Autre titre"
        with self.assertRaises(ValidationError):
            attempt.save()

    @patch("study.views.writing_simulation.MAX_BODY_LENGTH", 14)
    def test_older_forms_preserve_the_title_and_count_it_toward_the_save_limit(self):
        attempt, url = self.start()
        attempt.title = "Titre"
        attempt.save(update_fields=["title"])
        timer = reverse("study:ee3_simulation_timer", args=[attempt.pk])
        draft = {"body": "Texte", "position_body": "Avis", "draft_revision": self.client.get(url).context["draft_revision"]}
        for endpoint, fields in ((url, {"action": "save"}), (timer, {"timer_minutes": "3", "timer_seconds": "0"})):
            with self.subTest(endpoint=endpoint):
                response = self.client.post(endpoint, {**draft, **fields, "body": "Texte!"})
                self.assertContains(response, "trop longue", status_code=400)
        saved = self.client.post(url, {**draft, "action": "save"}, follow=True)
        self.assertRedirects(saved, url)
        self.assertContains(saved, "Brouillon enregistré.")
        self.assertNotContains(saved, 'class="notice"')
        attempt.refresh_from_db()
        self.assertEqual((attempt.title, attempt.body, attempt.position_body), ("Titre", "Texte", "Avis"))

    @override_settings(GROQ_API_KEY="fixture-groq-key")
    def test_overtime_saves_both_sections_without_automatically_grading(self):
        attempt, url = self.start()
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(deadline_at=timezone.now() - timedelta(seconds=1))
        revision = self.client.get(url).context["draft_revision"]
        with patch.object(writing_simulation.evaluations, "wake") as wake, self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(self.client.post(url, {
                "action": "save", "body": "Le premier document oppose deux idées.",
                "position_body": "Je défends cette idée.",
                "evaluation_consent": "groq",
                "draft_revision": revision,
            }), url)
        wake.assert_not_called()
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WritingSimulationAttemptStatus.ACTIVE)
        self.assertEqual(attempt.body, "Le premier document oppose deux idées.")
        self.assertEqual(attempt.position_body, "Je défends cette idée.")
        timer = reverse("study:ee3_simulation_timer", args=[attempt.pk])
        self.assertRedirects(self.client.post(timer, {"timer_minutes": "1", "timer_seconds": "30"}), url)
        editor = self.client.get(url)
        self.assertGreater(editor.context["remaining_seconds"], 0)
        self.assertContains(editor, attempt.position_body)

    @override_settings(GROQ_API_KEY="")
    def test_finalized_session_preserves_unsaved_text_from_other_tabs(self):
        attempt, url = self.start()
        revision = self.client.get(url).context["draft_revision"]
        response = {"body": " ".join(["synthèse"] * 40), "position_body": " ".join(["opinion"] * 80)}
        self.assertRedirects(self.client.post(url, {
            "action": "submit", **response, "draft_revision": revision,
        }), url)
        attempt.refresh_from_db()
        timer = reverse("study:ee3_simulation_timer", args=[attempt.pk])
        draft = {"title": "Autre titre", "body": "  Mon autre synthèse.\n\n<texte>  ", "position_body": "\nMon autre avis.\n "}

        for endpoint, extra in (
            (url, {"action": "save"}),
            (url, {"action": "submit"}),
            (timer, {"timer_minutes": "7", "timer_seconds": "30"}),
        ):
            with self.subTest(endpoint=endpoint, extra=extra):
                rejected = self.client.post(endpoint, {**draft, **extra, "draft_revision": revision})
                self.assertContains(rejected, "Vos modifications n’ont pas été enregistrées.", status_code=409)
                self.assertContains(rejected, "&lt;texte&gt;", status_code=409)
                self.assertContains(rejected, ">Une réponse est déjà enregistrée pour cette séance.</p>", status_code=409)
                self.assertEqual({part["field"]: part["text"] for part in rejected.context["unsaved_parts"]}, draft)
                self.assertRedirects(self.client.post(endpoint, {**response, **extra, "draft_revision": revision}), url)
        deadline = attempt.deadline_at
        attempt.refresh_from_db()
        self.assertEqual((attempt.body, attempt.position_body, attempt.deadline_at, attempt.status),
                         (response["body"], response["position_body"], deadline, WritingSimulationAttemptStatus.SUBMITTED))

    def test_equivalent_comparison_prompts_are_listed_once_but_keep_separate_history(self):
        attempt, attempt_url = self.start()
        other_source = next(
            source for _, source in catalogue.ee_tache_three_sources_by_key().values()
            if source.has_usable_documents and source.content_key != self.prompt.content_key
        )
        other = self.make_prompt(self.prompt.theme, other_source)
        other.response = self.prompt.response
        other.is_canonical = False
        other.save(update_fields=["response", "is_canonical"])
        retry = reverse("study:subject_retry", args=["ee", "tache-3", "response", other.response_id])
        self.assertEqual(self.client.post(retry, {"retry": "1"}).status_code, 302)
        picker_url = reverse("study:ee3_subject_picker")
        rows = self.client.get(picker_url, {"etat": "retry", "deduplicate": "0"}).context["page"]
        self.assertEqual({row["subject_id"]: row["count"] for row in rows}, {self.prompt.pk: 1, other.pk: 0})

        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(status=WritingSimulationAttemptStatus.SUBMITTED)
        bilan = self.client.get(attempt_url)
        self.assertContains(bilan, 'name="retry" value="0"', count=1)
        self.assertContains(bilan, retry)
        self.assertNotContains(bilan, 'data-writing-sujet-completion-form')
        completion = reverse("study:subject_completion", args=["ee", "tache-3", other.response_id])
        self.assertContains(bilan, completion)
        self.assertFalse(WrittenResponseCompletion.objects.filter(user=self.user).exists())
        marked = self.client.post(completion, {"completed": "1"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertTrue(marked.json()["completed"])
        self.assertContains(self.client.get(attempt_url), 'title="Sujet terminé"', count=1)
        self.assertContains(self.client.get(picker_url, {"deduplicate": "0"}), 'title="Sujet terminé"', count=2)

        self.client.post(self.start_url, {"sujet_id": other.pk})
        picker = self.client.get(picker_url, {"etat": "retry"})
        self.assertEqual((picker.context["total"], picker.context["practiced_total"]), (1, 1))
        self.assertContains(picker, 'name="retry" value="0"', count=1)
        page = self.client.get(reverse("study:ee3_simulation"), {"sujet_id": self.prompt.pk})
        self.assertEqual([item["id"] for item in page.context["saved_sessions"]], [attempt.pk])
        for _ in range(8):
            self.client.post(self.start_url, {"sujet_id": self.prompt.pk})
        query = {"sujet_id": self.prompt.pk, "seances": 2}
        older_url = reverse("study:ee3_simulation", query=query)
        older = self.client.get(older_url)
        self.assertEqual([item["id"] for item in older.context["saved_sessions"]], [attempt.pk])
        delete = reverse("study:ee3_simulation_delete", query=query)
        self.assertEqual(older.context["delete_url"], delete)
        self.assertRedirects(self.client.post(delete, {"simulation": attempt.pk}), older_url)

    def test_retired_publication_keeps_private_history_and_frozen_documents(self):
        attempt, url = self.start()
        self.prompt.is_active = False
        self.prompt.save(update_fields=["is_active"])
        selected = reverse("study:ee3_simulation", query={"sujet_id": self.prompt.pk})
        history = reverse("study:ee3_simulation", fragment="lv-saved-title")
        picker = reverse("study:ee3_subject_picker")
        self.assertContains(self.client.get(picker), f'href="{history}"')
        self.assertRedirects(self.client.get(selected), history)
        self.assertEqual(self.client.post(self.start_url, {"sujet_id": self.prompt.pk}).status_code, 404)
        saved = self.client.get(history)
        self.assertContains(saved, url)
        self.assertContains(saved, self.valid.sujet)
        self.assertContains(saved, 'id="lv-start" disabled')
        attempt_page = self.client.get(url)
        self.assertEqual(attempt_page.context["documents"], [self.valid.document1, self.valid.document2])
        self.client.post(url, {
            "action": "abandon", "body": "", "position_body": "", "draft_revision": attempt_page.context["draft_revision"],
        })
        result = self.client.get(url)
        self.assertNotContains(result, "Étudier ce sujet")
        self.assertNotContains(result, "Progression du sujet")
        self.client.force_login(factories.make_user("ee3-another-owner"))
        self.assertNotContains(self.client.get(picker), f'href="{history}"')
        self.assertEqual(self.client.get(selected).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertNotContains(self.client.get(history), self.valid.sujet)

    def test_corrected_copy_keeps_synthesis_and_opinion_separate(self):
        attempt, _ = self.start()
        synthesis = "Les deux auteurs comparent les avantages de la lectur."
        position = "Je préfère lire un livr dans le train."
        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            status=WritingSimulationAttemptStatus.SUBMITTED,
            body=synthesis, position_body=position, evaluation_status=WritingSimulationEvaluationStatus.READY,
            evaluation={"score": 12, "improvedResponse": "", "corrections": [
                {"before": "lectur", "after": "lecture"}, {"before": "livr", "after": "livre"},
            ]},
        )
        endpoint = reverse("study:ee3_simulation_evaluate", args=[attempt.pk])
        report = self.client.get(endpoint).json()["report"]
        self.assertTrue(report["proposalFromCorrections"])
        self.assertEqual(report["improvedParts"], [synthesis.replace("lectur", "lecture"), position.replace("livr", "livre")])
        incomplete = self.client.patch(endpoint, {"provider": "groq", "parts": ["Une seule partie."]},
                                       content_type="application/json")
        self.assertEqual(incomplete.status_code, 400)

    def test_grading_keeps_the_title_separate_in_evidence_proposals_and_personal_edits(self):
        attempt, _ = self.start()
        title = "La lectur"
        synthesis = " ".join(["synthèse"] * 60)
        position = " ".join(["avis"] * 118)
        inputs = dict(
            task_number=3, subject=self.valid.sujet, documents=attempt.snapshot["documents"],
            title=title, response=synthesis, position=position, word_count=180, word_min=120, word_max=180,
        )
        report = {
            "score": 12, "scoreRange": {"min": 11, "max": 13}, "gradeEvidenceIds": ["E1"],
            "taskCompliance": [{"item": "Titre", "status": "Met", "evidenceId": "E1", "evidence": "Présent."}],
            "criteria": {
                key: {"rating": "Adequate", "evidenceIds": ["E2"], "evidence": "Clair."}
                for key in ("linguistic", "pragmatic", "sociolinguistic")
            },
            "corrections": [{"before": "lectur", "after": "lecture", "type": "Orthographe", "why": "Il manque un e."}],
            "improvedTitle": "La lecture", "improvedResponse": synthesis, "improvedPosition": position,
        }
        with patch.object(evaluation, "request_report", return_value=report) as request:
            accepted = writing_evaluation.score(**inputs)
            _, packet, schema = request.call_args.args
            self.assertIn(self.valid.sujet, packet["instruction"])
            self.assertEqual(packet["title"]["text"], title)
            self.assertEqual(packet["sections"]["synthesis"]["wordCount"], 60)
            self.assertIn("improvedTitle", schema["required"])
            self.assertEqual(accepted["gradeEvidence"], [title])
            self.assertEqual(accepted["improvedParts"], ["La lecture", synthesis, position])
            self.assertEqual(accepted["improvedWordCount"], 180)
            self.assertIn("proposalTarget", accepted)
            request.return_value = {**report, "improvedTitle": "La lecture aujourd’hui"}
            fallback = writing_evaluation.score(**inputs)
            self.assertNotIn("proposalTarget", fallback)
            self.assertEqual(fallback["improvedParts"], accepted["improvedParts"])

        WritingSimulationAttempt.objects.filter(pk=attempt.pk).update(
            status=WritingSimulationAttemptStatus.SUBMITTED, title=title, body=synthesis, position_body=position,
            evaluation_status=WritingSimulationEvaluationStatus.READY, evaluation=accepted,
        )
        endpoint = reverse("study:ee3_simulation_evaluate", args=[attempt.pk])
        edit = {"provider": "groq", "parts": ["Mon titre", synthesis, position]}
        missing_title = self.client.patch(endpoint, {**edit, "parts": [synthesis, position]}, content_type="application/json")
        self.assertEqual(missing_title.status_code, 400)
        saved = self.client.patch(endpoint, edit, content_type="application/json")
        self.assertEqual(saved.json()["proposalEdit"]["parts"], edit["parts"])
        attempt.refresh_from_db()
        self.assertEqual(attempt.title, title)

    def test_grading_cannot_cite_documents_and_checks_both_proposal_lengths(self):
        synthesis = "Les deux auteurs comparent les avantages de la lecture."
        position = "Je préfère lire un livre dans le train."
        documents = (
            "Le premier texte indique que les livres neufs peuvent coûter 35 euros.",
            "La bibliothèque permet de lire sans acheter de livres, selon le second texte.",
        )
        second_view = "Le second met en avant la possibilité d’emprunter ses livres à la bibliothèque."
        report = {
            "score": 12, "scoreRange": {"min": 11, "max": 13},
            "gradeEvidenceIds": ["E1", "E2"],
            "taskCompliance": [
                {"item": "Document 2", "status": "Missing", "evidenceId": "",
                 "evidence": "The original does not explain the second view.", "proposalQuote": second_view},
                {"item": "Neutralité", "status": "Met", "evidenceId": "E1", "evidence": "Neutre.", "proposalQuote": ""},
            ],
            "criteria": {
                key: {"rating": "Adequate", "evidenceIds": ["E1", "E2"], "evidence": "Clair."}
                for key in ("linguistic", "pragmatic", "sociolinguistic")
            },
            "corrections": [{
                "before": documents[0], "after": "Une phrase modifiée.",
                "type": "Style", "why": "Ce passage n’appartient pas à la réponse.",
            }],
            "improvedResponse": " ".join(["comparaison"] * 39),
            "improvedPosition": " ".join(["argument"] * 81),
        }
        inputs = dict(task_number=3, subject="La lecture", response=synthesis, position=position,
                      documents=documents, word_count=17, word_min=120, word_max=180)
        with patch.object(evaluation, "request_report", return_value=report) as request:
            result = writing_evaluation.score(**inputs)
            instruction, packet, schema = request.call_args.args
            self.assertIn("Limit the synthesis to the sources; the learner's position may go beyond them", instruction)
            self.assertIn("assess fidelity to document 1 and document 2 separately", instruction)
            self.assertIn("improvedResponse: [Neutral synthesis of both documents", instruction)
            self.assertIn("improvedPosition: [Learner's position developed", instruction)
            self.assertEqual(packet["documents"], list(documents))
            self.assertEqual(packet["sections"]["synthesis"]["passages"], [{"id": "E1", "text": synthesis}])
            self.assertEqual(packet["sections"]["position"]["passages"], [{"id": "E2", "text": position}])
            self.assertIn("improvedPosition", schema["required"])
            self.assertEqual(result["gradeEvidence"], [synthesis, position])
            self.assertEqual(result["corrections"], [])
            self.assertEqual(result["improvedResponse"], "")
            report["corrections"] = []
            report["improvedResponse"] = (
                f"Le premier document cite un prix de 35 euros. {second_view} {synthesis} "
                "L’un évoque le coût de l’achat, tandis que l’autre rappelle qu’il existe une solution sans achat."
            )
            report["improvedPosition"] = (
                f"{position} À mes yeux, un voyage est un bon moment pour lire. Quand je pars le matin, je n’ai "
                "pas toujours envie de regarder mon téléphone. Avec un roman, je peux rester concentré sur une "
                "seule histoire et reprendre ma lecture le soir. Si j’ai oublié mon livre, je peux en emprunter "
                "un à la bibliothèque avant le prochain trajet. La lecture me donne ainsi une bonne raison "
                "de mettre mon écran de côté."
            )
            development = {
                "quote": position, "decision": "Develop",
                "replacement": "Je préfère lire un livre dans le train : je profite ainsi du trajet pour me détendre.",
                "why": "Support your preference with a specific benefit of reading while travelling.",
            }
            report["relevance"] = [
                {"quote": synthesis, "decision": "Develop",
                 "replacement": "Selon les auteurs, emprunter reste la meilleure solution pour lire régulièrement.",
                 "why": "A neutral synthesis should not add this judgment."},
                development,
            ]
            request.reset_mock()
            accepted = writing_evaluation.score(**inputs)
            request.assert_called_once()
            self.assertEqual(accepted["improvedParts"], [
                report["improvedResponse"], report["improvedPosition"].replace(position, development["replacement"]),
            ])
            self.assertEqual(accepted["relevance"], [development])
            self.assertEqual(accepted["taskCompliance"][0]["status"], "Missing")
            request.return_value = {**report, "improvedResponse": report["improvedResponse"].replace(
                second_view, "Les deux auteurs s’adressent à des lecteurs qui réfléchissent à leurs habitudes.",
            )}
            missing_source = writing_evaluation.score(**inputs)
            self.assertEqual((missing_source["score"], missing_source["improvedResponse"]), (12, ""))
            request.return_value = {**report, "improvedResponse": report["improvedResponse"].replace("35", "45")}
            inaccurate = writing_evaluation.score(**inputs)
            self.assertEqual((inaccurate["score"], inaccurate["improvedResponse"]), (12, ""))
            request.return_value = {**report, "improvedPosition": ""}
            incomplete = writing_evaluation.score(**inputs)
            self.assertEqual(incomplete["score"], 12)
            self.assertEqual(incomplete["improvedResponse"], "")
            self.assertNotIn("improvedParts", incomplete)
