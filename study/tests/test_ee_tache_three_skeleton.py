"""Fixed structure for every EE Tâche 3 model answer."""

import re

from django.test import SimpleTestCase

from study.catalogue import loader as content
from study.notes.anchors import ee_tache_three_position_blocks


class EeTacheThreeSkeletonTests(SimpleTestCase):
    def test_edited_answer_is_trimmed_to_every_maximum(self):
        heading = " ".join(f"Titre{index}" for index in range(1, 11))
        synthese = " ".join(f"Synthèse{index}" for index in range(1, 71))
        point_de_vue = " ".join(f"Avis{index}" for index in range(1, 131))

        fitted = content.fit_ee_tache_three_answer(
            heading,
            synthese,
            point_de_vue,
        )

        self.assertEqual(content._ee_word_count(fitted[0]), 10)
        self.assertEqual(content._ee_word_count(fitted[1]), 60)
        self.assertEqual(content._ee_word_count(fitted[2]), 110)
        self.assertEqual(
            content._ee_word_count(
                content.ee_tache_three_answer_text(*fitted)
            ),
            180,
        )

    def test_word_truncation_drops_punctuation_opening_removed_text(self):
        self.assertEqual(
            content.truncate_ee_words("un deux (trois)", 2),
            "un deux",
        )
        self.assertEqual(
            content.truncate_ee_words("un deux. Trois", 2),
            "un deux.",
        )

    relation_markers = (
        "De son côté, le second",
        "En revanche, le second",
    )
    stance_marker = "Pour ma part,"
    first_argument_marker = "Tout d’abord,"
    concrete_support_marker = "Par exemple,"
    second_argument_marker = "De plus,"
    nuance_marker = "Cependant,"
    conclusion_marker = "En conclusion,"
    support_pattern = re.compile(
        r"[.!?:]\s+\S"
        r"|[,;]\s*(?:car|parce que|puisque|ce qui|afin de|de sorte que|si|à condition que|alors qu)\b"
        r"|\blorsque\b",
        re.IGNORECASE,
    )

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.months = content.load_ee_tache_three_months()
        cls.sources = tuple(
            combinaison
            for month in cls.months
            for combinaison in month.combinaisons
        )
        cls.responses = tuple(content.parse_ee_tache_three_responses(cls.months))
        cls.source_by_key = {row.content_key: row for row in cls.sources}
        cls.response_by_key = {row.content_key: row for row in cls.responses}

    def assert_opinion_skeleton(self, text):
        self.assertTrue(text.startswith(self.stance_marker), text)
        offsets = (
            text.find(self.stance_marker),
            text.find(self.first_argument_marker),
            text.find(self.second_argument_marker),
            text.find(self.nuance_marker),
            text.find(self.conclusion_marker),
        )
        self.assertTrue(all(offset >= 0 for offset in offsets), text)
        self.assertEqual(offsets, tuple(sorted(offsets)), text)
        self.assertIn(self.concrete_support_marker, text[offsets[1]:offsets[3]])
        first_argument = text[offsets[1]:offsets[2]]
        second_argument = text[offsets[2]:offsets[3]]
        self.assertGreaterEqual(content._ee_word_count(first_argument), 8, text)
        self.assertGreaterEqual(content._ee_word_count(second_argument), 8, text)
        self.assertRegex(first_argument, self.support_pattern, text)
        self.assertRegex(second_argument, self.support_pattern, text)
        blocks = ee_tache_three_position_blocks(text)
        self.assertEqual(
            [block["label"] for block in blocks],
            ["Position", "Argument 1", "Argument 2", "Nuance", "Conclusion"],
        )
        self.assertEqual("".join(block["text"] + block["separator"] for block in blocks), text)
        for marker in (
            self.stance_marker,
            self.first_argument_marker,
            self.concrete_support_marker,
            self.second_argument_marker,
            self.nuance_marker,
            self.conclusion_marker,
        ):
            self.assertEqual(text.count(marker), 1, text)
        self.assertNotRegex(text, r"\b(?:Argument [12]|Stance)\b")

    def assert_synthesis_frame(self, text):
        self.assertTrue(text.startswith("Les deux documents abordent"), text)
        self.assertIn("Le premier", text)
        self.assertEqual(
            sum(marker in text for marker in self.relation_markers),
            1,
            text,
        )

    def test_all_138_source_models_use_the_opinion_skeleton(self):
        self.assertEqual(len(self.sources), 138)
        for source in self.sources:
            with self.subTest(key=source.content_key):
                self.assert_opinion_skeleton(source.point_de_vue)
                self.assertTrue(
                    80 <= content._ee_word_count(source.point_de_vue) <= 120
                )
                answer = content.ee_tache_three_answer_text(
                    source.heading, source.synthese, source.point_de_vue,
                )
                self.assertTrue(120 <= content._ee_word_count(answer) <= 180)

    def test_all_78_effective_models_use_the_opinion_skeleton(self):
        self.assertEqual(len(self.responses), 78)
        self.assertEqual(sum(len(row.prompts) for row in self.responses), 138)
        for response in self.responses:
            with self.subTest(key=response.content_key):
                self.assert_opinion_skeleton(response.position_claire)
                self.assertTrue(
                    80 <= content._ee_word_count(response.position_claire) <= 120
                )
                answer = content.ee_tache_three_answer_text(
                    response.reformulation,
                    response.position,
                    response.position_claire,
                )
                self.assertTrue(120 <= content._ee_word_count(answer) <= 180)

    def test_loader_counts_remain_stable(self):
        self.assertEqual(len(self.sources), 138)
        self.assertEqual(len(self.responses), 78)
        self.assertEqual(sum(len(row.prompts) for row in self.responses), 138)

    def test_audited_semantic_corrections_remain_in_place(self):
        source = self.source_by_key
        effective = self.response_by_key

        self.assertIn(
            "même si certains élèves y voient une atteinte à leur vie privée",
            source["ee-tache3:avril:combinaison-8"].synthese,
        )
        self.assertIn(
            "le second reconnaît les économies",
            source["ee-tache3:decembre:combinaison-13"].synthese,
        )
        self.assertIn(
            "témoignage d’un jeune rentré chez ses parents après avoir perdu son emploi",
            source["ee-tache3:decembre:combinaison-15"].synthese,
        )
        self.assertIn(
            "Il cite aussi une amatrice devenue professionnelle, puis auteure",
            effective["ee-tache3:janvier:combinaison-2"].position,
        )
        self.assertNotIn(
            "Il faut surtout qu’il maîtrise aussi les règles d’hygiène",
            effective["ee-tache3:janvier:combinaison-2"].position_claire,
        )
        self.assertIn(
            "aux livreurs, aux policiers et aux services d’urgence",
            effective["ee-tache3:janvier:combinaison-17"].position_claire,
        )
        self.assertIn(
            "un aller-retour à bas prix vers l’Espagne",
            effective["ee-tache3:janvier:combinaison-19"].position_claire,
        )
        self.assertIn(
            "boire pendant une courte pause sans quitter l’établissement",
            effective["ee-tache3:janvier:combinaison-1"].position_claire,
        )
        self.assertNotIn(
            "De plus, certaines populations trop nombreuses peuvent toutefois",
            source["ee-tache3:avril:combinaison-4"].point_de_vue,
        )
        self.assertIn(
            "si on passe toutes ses soirées au bureau",
            source["ee-tache3:mai:combinaison-3"].point_de_vue,
        )
        self.assertIn(
            "je consulterais un professionnel si la situation ne s’améliorait pas",
            source["ee-tache3:mai:combinaison-3-bis"].point_de_vue,
        )
        self.assertNotIn(
            "privilégient le spectacle",
            source["ee-tache3:mai:combinaison-2"].point_de_vue,
        )
        self.assertIn(
            "limiter la quantité de publicités",
            source["ee-tache3:octobre:combinaison-1"].point_de_vue,
        )
        self.assertIn(
            "demander l’accord des propriétaires peut éviter des conflits et réduire les frais de nettoyage",
            source["ee-tache3:novembre:combinaison-10"].point_de_vue,
        )
        self.assertIn(
            "des adolescents trouvent l’uniforme trop chaud",
            source["ee-tache3:decembre:combinaison-10"].synthese,
        )

    def test_source_opinions_match_the_current_canonical_response(self):
        canonical_by_key = content.ee_canonical_by_content_key(3)
        for source in self.sources:
            key = canonical_by_key.get(source.content_key, source.content_key)
            with self.subTest(key=source.content_key):
                self.assertEqual(
                    source.point_de_vue,
                    self.response_by_key[key].position_claire,
                )

    def test_rewritten_opinions_leave_room_for_the_synthesis_and_title(self):
        for response in self.responses:
            with self.subTest(key=response.content_key):
                self.assertLessEqual(
                    content._ee_word_count(response.position_claire), 110,
                )

    def test_rewritten_examples_support_the_developed_argument(self):
        effective = self.response_by_key
        flight = effective["ee-tache3:janvier:combinaison-19"].position_claire
        self.assertIn("les frais de bagage peuvent augmenter la facture", flight)
        self.assertIn("Avec une valise, un aller-retour à bas prix", flight)
        self.assertIn("peut coûter plus cher qu’un billet classique", flight)
        self.assertIn("à condition que la sécurité soit garantie", flight)
        self.assertIn("je comparerais les prix, bagages compris", flight)
        self.assertNotIn("meilleures garanties de sécurité", flight)
        devices = effective["ee-tache3:aout:combinaison-13"].position_claire
        self.assertIn("Des mises à jour régulières corrigent certaines failles, mais pas toutes", devices)
        self.assertIn("je limiterais l’accès à mes données", devices)
        street_art = effective["ee-tache3:novembre:combinaison-10"].position_claire
        self.assertIn("faire connaître leur travail", street_art)
        self.assertIn("une visite guidée des fresques avec les artistes du quartier", street_art)
        self.assertIn("après consultation des habitants", street_art)

    def test_homework_answers_distinguish_revision_from_equal_access_to_help(self):
        revision = self.response_by_key["ee-tache3:mars:combinaison-6"].position_claire
        self.assertIn("à condition que les enfants puissent les faire seuls en quinze minutes", revision)
        self.assertIn("fermer son cahier et les écrire de mémoire", revision)
        self.assertIn("les exercices difficiles pour la classe", revision)
        access = self.response_by_key["ee-tache3:juillet:combinaison-9"].position_claire
        self.assertIn("apprendre deux vers chaque soir", access)
        self.assertIn("les vers qu’il oublie", access)
        self.assertIn("réciter un poème sans le comprendre", access)
        self.assertIn("une étude gratuite après la classe", access)

    def opinion_blocks(self, key):
        opinion = self.response_by_key[key].position_claire
        return {
            block["label"]: block["text"]
            for block in ee_tache_three_position_blocks(opinion)
        }

    def test_tablet_feedback_and_its_limit_concern_the_same_dictation(self):
        blocks = self.opinion_blocks("ee-tache3:mars:combinaison-7")
        self.assertIn("réécouter une phrase", blocks["Argument 1"])
        self.assertIn("« a » au lieu de « à »", blocks["Argument 2"])
        self.assertIn("ajouter l’accent sans comprendre", blocks["Nuance"])
        self.assertIn("je garderais la dictée sur tablette", blocks["Conclusion"])
        self.assertIn("expliquer la règle", blocks["Conclusion"])
        self.assertIn("l’appliquer dans une autre phrase", blocks["Conclusion"])
        self.assertNotIn("nuages", " ".join(blocks.values()))

    def test_drinks_model_weighs_school_funding_against_sugar_consumption(self):
        blocks = self.opinion_blocks("ee-tache3:janvier:combinaison-1")
        self.assertIn(
            "puissent y acheter de l’eau et des boissons peu sucrées à des prix abordables",
            blocks["Position"],
        )
        self.assertIn("payer le car", blocks["Argument 2"])
        self.assertIn("vente de sodas pour payer le car", blocks["Nuance"])
        self.assertIn("sans sodas", blocks["Conclusion"])

    def test_every_practice_question_has_two_texts_and_a_comparison(self):
        for source in self.sources:
            with self.subTest(key=source.content_key):
                self.assertTrue(source.sujet.endswith(" ?"))
                self.assertTrue(source.document1 and source.document2)
                self.assertNotEqual(source.document1, source.document2)
                self.assert_synthesis_frame(source.synthese)

    def test_complete_effective_pairs_use_the_flexible_synthesis_frame(self):
        for response in self.responses:
            with self.subTest(key=response.content_key):
                self.assert_synthesis_frame(response.position)
                for prompt in response.prompts:
                    self.assertEqual(prompt.text, self.source_by_key[prompt.content_key].sujet)

    def test_repaired_pairs_are_labelled_and_excluded_from_simulations(self):
        defective = {
            source.content_key: source
            for source in self.sources
            if (
                source.document2_missing
                or source.documents_identical
                or source.document1_invalid
            )
        }
        self.assertEqual(
            set(defective),
            {
                "ee-tache3:mai:combinaison-3-bis",
                "ee-tache3:juin:combinaison-2",
                "ee-tache3:juin:combinaison-3",
                "ee-tache3:decembre:combinaison-10",
            },
        )
        for key, source in defective.items():
            with self.subTest(key=key):
                self.assertIn("entraînement", source.source_note)
                self.assertFalse(source.has_usable_documents)
