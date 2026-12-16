import json

from django.test import SimpleTestCase

from study.catalogue import registry as catalogue
from study.catalogue import loader as content
from study.tests.eo2_review_fixtures import PUBLISHED_ARCHIVE_INDEX
from study.tests.eo2_review_fixtures import assert_review_preservation, preserved_public_layouts
from study.tests.housing_work_fixtures import ORIGINAL_WORK_GROUPS


class TacheTwoWorkCorpusTests(SimpleTestCase):
    def setUp(self):
        catalogue.clear_catalogue_cache()
        self.addCleanup(catalogue.clear_catalogue_cache)
        self.dialogues = catalogue.tache_two_dialogues()
        self.by_group = {row.group: row for row in self.dialogues.values()}
        self.hints = json.loads(content.TACHE_TWO_SUBJECT_HINTS_PATH.read_text())["groups"]
        _, themes = catalogue.tache_two_subject_themes()
        self.reviewed_groups = {
            row.group for key, row in self.dialogues.items() if themes[key] == "travail"
        }

    def test_original_work_review_keeps_thirty_publications_and_fifteen_archived_models(self):
        publications = {
            key: row for key, row in self.dialogues.items() if row.group in ORIGINAL_WORK_GROUPS
        }
        groups = {row.group for row in publications.values()}
        self.assertEqual(len(publications), 30)
        self.assertEqual(len(groups), 15)
        history = catalogue.tache_two_location_history()
        for group in groups:
            with self.subTest(group=group):
                revisions = history[group].revisions
                if group in self.reviewed_groups:
                    index = PUBLISHED_ARCHIVE_INDEX[group]
                    before, after = revisions[index - 1:index + 1]
                else:
                    before = revisions[0]
                    after = preserved_public_layouts()[group]
                    self.assertEqual(len(before.questions), 8)
                    self.assertEqual(before.opening, after["opening"])
                    self.assertEqual(before.closing, after["closing"])
                    self.assertEqual(len(self.hints[group]), 8)
                    continue
                self.assertEqual(len(before.questions), 8)
                if group == "recruiter-scheduled-interview-preparation":
                    self.assertIn("ma venue", before.opening)
                    self.assertNotIn("ma venue", after.opening)
                else:
                    self.assertEqual(before.opening, after.opening)
                self.assertEqual(before.closing, after.closing)
                self.assertEqual(len(self.hints[group]), 8)

    def test_all_theme_review_preserves_earlier_public_editions(self):
        assert_review_preservation(self)

    def test_questions_name_concrete_information_without_assuming_the_role(self):
        expected = {
            "new-employee-company-orientation": {
                1: ("avec qui", "qui dirige"),
                2: ("bloque sur une tâche", "demander de l'aide"),
                4: ("priorités", "réunion", "message"),
                5: ("collègues à l'étranger", "Ghana", "Norvège", "si oui", "décalage horaire"),
                8: ("faire connaissance",),
            },
            "director-canada-fortnight-training": {
                1: ("ville", "dates"), 3: ("horaires", "week-end"),
                4: ("attestation de participation", "certificat"),
                5: ("vol", "hébergement", "repas", "déplacements"),
                7: ("aéroport", "allers-retours quotidiens", "centre de formation"),
            },
            "friend-first-workday-report": {
                1: ("allée au boulot comment", "trajet"),
                4: ("confié pour commencer", "le temps de faire"),
                5: ("une formation", "au fur et à mesure"),
                7: ("rentrée chez toi", "quelle heure"),
            },
            "newcomer-canada-friend-job-market": {
                1: ("statut", "renseignements fiables"),
                2: ("front-end", "back-end", "full stack", "Calgary"),
                3: ("diplôme en informatique", "expérience professionnelle", "projets réalisés"),
                4: ("LinkedIn", "recruteurs spécialisés"),
                5: ("projets", "compétences techniques", "GitHub"),
                6: ("recrutement", "plusieurs entretiens", "test de programmation"),
                7: ("salaire annuel brut",),
                8: ("bureau tous les jours", "à distance certains jours", "toute la semaine"),
            },
            "canadian-work-hours-home-country-comparison": {
                1: ("jours", "de quelle heure"), 3: ("pause déjeuner", "comptée"),
                7: ("ferme-t-elle", "équipes"),
            },
            "former-colleague-new-job-to-change-employment": {
                1: ("secteur", "poste"), 7: ("recrute", "consulter les offres"),
            },
            "new-colleague-quebec-career-migration": {
                1: ("étudié dans quel domaine", "pourquoi"),
                2: ("premier emploi", "trouvé"),
                3: ("Avant de vous installer ici", "d'autres pays que le Canada", "si oui"),
                5: ("logement", "démarches", "réseau"),
                6: ("rencontrer des gens", "en dehors du travail"),
                8: ("précédents emplois", "façon de travailler"),
            },
            "recruiter-scheduled-interview-preparation": {
                2: ("À quelle heure", "combien de temps"),
                4: ("Avec qui", "fonctions"),
                5: ("étapes", "mise en situation"),
                6: ("expérience", "compétences", "approfondir"),
                7: ("préparer quelque chose à l'avance",),
                8: ("CV", "références", "réalisations"),
            },
            "colleague-internal-job-change": {
                1: ("tâches", "journées"), 2: ("coordonn", "services"),
                3: ("horaires", "ancienne équipe"),
                4: ("télétravail", "décision urgente"),
                5: ("Si ce n'est pas indiscret", "d'environ combien"),
                6: ("prime", "montant", "calculée"),
            },
            "friend-upcoming-job-interview-advice": {
                3: ("motivation", "points faibles", "réponses toutes faites"),
                6: ("question me surprend", "temps de réfléchir"), 8: ("poser à la fin",),
            },
            "acquaintance-new-job-overall-experience": {
                6: ("assurance santé", "congés", "transports"), 7: ("Quelle part",),
            },
            "retirement-party-invitation": {8: ("Pour quand", "comment vous prévenir")},
            "supervisor-overseas-job-offer": {
                5: ("réévaluée", "coût de la vie"), 8: ("poste actuel", "poste équivalent"),
            },
            "friend-association-work-experience": {
                2: ("principales tâches",), 5: ("combien d'heures", "le soir"),
                3: ("bénévole se désiste", "remplacer"),
                6: ("s'ajoutent", "décales"), 7: ("rémunéré", "bénévolement"),
                8: ("sentiment d'être utile",),
            },
            "colleague-management-promotion-party": {
                1: ("Quel jour", "de quelle heure à quelle heure"),
                4: ("Qui avez-vous invité",), 5: ("venir accompagnés", "reste entre nous"),
            },
        }
        for group, questions in expected.items():
            for number, phrases in questions.items():
                with self.subTest(group=group, question=number):
                    for phrase in phrases:
                        self.assertIn(phrase, self.by_group[group].questions[number - 1].question)

    def test_first_day_and_association_reorders_keep_clear_response_dependent_routes(self):
        day = self.by_group["friend-first-workday-report"]
        revisions = catalogue.tache_two_location_history()[day.group].revisions
        previous, published = revisions[:2]
        for before, after in ((2, 4), (3, 5), (4, 2), (5, 3), (6, 6), (7, 7), (8, 8)):
            self.assertEqual(previous.questions[before - 1].question, published.questions[after - 1].question)
        self.assertIsNone(day.questions[2].follow_up_to)
        self.assertEqual(day.questions[4].follow_up_to, 4)
        self.assertIn("ne connaissais pas encore", day.questions[3].answer)
        self.assertEqual(
            [self.hints[day.group][index]["english"] for index in (1, 2, 3, 4)],
            [
                "Introductions on arrival or meeting colleagues over the course of the day",
                "At work: colleagues chatting or keeping to themselves",
                "First tasks assigned and work already done",
                "Training session or being shown what to do as she went along",
            ],
        )
        association = self.by_group["friend-association-work-experience"]
        self.assertEqual(association.questions[2].follow_up_to, 2)
        self.assertEqual(association.questions[5].follow_up_to, 5)
        self.assertIsNone(association.questions[6].follow_up_to)
        self.assertIn("rémunéré", association.questions[6].question)
        self.assertIn("emploi salarié", association.questions[6].answer)
        self.assertNotIn("recrutement", association.questions[1].question)
        self.assertNotIn("difficile", association.questions[7].question)
        self.assertIn("heures en plus", association.questions[5].answer)
        self.assertEqual(
            self.hints[association.group][4]["english"], "Weekly working hours and evening work",
        )

    def test_advice_and_official_checks_keep_information_boundaries(self):
        friend = self.by_group["friend-upcoming-job-interview-advice"]
        recruiter = self.by_group["recruiter-scheduled-interview-preparation"]
        self.assertIn("advice, not as a recruiter", friend.note)
        self.assertIn("already scheduled", recruiter.note)
        self.assertIsNone(friend.questions[1].follow_up_to)
        self.assertNotEqual(friend.questions[2].question, friend.questions[7].question)
        newcomer = self.by_group["newcomer-canada-friend-job-market"]
        self.assertIn("not hiring or legal guarantees", newcomer.note)
        self.assertIn("IRCC", newcomer.questions[0].answer)
        self.assertIn("offres que j'ai vues", newcomer.questions[2].answer)
        self.assertIsNone(newcomer.questions[1].follow_up_to)
        self.assertIn("Verify unresolved eligibility before proceeding", newcomer.note)
        self.assertNotIn("soir", newcomer.questions[6].answer)
        comparison = self.by_group["canadian-work-hours-home-country-comparison"]
        self.assertIn("not nationwide Canadian rules", comparison.note)
        self.assertIn("already work at this company", self.by_group[
            "new-employee-company-orientation"
        ].note)
        self.assertIn("within the same company", self.by_group["colleague-internal-job-change"].note)

    def test_overseas_collaboration_is_conditional_and_keeps_canteen_coverage(self):
        row = self.by_group["new-employee-company-orientation"]
        question = row.questions[4]
        self.assertEqual(question.topic, "Organisation du travail")
        self.assertIsNone(question.follow_up_to)
        self.assertIn("messages et les documents partagés", question.answer)
        self.assertIn("horaires de chacun", question.answer)
        self.assertIn("a possibility to check, not a prompt fact", row.note)
        self.assertIn("cantine ou une salle", row.questions[6].question)
        self.assertIn("Ghana, Norway", self.hints[row.group][4]["english"])
        self.assertIn("time zones", self.hints[row.group][4]["english"])

    def test_training_replies_distinguish_timetable_transport_and_participation_documents(self):
        row = self.by_group["director-canada-fortnight-training"]
        self.assertIn("voyages compris", row.questions[0].answer)
        self.assertIn("16 h 30", row.questions[2].answer)
        self.assertIn("pas une certification professionnelle", row.questions[3].answer)
        self.assertNotIn("navette", row.questions[5].answer)
        self.assertIn("taxi", row.questions[6].answer)
        self.assertIn("navette", row.questions[6].answer)
        self.assertIn("Une visite de Calgary", row.questions[7].answer)
