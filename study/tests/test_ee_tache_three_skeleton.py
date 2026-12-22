"""Shared structure for every EE Tâche 3 model answer."""

import re

from django.test import SimpleTestCase

from study.catalogue import loader as content


def opinion_parts(text):
    match = re.fullmatch(
        r"(Pour ma part,.*?)\s+((?:Tout d’abord,|En effet,(?!.*Tout d’abord,)).*?)\s+"
        r"(?:(De plus,.*?)\s+)?(?:(Cependant,.*?)\s+)?(En conclusion,.*)",
        text,
    )
    if not match:
        return {}
    labels = ("Position", "Argument 1" if match[3] else "Argument", "Argument 2", "Nuance", "Conclusion")
    return {label: part for label, part in zip(labels, match.groups()) if part}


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
    single_argument_marker = "En effet,"
    concrete_support_marker = "Par exemple,"
    second_argument_marker = "De plus,"
    nuance_marker = "Cependant,"
    conclusion_marker = "En conclusion,"
    support_pattern = re.compile(
        r"[.!?:]\s+\S"
        r"|[,;]\s*(?:car|parce que|puisque|ce qui|afin de|de sorte que|si|à condition que|alors qu)\b"
        r"|\b(?:lorsque|quand|comme)\b|,\s+et\b",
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
        parts = opinion_parts(text)
        self.assertIn(
            list(parts),
            (
                ["Position", "Argument 1", "Argument 2", "Nuance", "Conclusion"],
                ["Position", "Argument 1", "Argument 2", "Conclusion"],
                ["Position", "Argument", "Nuance", "Conclusion"],
            ),
            text,
        )
        self.assertEqual(" ".join(parts.values()), text)
        markers = {
            "Position": self.stance_marker,
            "Argument": self.single_argument_marker,
            "Argument 1": self.first_argument_marker,
            "Argument 2": self.second_argument_marker,
            "Nuance": self.nuance_marker,
            "Conclusion": self.conclusion_marker,
        }
        for label, part in parts.items():
            self.assertTrue(part.startswith(markers[label]), text)
            self.assertEqual(text.count(markers[label]), 1, text)
            if label.startswith("Argument"):
                self.assertGreaterEqual(content._ee_word_count(part), 8, text)
                self.assertRegex(part, self.support_pattern, text)
            else:
                self.assertNotIn(self.concrete_support_marker, part, text)
        self.assertEqual(text.count(self.concrete_support_marker), 1, text)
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
            "un accès pour les livreurs et les secours",
            effective["ee-tache3:janvier:combinaison-17"].position_claire,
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
        self.assertIn("à condition que le prix final reste intéressant", flight)
        self.assertIn("Un billet à trente euros peut en coûter cent avec une valise", flight)
        self.assertIn("du prix du billet et des frais de bagage", flight)
        self.assertNotIn("meilleures garanties de sécurité", flight)
        devices = effective["ee-tache3:aout:combinaison-13"].position_claire
        self.assertIn("à condition que ces appareils soient bien protégés", devices)
        self.assertIn("si un cambrioleur pirate la caméra", devices)
        self.assertIn("toutes les mises à jour", devices)
        street_art = effective["ee-tache3:novembre:combinaison-10"].position_claire
        self.assertIn("faire connaître leur travail", street_art)
        self.assertIn("une visite guidée des fresques avec les artistes du quartier", street_art)
        self.assertIn("après consultation des habitants", street_art)

    def test_homework_answers_distinguish_revision_from_equal_access_to_help(self):
        revision = self.response_by_key["ee-tache3:mars:combinaison-6"].position_claire
        self.assertIn("à condition qu’ils ne durent pas plus de quinze minutes", revision)
        self.assertIn("fermer son cahier et les écrire de mémoire", revision)
        self.assertIn("un enfant est fatigué", revision)
        self.assertIn("les exercices nouveaux pour la classe", revision)
        access = self.opinion_blocks("ee-tache3:juillet:combinaison-9")
        self.assertIn(
            "les devoirs sont utiles à tous, à condition que les élèves puissent "
            "les faire seuls en quelques minutes",
            access["Position"],
        )
        self.assertIn("conjuguer de mémoire", access["Argument 1"])
        self.assertIn("repérer et corriger ses erreurs sans aide", access["Argument 2"])
        self.assertIn("tandis que l’autre doit attendre le lendemain", access["Nuance"])
        self.assertIn("les exercices difficiles pour la classe", access["Conclusion"])

    def opinion_blocks(self, key):
        return opinion_parts(self.response_by_key[key].position_claire)

    def test_uniform_answers_require_only_the_polo_for_different_reasons(self):
        for key, concern in (
            ("ee-tache3:avril:combinaison-12", "exprimer sa personnalité"),
            ("ee-tache3:decembre:combinaison-10", "trop chaud"),
        ):
            with self.subTest(key=key):
                blocks = self.opinion_blocks(key)
                self.assertIn("je suis favorable à l’uniforme", blocks["Position"])
                self.assertIn(concern, blocks["Nuance"])
                self.assertIn("je rendrais le polo obligatoire", blocks["Conclusion"])
                self.assertIn("choisir le reste", blocks["Conclusion"])

    def test_tablet_nuance_explains_the_condition_in_the_position(self):
        blocks = self.opinion_blocks("ee-tache3:mars:combinaison-7")
        self.assertIn("échanger avec leur professeur", blocks["Position"])
        self.assertIn("moins de temps pour poser des questions", blocks["Nuance"])
        self.assertIn("complète les échanges avec le professeur", blocks["Conclusion"])

    def test_drinks_nuance_explains_why_water_must_be_affordable(self):
        blocks = self.opinion_blocks("ee-tache3:janvier:combinaison-1")
        self.assertIn(
            "puissent y acheter de l’eau et des boissons peu sucrées à des prix abordables",
            blocks["Position"],
        )
        self.assertIn("si l’eau coûte plus cher que le soda", blocks["Nuance"])
        self.assertIn("sans sodas", blocks["Conclusion"])
        self.assertIn("de l’eau à petit prix", blocks["Conclusion"])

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

    def test_repaired_pairs_are_excluded_from_simulations(self):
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
                self.assertFalse(source.has_usable_documents)
