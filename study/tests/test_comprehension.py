from __future__ import annotations

import json
import re
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from study.audio import listening
from study.catalogue import loader as content
from study.catalogue import registry as catalogue
from study.management.commands.import_content import Command
from study.models import (
    AccountAccess,
    Annotation,
    Card,
    CardState,
    CardType,
    ComprehensionAnswer,
    ComprehensionAttempt,
    ComprehensionAttemptStatus,
    ComprehensionChoice,
    ComprehensionMode,
    ComprehensionQuestion,
    ComprehensionQuestionOverride,
    ComprehensionQuestionStudy,
    ComprehensionTest,
    ComprehensionTestCompletion,
    EO3Narration,
    FrenchNarration,
    Phrase,
    PhraseCategory,
    PhraseTier,
    Rating,
    ReviewLog,
    ReviewSession,
)
from study.views.account import ACCOUNT_EXPORT_VERSION
from study.views.comprehension import _build_comprehension_test_snapshot, _weighted_practice_score

from . import factories


READING_NOTEBOOK = """\
## Test 1 · Quick review
| Question | Look for | What to do with it |
| --- | --- | --- |
| 39 · Library hours | *dès mardi* | Check when the change starts. |

## Test 1 · Q39 — La bibliothèque

<details lang="fr" markdown="1" data-layout="notice">
<summary>Transcription française</summary>

Avis aux lecteurs.

==Dès mardi==, la bibliothèque ouvrira à midi.

**Question 39.** Quand les horaires changent-ils ?
</details>
<details lang="en" markdown="1">
<summary>English translation</summary>

Notice to readers.

Starting Tuesday, the library will open at noon.

**Question 39.** When do the hours change?
</details>
<details markdown="1">
<summary>Q39 · Choices & answer</summary>

| | Français | English |
| --- | --- | --- |
| A | Lundi | Monday |
| B | Mardi | Tuesday |
| C | Jeudi | Thursday |
| D | Vendredi | Friday |

**Answer: B**

**A.** Monday is too early.
**B.** *Dès mardi* means starting Tuesday.
**C.** Thursday is two days later.
**D.** Friday is three days later.
</details>

### Vocabulary & useful expressions

| Français | English in context |
| --- | --- |
| *à midi* | at noon |

### Reading strategies

Separate the date from the opening time.
"""


def reading_test(source=READING_NOTEBOOK, count=1):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "ce").mkdir()
        (root / "ce/test_01.md").write_text(source, encoding="utf-8")
        manifest = root / "tests.json"
        manifest.write_text(json.dumps({"tests": [{
            "slug": "ce-test-1", "mode": "ecrite", "number": 1, "source": "test_01.md",
            "expected_question_count": count, "is_published": True,
        }]}), encoding="utf-8")
        with patch.object(content, "COMPREHENSION_DIR", root), patch.object(content, "COMPREHENSION_TESTS_PATH", manifest):
            return content.load_comprehension_tests()[0]


class ComprehensionContentTests(SimpleTestCase):
    def test_bundled_tests_are_complete_or_explicitly_unpublished(self):
        catalogue = content.load_comprehension_tests()
        reading = [test for test in catalogue if test.mode == "ecrite"]
        self.assertEqual([test.slug for test in reading], [f"ce-test-{n}" for n in (*range(1, 41), 101, 102, 103, 104)])
        unsupported = set()
        for test in reading:
            self.assertEqual(test.is_published, test.number <= 40)
            self.assertEqual([q.number for q in test.questions], list(range(1, 40)))
            for question in test.questions:
                self.assertNotIn("image", question.reading)
                self.assertTrue(question.passage_fr)
                self.assertTrue(question.passage_en)
                self.assertFalse(question.listening)
                evidence = question.reading["evidence"]
                self.assertEqual("".join(text for text, _ in evidence), question.passage_fr)
                if not any(marked for _, marked in evidence):
                    unsupported.add((test.number, question.number))
                self.assertTrue(any(not marked and text.strip() for text, marked in evidence), question.content_key)
                self.assertRegex(question.correct_explanation, r"\*\*[^*]+\*\*", question.content_key)
        self.assertEqual(unsupported, {
            (6, 30), (9, 16), (9, 39), (18, 23), (21, 38), (22, 27),
            (28, 38), (32, 28), (34, 37), (36, 24), (36, 26), (38, 38), (40, 28),
        })
        tests = [test for test in catalogue if test.mode == "orale"]

        self.assertEqual(
            [test.slug for test in tests],
            [
                "co-test-1",
                "co-test-2",
                "co-test-3",
                "co-test-4",
                "co-test-5",
                "co-test-6",
                "co-test-7",
                "co-test-8",
                "co-test-9",
                "co-test-10",
                "co-test-11",
                "co-test-12",
                "co-test-13",
                "co-test-14",
                "co-test-15",
                "co-test-16",
                "co-test-17",
                "co-test-18",
                "co-test-19",
                "co-test-20",
                "co-test-21",
                "co-test-22",
                "co-test-23",
                "co-test-24",
                "co-test-25",
                "co-test-26",
                "co-test-27",
                "co-test-28",
                "co-test-29",
                "co-test-30",
                "co-test-31",
                "co-test-32",
                "co-test-33",
                "co-test-34",
                "co-test-35",
                "co-test-36",
                "co-test-37",
                "co-test-38",
                "co-test-39",
                "co-test-40",
                "co-test-101",
                "co-test-102",
                "co-test-103",
            ],
        )
        self.assertEqual(
            [len(test.questions) for test in tests],
            [39] * 43,
        )
        self.assertEqual(
            [test.is_published for test in tests],
            [True] * 40 + [False] * 3,
        )
        self.assertEqual(
            {
                test.slug: [question.number for question in test.questions]
                for test in tests
                if test.mode == "orale"
            },
            {f"co-test-{number}": list(range(1, 40)) for number in (*range(1, 41), 101, 102, 103)},
        )
        self.assertTrue(
            all(
                question.content_key == f"co:{test.slug}:q{question.number:02d}"
                for test in tests
                if test.mode == "orale"
                for question in test.questions
            )
        )
        self.assertTrue(
            all(
                len(question.choices) == 4
                and sum(choice.is_correct for choice in question.choices) == 1
                for test in tests
                for question in test.questions
            )
        )

    def test_reading_evidence_keeps_the_decisive_phrase_without_redundant_examples(self):
        tests = {test.slug: test for test in content.load_comprehension_tests()}
        purpose = "histoire de tenir compagnie à ces personnes isolées"
        for slug, number, expected in (
            ("ce-test-3", 18, "un minimum de contraintes pour un maximum de plaisir"),
            ("ce-test-3", 20, purpose),
            ("ce-test-5", 39, "élargir au maximum l’accès à la connaissance"),
            ("ce-test-14", 21, purpose),
        ):
            with self.subTest(slug=slug, number=number):
                question = next(q for q in tests[slug].questions if q.number == number)
                self.assertEqual([text for text, marked in question.reading["evidence"] if marked], [expected])

    def test_reading_evidence_follows_the_question_when_a_passage_is_reused(self):
        tests = {test.slug: test for test in content.load_comprehension_tests()}
        food = "les beignets à la crème avaient passé la journée au soleil"
        advice = "le bon sens du consommateur doit prévaloir"
        for slug, number, expected, unrelated in (
            ("ce-test-10", 15, food, advice),
            ("ce-test-19", 31, advice, food),
        ):
            with self.subTest(slug=slug, number=number):
                question = next(q for q in tests[slug].questions if q.number == number)
                self.assertIn(unrelated, question.passage_fr)
                evidence = " ".join(text for text, marked in question.reading["evidence"] if marked)
                self.assertIn(expected, evidence)
                self.assertNotIn(unrelated, evidence)

    def test_legacy_reading_cards_match_both_editions_and_the_reviewed_transcriptions(self):
        questions = {
            q.content_key: q
            for test in content.load_comprehension_tests()
            if test.mode == "ecrite" and (test.number <= 40 or 101 <= test.number <= 104)
            for q in test.questions
        }
        current, previous = set(), {}
        for (source, image, prompt, answer), (key, digest) in catalogue.legacy_reading_cards().items():
            question = questions[key]
            correct = next(c for c in question.choices if c.is_correct)
            self.assertTrue(finders.find(image), source)
            self.assertTrue(prompt, source)
            self.assertEqual(answer, correct.letter, source)
            self.assertEqual(digest, catalogue.reading_card_digest(
                question.passage_fr, question.prompt_fr, correct.text_fr,
            ), key)
            if source == key:
                current.add(key)
            else:
                previous[source] = key
        self.assertEqual(current, set(questions))
        renumbered = {13: 104, 18: 102, 28: 103, 37: 101, 41: 28, 42: 13, 43: 37, 44: 18}
        self.assertEqual(previous, {
            f"ce:ce-test-{old}:q{number:02d}": f"ce:ce-test-{new}:q{number:02d}"
            for old, new in renumbered.items() for number in range(1, 40)
        })

    def test_reading_notebook_keeps_bilingual_paragraphs_and_original_numbers_without_audio(self):
        overview, section = READING_NOTEBOOK.split("\n\n", 1)
        clue = overview.splitlines()[-1]
        source = "\n\n".join((overview + "\n" + clue.replace("39", "38"), section, section.replace("39", "38")))
        test = reading_test(source, count=2)
        self.assertEqual([q.number for q in test.questions], [38, 39])
        question = test.questions[-1]
        self.assertEqual(question.content_key, "ce:ce-test-1:q39")
        self.assertEqual(question.passage_fr, "Avis aux lecteurs.\n\nDès mardi, la bibliothèque ouvrira à midi.")
        self.assertEqual(question.prompt_en, "When do the hours change?")
        self.assertEqual(question.listening, {})
        self.assertEqual(question.reading["topic"], "Library hours")
        self.assertEqual(question.reading["layout"], "notice")
        self.assertEqual(question.reading["evidence"], [
            ["Avis aux lecteurs.\n\n", False], ["Dès mardi", True], [", la bibliothèque ouvrira à midi.", False],
        ])
        self.assertTrue(question.choices[1].is_correct)
        self.assertEqual(question.correct_explanation, "*Dès mardi* means starting Tuesday.")

    def test_reading_notebook_requires_matching_clues_and_complete_bilingual_questions(self):
        for old, new, error in (
            ("| 39 ·", "| 38 ·", "numbered clues"),
            ('data-layout="notice"', "", "reading layout"),
            ('data-layout="notice"', 'data-layout="unknown"', "reading layout"),
            ("==Dès mardi==", "Dès mardi", "evidence markers"),
            ("==Dès mardi==", "==Dès mardi", "evidence markers"),
            ("==Dès mardi==", "== ==Dès mardi", "evidence markers"),
            ('data-layout="notice"', 'data-layout="notice" data-evidence="unsupported"', "unsupported answer"),
            ("**Question 39.** When", "**Question 38.** When", "numbered prompt"),
            ("| D |", "| C |", "A–D"),
            ("**D.**", "**C.**", "four explanations"),
            ("**Answer: B**", "", "one answer"),
            ("### Reading strategies", "### Listening strategies", "incomplete notebook"),
        ):
            with self.subTest(old=old), self.assertRaisesRegex(ValueError, error):
                reading_test(READING_NOTEBOOK.replace(old, new))
        with self.assertRaisesRegex(ValueError, "needs 39 questions"):
            reading_test(count=39)

    def test_oral_audio_text_has_no_english_placeholders(self):
        english_markers = (
            "choose the reply",
            "choose the appropriate reply",
            "match the image",
            "response to the",
            "identify the appropriate statement",
            "describe the weather shown",
            "choose what follows logically",
            "image matching --",
        )

        for test in content.load_comprehension_tests():
            if test.mode != "orale":
                continue
            for question in test.questions:
                spoken_text = (
                    f"{question.passage_fr} {question.prompt_fr}".casefold()
                )
                with self.subTest(test=test.slug, question=question.number):
                    self.assertFalse(
                        any(marker in spoken_text for marker in english_markers)
                    )

    def test_listening_notebook_preserves_turns_and_separates_narration(self):
        notebooks = {t.slug: t.questions for t in content.load_comprehension_tests() if t.mode == "orale"}
        for slug, key in (
            ("co-test-1", "CAACAAACDBBCBCDCBCBCDCCCBCDACCBDACABACA"),
            ("co-test-2", "DDAAADACBDAADAADACCBCCADDCCDACBDBCBDACD"),
            ("co-test-3", "BCBCDAABBBABCCDCDAACCDDCCADACABCBDACCCD"),
            ("co-test-4", "ABDDDAADBCCABACDDDCAAAACDCBBBABCAAAACCB"),
            ("co-test-5", "ADADADCBDDDBDBABBABBAABDAAACADCCABCCAAC"),
            ("co-test-6", "BCACCDBACBDADBCDCBAACBDDDDDCADBBBBABABD"),
            ("co-test-7", "BABBBCCBDAAACAAACCDACCBDCACCBABDDDDDCAD"),
            ("co-test-8", "DCACDCDBCCCADDADBBACCCDDBDBBDBBDBDCDAAA"),
            ("co-test-9", "ACBBAABBDCCBAABBCCBDDAACABCBDADCBACDBDA"),
            ("co-test-10", "CAAACBBCBCDCCDDCABBBCCCCADAABCCCBAADBAA"),
            ("co-test-11", "CACAACCCDACDABCBACDACBDCBBBAAAAAABCDABC"),
            ("co-test-12", "DBBACAAAABBDABCACABBDADADACDCDBDAADBCAB"),
            ("co-test-13", "DCBAABBCCCAAABDDAAADAABCCBDACDBDBACCBAA"),
            ("co-test-14", "DBACACBCDDCAADCAADDACBAABDDBDABCCBCBCBA"),
            ("co-test-15", "BDCACCCBCBDCBDDACCACDABCADABDCBBDDBABAD"),
            ("co-test-16", "CDDCBABADBCBDBCBDCAAACBACADACACABDCBBBC"),
            ("co-test-17", "DBACBCCDCACCBAACBCCACABCCACACABBDBABAAC"),
            ("co-test-18", "CDAAABAAACCBDDDDCDCDCADCABDACDCDCCBBBBD"),
            ("co-test-19", "CDDBDCAABDCDBBDACDCCCDCAADAACBABCBADDBA"),
            ("co-test-20", "CACAABACCDACADCDCCDACCCAADDADDDADACBDAA"),
            ("co-test-21", "CACABACBDAACDDBDACACABDDCBCCAAAAABAACAD"),
            ("co-test-22", "ADBADDBCDADCACCCABACDCABAACBADDDBABDBAA"),
            ("co-test-23", "BACBBBBDADCDDBBCCADBBCDBCDDDADBDABAAABC"),
            ("co-test-24", "BBCDCCBACCBDDBCADDABCCCBDDACDCBDADADAAD"),
            ("co-test-25", "BCBBADCBACDAADCCBBDBACABCCBAAADADCABAAA"),
            ("co-test-26", "DCCBAAAACDBDBADADCCCDBABBCBAAABCCDDDBDA"),
            ("co-test-27", "BABCCBDBBBAADCAADCBADBBCABCABCDDADABAAA"),
            ("co-test-28", "BBACDAADDABCCCDDACCDDCCBBDBBADBACAADABA"),
            ("co-test-29", "ADBADDBCDAABADDDABCAACBDAACCADDDDCAABAA"),
            ("co-test-30", "CADCDACBDAAAABDBABCADADDBABBBABADCCACBA"),
            ("co-test-31", "AAABABACABCACBCBADCDCBCBBDABDCBDACCABAD"),
            ("co-test-32", "BAAADCACBCBAADCCDBDADDDBAAAACBABDDDDCAC"),
            ("co-test-33", "DCCACCCBAADABADADCAABCABCACDDBAACBDAABD"),
            ("co-test-34", "BBCCBBABCDCDBDBAACDBAACBCABDAADBADBBAAC"),
            ("co-test-35", "CAAADDBDACCBDDDCABAACABDBCCCDCCBAABADBA"),
            ("co-test-36", "BACCAADBADCBABCBABBDBBCCDAACBAADDDCADDA"),
            ("co-test-37", "BCBDBBAABACADACACCDDCCCBABDAADDBACABAAD"),
            ("co-test-38", "CCBACABBCBCDBBBADACACCACDACABCCCBAADBAA"),
            ("co-test-39", "BDCCBAAABBAABAABDCACACBACACDAAACCDDCABD"),
            ("co-test-40", "ABADBACBADCBCCDADACDACBDCBBDDACABDACDDA"),
            ("co-test-101", "ADCCDABBBAAADAADACCBCCBDBBCABACCDDACCCC"),
            ("co-test-102", "AADDDABCBBAAABDABBABACADDCCDACBAADABACC"),
            ("co-test-103", "BDACCAADBCCCCBDCADBBACBDAACCADDDDCBDCAD"),
        ):
            self.assertEqual("".join(c.letter for q in notebooks[slug] for c in q.choices if c.is_correct), key)
            for question in notebooks[slug]:
                with self.subTest(test=slug, number=question.number):
                    self.assertEqual(bool(question.prompt_en), bool(question.prompt_fr))
                    self.assertEqual(bool(question.passage_en), bool(question.passage_fr))
                    self.assertTrue(all(c.rationale and c.text_en for c in question.choices))
                    self.assertNotRegex(question.passage_fr, r"\*|Note de transcription|Après la question|Question \d+")
                    self.assertTrue(question.listening["strategies"])
                    self.assertTrue(question.listening["vocabulary"])
                    self.assertTrue(question.listening["clues"])
                    self.assertTrue(question.listening["topic"])
                    self.assertNotIn("notes_fr", question.listening)
                    self.assertNotIn("notes_en", question.listening)
                    self.assertNotRegex(
                        f"{question.passage_en} {question.prompt_en}",
                        r"Transcript note|After the question|On-screen instruction|"
                        r"Additional words shown|wording here is unclear|screenshot",
                    )
        questions = {q.number: q for q in notebooks["co-test-1"]}
        self.assertEqual(
            [turn["speaker"] for turn in questions[23].listening["turns"]],
            ["Reportage", "Question", "Réponse"],
        )
        self.assertIn("Ce sont deux pères, deux mères ?", questions[23].passage_fr)
        self.assertNotIn("Jacques :", questions[29].passage_fr)
        self.assertNotIn("Merci.", questions[30].prompt_fr)
        self.assertIn("Quelle a été votre réaction ?", questions[31].passage_fr)
        self.assertEqual(
            [q.number for q in questions.values() if q.listening.get("spoken_choices")],
            list(range(1, 10)),
        )
        self.assertEqual([q.number for q in questions.values() if q.listening.get("image")], [1])
        self.assertEqual(questions[1].passage_fr, "")
        self.assertEqual(questions[1].prompt_fr, "Regardez l'image 1.")

        second = notebooks["co-test-2"]
        self.assertEqual([q.number for q in second if q.listening.get("image")], [1, 2, 3])
        self.assertEqual([q.number for q in second if not q.prompt_fr], [2, 3])
        self.assertEqual([q.number for q in second if not q.passage_fr], [1, 2, 3, 4, 5, 6, 8])
        self.assertEqual([q.number for q in second if q.listening.get("spoken_choices")], [1, 2, 3, 4, 5, 6, 8])

        third = notebooks["co-test-3"]
        self.assertEqual([q.number for q in third if q.listening.get("image")], [1, 2, 5])
        self.assertEqual([q.number for q in third if not q.prompt_fr], [1, 2])
        self.assertEqual([q.number for q in third if q.listening.get("spoken_choices")], list(range(1, 10)))

        fourth = notebooks["co-test-4"]
        self.assertEqual([q.number for q in fourth if q.listening.get("image")], [1])
        self.assertEqual([q.number for q in fourth if q.listening.get("spoken_choices")], list(range(1, 9)))
        self.assertEqual([q.number for q in fourth[:8] if q.passage_fr], [4, 6])

        fifth = notebooks["co-test-5"]
        self.assertEqual([q.number for q in fifth if q.listening.get("image")], [1, 2, 3, 4])
        self.assertEqual([q.number for q in fifth if q.listening.get("spoken_choices")], list(range(1, 7)))
        self.assertEqual([q.number for q in fifth if not q.passage_fr], list(range(1, 7)))

        sixth = notebooks["co-test-6"]
        self.assertEqual([q.number for q in sixth if q.listening.get("image")], [1, 2, 3])
        self.assertEqual([q.number for q in sixth if q.listening.get("spoken_choices")], list(range(1, 9)))
        self.assertEqual([q.number for q in sixth if not q.passage_fr], list(range(1, 9)))
        self.assertEqual(third[34].choices[0].text_fr, sixth[34].choices[0].text_fr)
        self.assertIn("sensibiliser la population", third[34].choices[0].text_fr)
        self.assertEqual(
            [(q.number, q.listening["topic"]) for q in sixth if q.number in (36, 37)],
            [(36, "Drinking water in a village"), (37, "Vlad’s way of life")],
        )

        seventh = notebooks["co-test-7"]
        self.assertEqual([q.number for q in seventh if q.listening.get("image")], [1])
        self.assertEqual([q.number for q in seventh if q.listening.get("spoken_choices")], list(range(1, 8)))
        self.assertEqual([q.number for q in seventh[:7] if q.passage_fr], [4, 5])

        eighth = notebooks["co-test-8"]
        self.assertEqual([q.number for q in eighth if q.listening.get("image")], [1, 2, 3])
        self.assertEqual([q.number for q in eighth if q.listening.get("spoken_choices")], list(range(1, 9)))
        self.assertEqual([q.number for q in eighth if not q.passage_fr], list(range(1, 9)))
        self.assertIn("cette chanteuse", eighth[18].prompt_fr)
        self.assertIn("Marie à Benjamin", eighth[19].prompt_fr)
        self.assertEqual(eighth[22].prompt_fr, second[23].prompt_fr)
        self.assertIn("Je regrette qu’il n’y ait pas plus de lieux", eighth[37].passage_fr)

        ninth = notebooks["co-test-9"]
        self.assertEqual([q.number for q in ninth if q.listening.get("image")], [1, 2])
        self.assertEqual([q.number for q in ninth if q.listening.get("spoken_choices")], list(range(1, 11)))
        self.assertEqual([q.number for q in ninth if not q.passage_fr], list(range(1, 10)))
        self.assertEqual([q.number for q in ninth if "devenir pêcheur" in q.prompt_fr], [12, 19])

        tenth = notebooks["co-test-10"]
        self.assertEqual([q.number for q in tenth if q.listening.get("image")], [1, 2, 3, 4])
        self.assertEqual([q.number for q in tenth if q.listening.get("spoken_choices")], list(range(1, 11)))
        self.assertEqual([q.number for q in tenth[:10] if q.passage_fr], [7, 10])
        self.assertEqual([q.number for q in tenth if "convoqué dans son bureau" in q.passage_fr], [26])
        self.assertIn("Jean", tenth[33].prompt_fr)
        self.assertIn("piment d’Espelette", tenth[34].prompt_fr)

        eleventh = notebooks["co-test-11"]
        self.assertEqual([q.number for q in eleventh if q.listening.get("image")], [1])
        self.assertEqual(eleventh[0].listening["image"], sixth[1].listening["image"])
        self.assertEqual(eleventh[0].prompt_fr, "Regardez l’image 1.")
        self.assertEqual(eleventh[0].prompt_en, "Look at picture 1.")
        self.assertEqual([q.number for q in eleventh if q.listening.get("spoken_choices")], list(range(1, 10)))
        self.assertEqual([q.number for q in eleventh[:9] if q.passage_fr], [5])
        self.assertIn("à Séville", eleventh[11].passage_fr)
        self.assertIn("jouer au volley", eleventh[20].prompt_fr)
        self.assertEqual(eleventh[31].prompt_fr, ninth[34].prompt_fr)
        self.assertEqual(eleventh[31].choices[0].text_fr, "Elle peut rompre les branches.")
        self.assertIn("reportage photo", eleventh[34].prompt_fr)

        twelfth = notebooks["co-test-12"]
        self.assertEqual([q.number for q in twelfth if q.listening.get("image")], [1, 2])
        self.assertEqual([q.number for q in twelfth if q.listening.get("spoken_choices")], list(range(1, 11)))
        self.assertEqual([q.number for q in twelfth[:10] if q.passage_fr], [5])
        self.assertEqual(twelfth[14].prompt_fr, third[13].prompt_fr)
        self.assertIn("exposition Matisse", twelfth[14].passage_fr)
        self.assertIn("réduit les discriminations", twelfth[36].passage_fr)
        self.assertEqual(twelfth[36].choices[2].text_fr, "Une plus grande équité entre les candidats.")

        thirteenth = notebooks["co-test-13"]
        self.assertEqual(
            [q.listening["image"] for q in thirteenth if q.listening.get("image")],
            [second[0].listening["image"], sixth[1].listening["image"]],
        )
        self.assertEqual([q.number for q in thirteenth if q.listening.get("spoken_choices")], list(range(1, 8)))
        self.assertEqual([q.number for q in thirteenth[:7] if q.passage_fr], [5])
        self.assertIn("la forme des branches", thirteenth[24].passage_fr)
        self.assertEqual(thirteenth[24].choices[2].text_fr, "Une paire de lunettes.")
        self.assertEqual(thirteenth[25].prompt_fr, eleventh[25].prompt_fr)
        self.assertIn("Fermont", thirteenth[37].passage_fr)
        self.assertEqual(thirteenth[37].prompt_fr, fifth[37].prompt_fr)
        self.assertIn("supermarchés", thirteenth[38].prompt_fr)

        fourteenth = notebooks["co-test-14"]
        self.assertEqual([q.number for q in fourteenth if q.listening.get("image")], [1])
        self.assertEqual([q.number for q in fourteenth if q.listening.get("spoken_choices")], list(range(1, 8)))
        self.assertEqual([q.number for q in fourteenth if not q.passage_fr], list(range(1, 8)))
        self.assertIn("le premier interlocuteur", fourteenth[17].prompt_fr)
        self.assertIn("un lien de confiance", fourteenth[34].passage_fr)
        self.assertEqual(fourteenth[36].prompt_fr, third[36].prompt_fr)
        self.assertIn("bottines", fourteenth[36].passage_fr)
        self.assertEqual(fourteenth[38].prompt_fr, eighth[37].prompt_fr)

        fifteenth = notebooks["co-test-15"]
        self.assertEqual([q.number for q in fifteenth if q.listening.get("image")], [1, 2, 3, 4, 5])
        self.assertEqual(fifteenth[2].listening["image"], third[1].listening["image"])
        self.assertEqual([q.number for q in fifteenth if not q.prompt_fr], [3, 4, 5])
        self.assertEqual([q.number for q in fifteenth if q.listening.get("spoken_choices")], list(range(1, 9)))
        self.assertEqual([q.number for q in fifteenth[:8] if q.passage_fr], [1, 8])
        self.assertEqual(fifteenth[11].prompt_fr, fifth[11].prompt_fr)
        self.assertEqual(fifteenth[11].choices[2].text_fr, "Les cours ont lieu en journée.")
        self.assertIn("Quelle a été votre réaction ?", fifteenth[30].passage_fr)

        sixteenth = notebooks["co-test-16"]
        self.assertEqual([q.number for q in sixteenth if q.listening.get("image")], [1, 2])
        self.assertEqual([q.number for q in sixteenth if q.listening.get("spoken_choices")], list(range(1, 10)))
        self.assertEqual([q.number for q in sixteenth[:9] if q.passage_fr], [5])
        self.assertEqual(sixteenth[3].choices[1].text_fr, "Oui, je préfère prendre le train.")
        self.assertEqual(tenth[4].choices[1].text_fr, sixteenth[3].choices[1].text_fr)
        self.assertEqual(third[5].choices[3].text_fr, sixteenth[5].choices[3].text_fr)
        self.assertIn("le petit Romain", sixteenth[28].passage_fr)
        self.assertEqual(sixteenth[37].prompt_fr, twelfth[38].prompt_fr)
        self.assertEqual(sixteenth[38].passage_fr, eleventh[38].passage_fr)

        seventeenth = notebooks["co-test-17"]
        self.assertEqual([q.number for q in seventeenth if q.listening.get("image")], [1, 2])
        self.assertEqual([q.number for q in seventeenth if not q.prompt_fr], [1, 2])
        self.assertEqual([q.number for q in seventeenth if q.listening.get("spoken_choices")], list(range(1, 9)))
        self.assertEqual([q.number for q in seventeenth[:8] if q.passage_fr], [5, 7, 8])
        self.assertIn("en taille 42", seventeenth[2].prompt_fr)
        self.assertEqual(seventeenth[2].choices[0].text_fr, "Oui, je vais la chercher.")
        self.assertIn("quarante-deux euros", seventeenth[2].choices[3].text_fr)
        self.assertEqual(seventeenth[10].prompt_fr, sixth[10].prompt_fr)
        self.assertEqual(seventeenth[10].choices[2].text_fr, "Se connecter sur le site Internet.")
        for question in (seventh[25], ninth[24], seventeenth[25]):
            self.assertIn("Ça se fait en quelques jours.", question.passage_fr)

        eighteenth = notebooks["co-test-18"]
        self.assertEqual([q.number for q in eighteenth if q.listening.get("image")], [1, 2, 3, 4])
        self.assertNotEqual(eighteenth[1].listening["image"], fifteenth[1].listening["image"])
        self.assertEqual([q.number for q in eighteenth if not q.prompt_fr], [1, 3])
        self.assertEqual([q.number for q in eighteenth if q.listening.get("spoken_choices")], list(range(1, 11)))
        self.assertEqual([q.number for q in eighteenth[:10] if q.passage_fr], [10])
        self.assertEqual(eighteenth[10].prompt_fr, fifth[10].prompt_fr)
        self.assertEqual(eighteenth[10].choices[2].text_fr, "Elle a réalisé un projet artistique.")
        self.assertEqual(eighteenth[12].choices[0].text_fr, "De leur voyage en Angleterre.")
        for question in (eleventh[23], eighteenth[23]):
            self.assertIn("geler à attendre le poisson sans bouger", question.passage_fr)
        self.assertEqual(eighteenth[36].choices[1].text_fr, thirteenth[36].choices[1].text_fr)
        self.assertEqual(eighteenth[37].passage_fr, eleventh[37].passage_fr)
        self.assertEqual([c.text_fr for c in eighteenth[37].choices], [c.text_fr for c in eleventh[37].choices])

        nineteenth = notebooks["co-test-19"]
        self.assertEqual([q.number for q in nineteenth if q.listening.get("image")], [1])
        self.assertEqual(nineteenth[0].listening["image"], sixteenth[0].listening["image"])
        self.assertEqual([q.number for q in nineteenth if not q.prompt_fr], [1])
        self.assertEqual([q.number for q in nineteenth if q.listening.get("spoken_choices")], list(range(1, 9)))
        self.assertEqual([q.number for q in nineteenth[:8] if q.passage_fr], [4])
        self.assertEqual([c.text_fr for c in nineteenth[8].choices], [c.text_fr for c in fourth[8].choices])
        self.assertIn("il manque la photocopie de votre passeport", nineteenth[8].passage_fr)
        self.assertIn("en Asie", eighteenth[17].passage_fr)
        self.assertIn("en Inde", nineteenth[17].passage_fr)
        self.assertEqual(eighteenth[17].choices[1].text_fr, nineteenth[17].choices[1].text_fr)
        self.assertEqual(nineteenth[25].prompt_fr, eighth[25].prompt_fr)
        self.assertEqual(nineteenth[38].prompt_fr, fourteenth[38].prompt_fr)

        twentieth = notebooks["co-test-20"]
        self.assertEqual([q.number for q in twentieth if q.listening.get("image")], [1])
        self.assertEqual(twentieth[0].listening["image"], questions[1].listening["image"])
        self.assertEqual(twentieth[0].prompt_fr, "Regardez l’image, puis choisissez la bonne réponse.")
        self.assertEqual([q.number for q in twentieth if q.listening.get("spoken_choices")], list(range(1, 7)))
        self.assertEqual([q.number for q in twentieth[:6] if q.passage_fr], [3])
        self.assertIn("La directrice veut me parler", twentieth[16].passage_fr)
        self.assertEqual(twentieth[16].choices[2].text_fr, "Pour lui dire qu’elle est retenue au bureau.")
        self.assertEqual(twentieth[17].prompt_fr, "Que propose Martin à Laurence ?")
        self.assertEqual(twentieth[29].prompt_fr, eighth[28].prompt_fr)
        self.assertEqual(twentieth[35].prompt_fr, twelfth[35].prompt_fr)
        self.assertIn("un poison", twentieth[35].passage_fr)

        twenty_first = notebooks["co-test-21"]
        self.assertEqual([q.number for q in twenty_first if q.listening.get("image")], [1])
        self.assertEqual([q.number for q in twenty_first if q.listening.get("spoken_choices")], list(range(1, 8)))
        self.assertEqual([q.number for q in twenty_first[:7] if q.passage_fr], [3, 5])
        self.assertEqual(twenty_first[11].prompt_fr, twentieth[11].prompt_fr)
        self.assertIn("Seychelles", twenty_first[12].passage_fr)
        self.assertEqual(twenty_first[15].choices[1].text_fr, thirteenth[14].choices[1].text_fr)
        self.assertEqual(twenty_first[22].prompt_fr, sixth[23].prompt_fr)
        for question in (sixth[23], twenty_first[22]):
            self.assertIn("véhicules sans conducteur étaient à essayer", question.passage_fr)
        for question in (twelfth[33], twenty_first[34]):
            self.assertIn("il y a dix ans, avec ma femme", question.passage_fr)
        self.assertEqual(twenty_first[36].choices[2].text_fr, twelfth[36].choices[2].text_fr)
        self.assertEqual(twenty_first[38].prompt_fr, fifteenth[38].prompt_fr)

        twenty_second = notebooks["co-test-22"]
        self.assertEqual([q.number for q in twenty_second if q.listening.get("image")], [1, 2])
        self.assertEqual([q.number for q in twenty_second if not q.prompt_fr], [1])
        self.assertEqual([q.number for q in twenty_second if q.listening.get("spoken_choices")], list(range(1, 10)))
        self.assertEqual([q.number for q in twenty_second[:9] if q.passage_fr], [1, 3])
        self.assertIn("train numéro 8791", twenty_second[14].passage_fr)
        self.assertEqual(twenty_second[25].passage_fr, nineteenth[26].passage_fr)
        self.assertIn("Il ne faut pas se louper", twenty_second[26].passage_fr)
        self.assertEqual(twenty_second[27].passage_fr, nineteenth[29].passage_fr)
        self.assertEqual(twenty_second[33].passage_fr, twenty_first[34].passage_fr)

        twenty_third = notebooks["co-test-23"]
        self.assertEqual([q.number for q in twenty_third if q.listening.get("image")], [1, 2])
        self.assertEqual(twenty_third[0].listening["image"], fifteenth[0].listening["image"])
        self.assertEqual(twenty_third[0].choices[3].text_fr, "Tu joues bien au piano.")
        self.assertEqual([q.number for q in twenty_third if not q.prompt_fr], [2])
        self.assertEqual([q.number for q in twenty_third if q.listening.get("spoken_choices")], list(range(1, 10)))
        self.assertEqual([q.number for q in twenty_third[:9] if q.passage_fr], [3, 5, 6, 8])
        self.assertIn("échanger ce pull", twenty_third[6].prompt_fr)
        self.assertIn("Monsieur Duguay", twenty_third[22].prompt_fr)
        self.assertIn("la famille du futur", twenty_third[30].prompt_fr)
        self.assertIn("abaisse la tension", twenty_third[38].passage_fr)

        twenty_fourth = notebooks["co-test-24"]
        self.assertEqual([q.number for q in twenty_fourth if q.listening.get("image")], [1, 2, 3, 4])
        self.assertEqual([q.number for q in twenty_fourth if q.listening.get("spoken_choices")], list(range(1, 9)))
        self.assertEqual([q.number for q in twenty_fourth[:8] if q.passage_fr], [5])
        self.assertEqual(twenty_fourth[12].choices[1].text_fr, "La durée du voyage.")
        self.assertEqual(twenty_fourth[13].prompt_fr, twenty_third[13].prompt_fr)
        self.assertIn("Pascaloun", twenty_fourth[16].prompt_fr)
        self.assertEqual(twenty_fourth[17].prompt_fr, fourteenth[17].prompt_fr)
        self.assertIn("météorologiques", twenty_fourth[20].choices[2].text_fr)
        self.assertIn("l’enseignement de la presse à l’école", twenty_fourth[31].passage_fr)

        twenty_fifth = notebooks["co-test-25"]
        self.assertEqual([q.number for q in twenty_fifth if q.listening.get("image")], [1])
        self.assertEqual([q.number for q in twenty_fifth if q.listening.get("spoken_choices")], list(range(1, 11)))
        self.assertEqual([q.number for q in twenty_fifth[:10] if q.passage_fr], [1, 2, 4, 6, 8, 10])
        self.assertIn("On s’en va ?", twenty_fifth[4].prompt_fr)
        self.assertEqual(fourteenth[4].choices[3].text_fr, twenty_fifth[4].choices[3].text_fr)
        self.assertIn("nos promenades guidées", twenty_fifth[17].listening["turns"][1]["text"])
        self.assertEqual(twenty_fifth[17].choices[1].text_fr, "Elle propose des visites guidées.")
        for question in (fourteenth[19], twenty_fifth[20]):
            self.assertIn("La neige a interrompu le trafic", question.passage_fr)
        for question in (fifth[22], twenty_fourth[23], twenty_fifth[23]):
            self.assertIn("je suis ce que je porte", question.passage_fr)

        twenty_sixth = notebooks["co-test-26"]
        self.assertEqual([q.number for q in twenty_sixth if q.listening.get("image")], [1, 2])
        self.assertEqual(twenty_sixth[1].listening["image"], eighth[1].listening["image"])
        self.assertEqual([q.number for q in twenty_sixth if q.listening.get("spoken_choices")], list(range(1, 8)))
        self.assertEqual([q.number for q in twenty_sixth if not q.prompt_fr], [1])
        self.assertEqual(twenty_sixth[8].prompt_fr, fourth[8].prompt_fr)
        self.assertEqual(twenty_sixth[8].choices[2].text_fr, "Suivre des cours à l’université.")
        self.assertIn("premières années d’école", twenty_sixth[21].choices[1].text_fr)
        self.assertIn("adopted", twenty_sixth[21].correct_explanation)
        self.assertIn("en automne", twenty_sixth[22].choices[1].text_fr)

        twenty_seventh = notebooks["co-test-27"]
        self.assertEqual([q.number for q in twenty_seventh if q.listening.get("image")], [1, 2, 3, 4])
        self.assertEqual(twenty_seventh[0].listening["image"], fifteenth[0].listening["image"])
        self.assertEqual(twenty_seventh[3].listening["image"], ninth[1].listening["image"])
        self.assertEqual([q.number for q in twenty_seventh if q.listening.get("spoken_choices")], list(range(1, 10)))
        self.assertEqual([q.number for q in twenty_seventh if not q.prompt_fr], [4])
        self.assertEqual(twenty_seventh[12].choices[1].text_fr, "La durée du voyage.")
        self.assertEqual(twenty_seventh[19].choices[0].text_fr, "Il fait plus beau qu’hier.")
        for question in (questions[32], twenty_seventh[31]):
            self.assertIn("ont accès à l", question.passage_fr)
            self.assertIn("les femmes gagnent de l", question.passage_fr)
        self.assertIn("safety rules still apply", twenty_seventh[36].correct_explanation)

        twenty_eighth = notebooks["co-test-28"]
        self.assertEqual([q.number for q in twenty_eighth if q.listening.get("image")], [1, 2, 3])
        self.assertEqual(twenty_eighth[2].listening["image"], sixth[2].listening["image"])
        self.assertEqual([q.number for q in twenty_eighth if q.listening.get("spoken_choices")], list(range(1, 10)))
        self.assertIn("baigneurs", twenty_eighth[13].prompt_fr)
        self.assertEqual(twenty_eighth[14].passage_fr, twenty_seventh[12].passage_fr)
        self.assertEqual(twenty_eighth[19].choices[3].text_fr, "Leurs financements sont fragilisés.")
        for question in (twenty_third[21], twenty_eighth[21]):
            self.assertIn("en s’en allant à l’aréna", question.passage_fr)
            self.assertIn("plus de devoirs", question.passage_fr)
        for question in (fourteenth[27], twenty_eighth[27]):
            self.assertIn("De Rochebelle", question.passage_fr)

        twenty_ninth = notebooks["co-test-29"]
        self.assertEqual([q.number for q in twenty_ninth if q.listening.get("image")], [1, 2])
        self.assertNotEqual(twenty_ninth[0].listening["image"], twenty_second[0].listening["image"])
        self.assertEqual([q.number for q in twenty_ninth if q.listening.get("spoken_choices")], list(range(1, 11)))
        self.assertEqual([q.number for q in twenty_ninth[:10] if q.passage_fr], [1, 3, 7])
        self.assertIn("Sainte-Novie", twenty_ninth[12].prompt_fr)
        self.assertEqual(twenty_ninth[12].choices[0].text_fr, "Dans la poubelle.")
        self.assertIn("On aurait pu faire ça chez nous", twenty_ninth[21].passage_fr)
        for question in (twenty_seventh[38], twenty_ninth[38]):
            self.assertIn("à aucun moment notre cerveau n’entre", question.passage_fr)

        thirtieth = notebooks["co-test-30"]
        self.assertEqual([q.number for q in thirtieth if q.listening.get("image")], [1, 2])
        self.assertEqual(thirtieth[0].listening["image"], eighteenth[0].listening["image"])
        self.assertIn("téléphone", thirtieth[1].listening["image_alt"])
        self.assertEqual([q.number for q in thirtieth if q.listening.get("spoken_choices")], list(range(1, 7)))
        self.assertEqual([q.number for q in thirtieth[:6] if q.passage_fr], [1, 6])
        self.assertIn("en autonomie", thirtieth[21].choices[1].text_fr)
        self.assertEqual(thirtieth[31].prompt_fr, fifth[32].prompt_fr)
        self.assertIn("il doit la changer", thirtieth[31].passage_fr)
        self.assertIn("meilleur avant", thirtieth[35].passage_fr)
        self.assertEqual(thirtieth[35].choices[0].text_fr, "Les acheteurs.")

        thirty_first = notebooks["co-test-31"]
        self.assertEqual([q.number for q in thirty_first if q.listening.get("image")], [1, 2, 3, 4])
        self.assertEqual(thirty_first[1].listening["image"], twenty_third[1].listening["image"])
        self.assertEqual([q.number for q in thirty_first if not q.prompt_fr], [1, 2, 3, 4])
        self.assertEqual([q.number for q in thirty_first if q.listening.get("spoken_choices")], list(range(1, 10)))
        self.assertEqual([q.number for q in thirty_first[:9] if q.passage_fr], [9])
        for question in (eighth[24], thirty_first[24]):
            self.assertIn("intéressé par votre formation en vente", question.passage_fr)
            self.assertIn("notre formation s’adresse", question.passage_fr)
        self.assertIn("ont accès à l’argent", thirty_first[31].passage_fr)
        self.assertNotIn("Selon cette intervenante", thirty_first[31].passage_fr)

        thirty_second = notebooks["co-test-32"]
        self.assertFalse(any(q.listening.get("image") for q in thirty_second))
        self.assertEqual([q.number for q in thirty_second if q.listening.get("spoken_choices")], list(range(1, 11)))
        self.assertFalse(any(q.passage_fr for q in thirty_second[:10]))
        self.assertEqual(thirty_second[25].prompt_fr, thirtieth[25].prompt_fr)
        self.assertIn("Ils étaient commerçants", thirty_second[25].passage_fr)
        self.assertIn("Il était commerçant", thirtieth[25].passage_fr)
        for question in (seventeenth[27], thirty_second[27]):
            self.assertIn("à l’heure normale", question.passage_fr)

        thirty_third = notebooks["co-test-33"]
        self.assertEqual([q.number for q in thirty_third if q.listening.get("image")], [1, 2, 3, 4, 5])
        self.assertEqual(thirty_third[2].listening["image"], ninth[1].listening["image"])
        for index in (3, 4):
            self.assertEqual(thirty_third[index].listening["image"], fifteenth[index].listening["image"])
        self.assertEqual([q.number for q in thirty_third if not q.prompt_fr], [1, 2, 3, 4, 5])
        self.assertEqual([q.number for q in thirty_third if q.listening.get("spoken_choices")], list(range(1, 11)))
        self.assertEqual(thirty_third[19].choices[0].text_fr, twenty_seventh[19].choices[0].text_fr)
        self.assertEqual(thirty_third[24].prompt_fr, twenty_seventh[23].prompt_fr)
        self.assertIn("la victoire de Waterloo", thirty_third[24].passage_fr)

        thirty_fourth = notebooks["co-test-34"]
        self.assertEqual([q.number for q in thirty_fourth if q.listening.get("image")], [1, 2])
        self.assertEqual(thirty_fourth[0].listening["image"], sixth[0].listening["image"])
        self.assertEqual([q.number for q in thirty_fourth if not q.prompt_fr], [1, 2])
        self.assertEqual([q.number for q in thirty_fourth if q.listening.get("spoken_choices")], list(range(1, 8)))
        for question in (questions[22], thirty_fourth[22]):
            self.assertIn("impasse Florimont", question.passage_fr)
            self.assertIn("Georges Brassens", question.prompt_fr)
        for question in (questions[24], thirty_fourth[24]):
            self.assertIn("Les Vaillancourt", question.passage_fr)
        for question in (twenty_third[33], thirty_fourth[34]):
            self.assertIn("Philippe Even", question.passage_fr)
            self.assertIn("elle invente des maladies", question.passage_fr)
        for question in (twenty_third[36], thirty_fourth[36]):
            self.assertIn("Thomas Lepeltier", question.prompt_fr)

        thirty_fifth = notebooks["co-test-35"]
        self.assertEqual([q.number for q in thirty_fifth if q.listening.get("image")], list(range(1, 9)))
        self.assertEqual(thirty_fifth[0].listening["image"], questions[1].listening["image"])
        self.assertEqual(thirty_fifth[1].listening["image"], thirty_first[0].listening["image"])
        self.assertEqual([q.number for q in thirty_fifth if not q.prompt_fr], [1, 2])
        self.assertEqual([q.number for q in thirty_fifth if q.listening.get("spoken_choices")], list(range(1, 12)))
        for question in (questions[16], thirty_fifth[15]):
            self.assertIn("aient pas de jeu libre", question.passage_fr)
        self.assertIn("je signe lundi prochain mon contrat définitif", thirty_fifth[17].listening["turns"][3]["text"])
        self.assertEqual(thirty_fifth[36].prompt_fr, fifteenth[38].prompt_fr)
        self.assertTrue(thirty_fifth[36].passage_fr.endswith("la qualité de service dans ces quartiers ?"))
        for question in (twenty_second[37], thirty_fifth[38]):
            self.assertIn("l’expression de Victor Hugo", question.passage_fr)

        thirty_sixth = notebooks["co-test-36"]
        self.assertEqual([q.number for q in thirty_sixth if q.listening.get("image")], [1, 2])
        self.assertEqual(thirty_sixth[0].listening["image"], sixth[0].listening["image"])
        self.assertEqual(thirty_sixth[1].listening["image"], eighteenth[3].listening["image"])
        self.assertEqual([q.number for q in thirty_sixth if not q.prompt_fr], [1, 2])
        self.assertEqual([q.number for q in thirty_sixth if q.listening.get("spoken_choices")], list(range(1, 10)))
        for question in (twenty_seventh[13], thirty_sixth[14]):
            self.assertIn("met bien les toiles en valeur", question.passage_fr)
        self.assertIn("Biographie de la faim", thirty_sixth[35].passage_fr)
        self.assertIn("la faim des livres", thirty_sixth[35].passage_fr)
        for question in (sixth[38], ninth[37], thirty_sixth[37]):
            self.assertIn("Carolei", question.passage_fr)
            self.assertIn("Sabrevois, en Montérégie", question.passage_fr)

        thirty_seventh = notebooks["co-test-37"]
        self.assertEqual([q.number for q in thirty_seventh if q.listening.get("image")], [1, 2])
        self.assertEqual([q.number for q in thirty_seventh if not q.prompt_fr], [1, 2])
        self.assertEqual([q.number for q in thirty_seventh if q.listening.get("spoken_choices")], list(range(1, 8)))
        self.assertEqual(thirty_seventh[3].choices[3].text_fr, "Un euro vingt.")
        for question in (twenty_seventh[36], thirty_seventh[36]):
            self.assertIn("Noël est passé", question.passage_fr)
            self.assertIn("s’intéresser aux jouets", question.passage_fr)
            self.assertIn("pas d’autorisation de mise sur le marché", question.passage_fr)

        thirty_eighth = notebooks["co-test-38"]
        self.assertEqual([q.number for q in thirty_eighth if q.listening.get("image")], [1, 2, 3])
        self.assertEqual(thirty_eighth[1].listening["image"], third[1].listening["image"])
        self.assertEqual(thirty_eighth[2].listening["image"], twelfth[1].listening["image"])
        self.assertEqual([q.number for q in thirty_eighth if not q.prompt_fr], [1, 2, 3])
        self.assertEqual([q.number for q in thirty_eighth if q.listening.get("spoken_choices")], list(range(1, 10)))
        for question in (fifth[14], thirty_eighth[15]):
            self.assertEqual(question.choices[2].text_fr, "De choisir une tenue multicolore.")
        self.assertIn("déjà récompensés", thirty_eighth[24].passage_fr)

        thirty_ninth = notebooks["co-test-39"]
        self.assertEqual([q.number for q in thirty_ninth if q.listening.get("image")], [1, 2])
        self.assertEqual(thirty_ninth[0].listening["image"], third[0].listening["image"])
        self.assertEqual([q.number for q in thirty_ninth if not q.prompt_fr], [1, 2])
        self.assertEqual([q.number for q in thirty_ninth if q.listening.get("spoken_choices")], list(range(1, 9)))
        self.assertIn("sont 50 à postuler", thirty_ninth[18].passage_fr)
        for question in (twenty_eighth[37], thirty_ninth[37]):
            self.assertIn("projets miniers", question.passage_fr)
            self.assertIn("mining projects", question.passage_en)

        fortieth = notebooks["co-test-40"]
        self.assertEqual([q.number for q in fortieth if q.listening.get("image")], [1, 2])
        self.assertEqual(fortieth[1].listening["image"], twelfth[1].listening["image"])
        self.assertEqual([q.number for q in fortieth if not q.prompt_fr], [1, 2])
        self.assertEqual([q.number for q in fortieth if q.listening.get("spoken_choices")], list(range(1, 11)))
        for question in (thirty_fourth[23], fortieth[22]):
            self.assertIn("plus bas que", question.choices[2].text_fr)
        for question in (eighth[26], fortieth[25]):
            self.assertIn("logé, nourri, blanchi", question.passage_fr)
        for question in (tenth[37], fortieth[38]):
            self.assertIn("se créent d’un clic, se défont d’un clic", question.passage_fr)

        custom_101 = notebooks["co-test-101"]
        self.assertEqual([q.number for q in custom_101 if q.listening.get("image")], [1, 2])
        self.assertEqual([q.number for q in custom_101 if q.listening.get("spoken_choices")], list(range(1, 8)))
        for question in (custom_101[2], custom_101[7]):
            self.assertEqual(question.listening["turns"][0]["speaker"], "Consigne")
        for question in (second[16], custom_101[16]):
            self.assertIn("Par un ami de mon père", question.passage_fr)
        for question in (fourteenth[24], custom_101[24]):
            self.assertIn("je déteste les conflits", question.passage_fr)
        self.assertIn("difficile affectivement", custom_101[25].passage_fr)
        for question in (fourteenth[29], custom_101[29]):
            self.assertIn("On souhaite leur donner", question.passage_fr)
        self.assertTrue(fourteenth[29].passage_fr.endswith("mais les convertir."))
        self.assertTrue(custom_101[29].passage_fr.endswith("mais les aider à faire des choix."))
        self.assertEqual(custom_101[38].choices[0].text_fr, sixteenth[38].choices[1].text_fr)
        self.assertEqual(custom_101[38].choices[1].text_fr, sixteenth[38].choices[0].text_fr)

        custom_102 = notebooks["co-test-102"]
        self.assertEqual([q.number for q in custom_102 if q.listening.get("image")], [1, 2])
        self.assertEqual(custom_102[1].listening["image"], custom_101[1].listening["image"])
        self.assertEqual([q.number for q in custom_102 if q.listening.get("spoken_choices")], list(range(1, 9)))
        for question in (custom_102[2], custom_102[8]):
            self.assertEqual(question.listening["turns"][0]["speaker"], "Consigne")
        self.assertIn("Viens chez moi", custom_102[17].passage_fr)
        self.assertEqual(custom_102[17].choices[1].text_fr, "D’inviter son ami à passer chez elle.")
        for notebook in (second, custom_102):
            self.assertIn("Alexandre Luternauer et Gabriel Marsili", notebook[22].passage_fr)
            self.assertIn("Des chercheurs ont foré des glaciers", notebook[28].passage_fr)
            self.assertIn("mon film", notebook[29].passage_fr)
        self.assertIn("un accident de moto", second[29].passage_fr)
        self.assertIn("un accident de voiture", custom_102[29].passage_fr)

        custom_103 = notebooks["co-test-103"]
        self.assertEqual([q.number for q in custom_103 if q.listening.get("image")], [1, 2])
        self.assertNotEqual(custom_103[0].listening["image"], questions[1].listening["image"])
        self.assertEqual([q.number for q in custom_103 if q.listening.get("spoken_choices")], list(range(1, 12)))
        self.assertEqual(custom_103[2].prompt_fr, seventeenth[2].prompt_fr)
        self.assertEqual([c.text_fr for c in custom_103[2].choices], [c.text_fr for c in seventeenth[2].choices])
        self.assertIn("l’assainissement", custom_103[28].passage_fr)
        for question in (seventh[37], twenty_seventh[37], custom_103[37]):
            self.assertIn("la longévité", question.prompt_fr)
        for question in (seventh[38], eighteenth[38], thirty_seventh[38], custom_103[38]):
            self.assertIn("librairie Eyrolles", question.passage_fr)
            self.assertIn("je ne serais pas rentrée", question.passage_fr)

    def test_listening_voice_roles_follow_speakers_not_paragraphs(self):
        tests = {t.number: t.questions for t in content.load_comprehension_tests() if t.mode == "orale"}

        def voices(test, number):
            listening = tests[test][number - 1].listening
            return (
                [turn["voice_role"] for turn in listening["turns"]],
                listening.get("prompt_voice_role"),
                listening.get("spoken_choices_voice_role"),
            )

        self.assertEqual(voices(1, 7), (["E", "M"], "F", "M"))
        self.assertEqual(voices(1, 23), (["F", "M", "F"], "E", None))
        self.assertEqual(voices(2, 2), ([], None, "F"))
        self.assertEqual(set(voices(2, 13)[0]), {"F", "F2"})
        self.assertEqual(set(voices(3, 12)[0]), {"F", "M", "F2", "M2"})
        self.assertEqual(voices(4, 4), (["M", "F"], "M", "F"))
        self.assertEqual(voices(4, 6), (["M"], "F", "M"))
        self.assertEqual(voices(4, 22), (["F", "M", "M"], "E", None))
        self.assertEqual(voices(4, 25), (["M", "F", "M2"], "E", None))
        self.assertEqual(voices(5, 7), (["F", "F2", "F", "F2"], "E", None))
        self.assertEqual(voices(5, 10), (["F", "M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(6, 31), (["F", "M", "F", "M", "F", "M"], "E", None))
        self.assertEqual(voices(6, 34), (["F", "F2", "F", "M", "M"], "E", None))
        self.assertEqual(voices(7, 4), (["M"], "F", "M"))
        self.assertEqual(voices(7, 21), (["M", "M2", "M", "M2", "M", "M2"], "E", None))
        self.assertEqual(voices(8, 14), (["M", "M2", "M"], "E", None))
        self.assertEqual(voices(8, 18), (["F", "M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(9, 10), (["F"], "M", "F"))
        self.assertEqual(voices(9, 34), (["F"], "E", None))
        self.assertEqual(voices(10, 7), (["M"], "F", "M"))
        self.assertEqual(voices(10, 10), (["F"], "M", "F"))
        self.assertEqual(voices(10, 25), (["F", "M", "M2", "M", "M2"], "E", None))
        self.assertEqual(voices(11, 5), (["F"], "M", "F"))
        self.assertEqual(voices(11, 10), (["F", "M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(12, 5), (["M", "F"], "M", "F"))
        self.assertEqual(voices(12, 20), (["F", "M", "F2"], "E", None))
        self.assertEqual(voices(12, 39), (["F", "M", "F"], "E", None))
        self.assertEqual(voices(13, 5), (["F"], "M", "F"))
        self.assertEqual(voices(13, 23), (["M", "F", "M", "M2"], "E", None))
        self.assertEqual(voices(14, 10), (["F", "M", "F2", "F"], "E", None))
        self.assertEqual(voices(14, 33), (["M", "F", "M", "M2"], "E", None))
        self.assertEqual(voices(15, 1), (["E"], "E", "F"))
        self.assertEqual(voices(15, 3), ([], None, "M"))
        self.assertEqual(voices(15, 8), (["M"], "F", "M"))
        self.assertEqual(voices(16, 5), (["F"], "M", "F"))
        self.assertEqual(voices(16, 33), (["F", "M", "M2"], "E", None))
        self.assertEqual(voices(16, 38), (["F", "M", "F"], "E", None))
        self.assertEqual(voices(17, 7), (["M"], "M", "F"))
        self.assertEqual(voices(17, 8), (["M"], "F", "M"))
        self.assertEqual(voices(17, 34), (["M", "F", "M", "F2", "M"], "E", None))
        self.assertEqual(voices(18, 1), ([], None, "F"))
        self.assertEqual(voices(18, 10), (["F", "M"], "F", "M"))
        self.assertEqual(voices(18, 28), (["M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(19, 1), ([], None, "F"))
        self.assertEqual(voices(19, 4), (["M"], "F", "M"))
        self.assertEqual(voices(19, 36), (["F", "M", "F"], "E", None))
        self.assertEqual(voices(20, 1), ([], "E", "F"))
        self.assertEqual(voices(20, 3), (["M", "F"], "M", "F"))
        self.assertEqual(voices(20, 17), (["F"], "E", None))
        self.assertEqual(voices(21, 3), (["F", "M"], "F", "M"))
        self.assertEqual(voices(21, 5), (["M"], "F", "M"))
        self.assertEqual(voices(22, 1), (["E"], None, "F"))
        self.assertEqual(voices(22, 3), (["E"], "F", "M"))
        self.assertEqual(voices(22, 10), (["E", "M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(23, 3), (["M"], "F", "M"))
        self.assertEqual(voices(23, 8), (["F", "M"], "F", "M"))
        self.assertEqual(voices(23, 10), (["E", "F", "F2", "F"], "E", None))
        self.assertEqual(voices(24, 5), (["E"], "F", "M"))
        self.assertEqual(voices(24, 9), (["E", "F", "M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(24, 18), (["M", "M2", "M"], "E", None))
        self.assertEqual(voices(25, 2), (["E"], "M", "F"))
        self.assertEqual(voices(25, 10), (["M"], "M", "F"))
        self.assertEqual(voices(25, 11), (["E", "M", "F", "M", "F", "M"], "E", None))
        self.assertEqual(voices(25, 18), (["M", "F", "M", "F", "M"], "E", None))
        self.assertEqual(voices(26, 1), ([], None, "M"))
        self.assertEqual(voices(26, 10), (["F", "M", "F2", "F"], "E", None))
        self.assertEqual(voices(26, 20), (["M", "M2", "M", "M2"], "E", None))
        self.assertEqual(voices(26, 24), (["M", "F", "M", "M2"], "E", None))
        self.assertEqual(voices(27, 4), ([], None, "M"))
        self.assertEqual(voices(27, 5), (["M"], "F", "M"))
        self.assertEqual(voices(27, 30), (["M", "M2", "M", "M2"], "E", None))
        self.assertEqual(voices(28, 3), ([], "E", "F"))
        self.assertEqual(voices(28, 4), (["E"], "F", "M"))
        self.assertEqual(voices(28, 9), (["E"], "F", "M"))
        self.assertEqual(voices(28, 10), (["M", "F"], "E", None))
        self.assertEqual(voices(29, 3), (["E", "M"], "M", "F"))
        self.assertEqual(voices(29, 7), (["M"], "F", "M"))
        self.assertEqual(voices(29, 12), (["F", "M", "F2", "M2"], "E", None))
        self.assertEqual(voices(29, 24), (["F", "F2", "F", "F2", "F"], "E", None))
        self.assertEqual(voices(30, 1), (["E"], "E", "F"))
        self.assertEqual(voices(30, 6), (["M"], "F", "M"))
        self.assertEqual(voices(30, 32), (["F", "M", "M"], "E", None))
        self.assertEqual(voices(31, 1), ([], None, "M"))
        self.assertEqual(voices(31, 9), (["M"], "F", "M"))
        self.assertEqual(voices(32, 4), ([], "F", "F2"))
        self.assertEqual(voices(32, 13), (["M", "F"] * 5, "E", None))
        self.assertEqual(voices(32, 25), (["F", "M", "M2", "M", "M2"], "E", None))
        self.assertEqual(voices(33, 10), ([], "F", "F"))
        self.assertEqual(voices(33, 25), (["M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(33, 34), (["M", "F", "F"], "E", None))
        self.assertEqual(voices(34, 3), ([], "F", "F2"))
        self.assertEqual(voices(34, 25), (["F", "M", "F"], "E", None))
        self.assertEqual(voices(34, 35), (["F", "M", "M"], "E", None))
        self.assertEqual(voices(35, 3), ([], "E", "F"))
        self.assertEqual(voices(35, 18), (["F", "M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(35, 21), (["M", "M2", "M", "M2"], "E", None))
        self.assertEqual(voices(36, 15), (["F", "M", "F", "M"], "E", None))
        self.assertEqual(voices(36, 23), (["F", "M", "M", "F", "M"], "E", None))
        self.assertEqual(voices(36, 36), (["F"], "E", None))
        self.assertEqual(voices(37, 4), ([], "M", "F"))
        self.assertEqual(voices(37, 10), (["M", "M2", "M", "M2", "M", "M2"], "E", None))
        self.assertEqual(voices(37, 20), (["F"], "E", None))
        self.assertEqual(voices(38, 9), (["F"], "M", "F"))
        self.assertEqual(voices(38, 16), (["F", "F2"] * 4, "E", None))
        self.assertEqual(voices(38, 21), (["M", "M2"] * 3, "E", None))
        self.assertEqual(voices(39, 3), ([], "F", "M"))
        self.assertEqual(voices(39, 9), (["F", "M", "F"], "E", None))
        self.assertEqual(voices(39, 38), (["F", "M", "F"], "E", None))
        self.assertEqual(voices(40, 1), ([], None, "F"))
        self.assertEqual(voices(40, 5), (["M"], "F", "M"))
        self.assertEqual(voices(40, 10), ([], "F", "M"))
        self.assertEqual(voices(40, 11), (["F"], "E", None))
        self.assertEqual(voices(40, 26), (["M", "F", "M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(101, 1), ([], "E", "F"))
        self.assertEqual(voices(101, 3), (["E"], "M", "F"))
        self.assertEqual(voices(101, 7), ([], "F", "M"))
        self.assertEqual(voices(101, 8), (["E", "M", "F"], "E", None))
        self.assertEqual(voices(101, 23), (["M", "F", "M", "M2"], "E", None))
        self.assertEqual(voices(102, 1), ([], "E", "M"))
        self.assertEqual(voices(102, 3), (["E"], "F", "M"))
        self.assertEqual(voices(102, 8), ([], "F", "M"))
        self.assertEqual(voices(102, 9), (["E", "M", "F"], "E", None))
        self.assertEqual(voices(102, 18), (["M", "F", "M"], "E", None))
        self.assertEqual(voices(102, 29), (["M", "F", "M", "F", "M", "F"], "E", None))
        self.assertEqual(voices(103, 1), ([], "E", "M"))
        self.assertEqual(voices(103, 9), (["M"], "F", "M"))
        self.assertEqual(voices(103, 11), ([], "M", "F"))
        self.assertEqual(voices(103, 20), (["F", "M", "F2"], "E", None))

    def test_listening_cast_rejects_missing_speakers_and_misassigned_narration(self):
        source = content.COMPREHENSION_DIR / "co" / "test_04.md"
        questions = content._parse_comprehension_source(source, slug="co-test-4", mode="orale")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / source.name
            for number, slot, role in ((6, "À l’accueil", None), (6, "spoken_choices", "E"), (9, "prompt", "F")):
                with self.subTest(number=number, slot=slot):
                    casts = json.loads(source.with_suffix(".voices.json").read_text(encoding="utf-8"))
                    if role is None:
                        del casts[str(number)][slot]
                    else:
                        casts[str(number)][slot] = role
                    path.with_suffix(".voices.json").write_text(json.dumps(casts), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, f"Q{number} "):
                        content._assign_listening_voices(path, list(questions))

    def test_spoken_replies_must_match_the_choice_table(self):
        source = (content.COMPREHENSION_DIR / "co" / "test_01.md").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mismatch.md"
            for original, replacement in (
                ("A. À midi et demi.", "A. À midi."),
                ("D. In room B10.", "D. In room B10.\n\n*On-screen instruction: A.*"),
            ):
                with self.subTest(original=original):
                    path.write_text(source.replace(original, replacement), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "Q2 spoken replies do not match"):
                        content._parse_comprehension_source(path, slug="co-test-1", mode="orale")


class ListeningMigrationTests(TransactionTestCase):
    @override_settings(FRENCH_AUDIO_ENABLED=True, FRENCH_AUDIO_GENERATION_ENABLED=False)
    def test_renumbering_keeps_the_original_recording_and_pinned_picture(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([("study", "0098_writing_simulation_title")])
        current = {t.number: t for t in content.load_comprehension_tests() if t.mode == "orale"}
        previous = []
        for old, new, image in ((40, 103, "40-q1-serie-43"), (41, 40, "41-q1")):
            first = current[new].questions[0]
            question = replace(
                first, content_key=f"co:co-test-{old}:q01",
                listening={**first.listening, "image": f"study/images/test-{image}.png"},
            )
            previous.append(replace(
                current[new], slug=f"co-test-{old}", number=old, is_published=True, questions=(question,),
            ))
        Command()._import_comprehension_tests(previous)
        for question in ComprehensionQuestion.objects.select_related("test"):
            spec = listening.question_spec(question)
            FrenchNarration.objects.create(pk=spec.fingerprint, target_group=spec.group, text=spec.text, status="ready")
            EO3Narration.objects.create(pk=spec.fingerprint, group=spec.group, audio=question.test.slug.encode())
        # This historical schema predates the account grants joined at sign-in.
        user = factories.make_user()
        test = ComprehensionTest.objects.get(slug="co-test-40")
        attempt = ComprehensionAttempt.objects.create(
            user=user, test=test, total_questions=1, content_snapshot=_build_comprehension_test_snapshot(test),
        )

        MigrationExecutor(connection).migrate(latest)
        self.client.force_login(user)
        Command()._import_comprehension_tests([current[40], current[103]])
        attempt.refresh_from_db()
        self.assertEqual(attempt.test.slug, "co-test-103")
        self.assertFalse(attempt.test.is_published)
        pinned = attempt.content_snapshot["questions"][0]
        self.assertEqual(pinned["content_key"], "co:co-test-103:q01")
        self.assertEqual(pinned["listening"]["image"], current[103].questions[0].listening["image"])
        for new, original in ((40, b"co-test-41"), (103, b"co-test-40")):
            question = ComprehensionQuestion.objects.get(content_key=f"co:co-test-{new}:q01")
            player = listening.players([question])[question.pk]
            self.assertEqual(player["fingerprint"], listening.question_spec(question).fingerprint)
            if new == 103:
                self.assertEqual(self.client.get(player["url"]).status_code, 404)
                ComprehensionTest.objects.filter(pk=question.test_id).update(is_published=True)
            audio = self.client.get(player["url"])
            self.assertEqual(audio.content, original)
            self.assertEqual(audio["Content-Disposition"], f'inline; filename="test-{new}-q1.mp3"')

    def test_merged_bookmarks_keep_individual_selections_opt_outs_and_completion(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        before = executor.migrate([("study", "0094_recording_lease")])
        overrides = before.apps.get_model("study", "ComprehensionQuestionOverride").objects
        user = factories.make_user()
        test = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, question_count=3)
        first, second, third = test.questions.order_by("number")
        test.retry_markers.create(user=user)
        ComprehensionQuestionStudy.objects.create(user=user, question=second)
        for question in (first, second, third):
            overrides.create(user_id=user.pk, question_id=question.pk, kind="retry", marked=question == first)
        overrides.create(user_id=user.pk, question_id=second.pk, kind="completed", marked=True)

        after = MigrationExecutor(connection).migrate(latest)
        exceptions = after.apps.get_model("study", "ComprehensionQuestionOverride").objects
        self.assertCountEqual(exceptions.values_list("question_id", "kind"), [(second.pk, "completed"), (third.pk, "retry")])
        self.client.force_login(user)
        detail = self.client.get(reverse("study:comprehension_oral_test", args=[test.slug]))
        self.assertEqual([row["is_to_study"] for row in detail.context["questions"]], [True, True, False])
        self.assertTrue(detail.context["questions"][1]["question"].explicitly_completed)

    def test_cleanup_keeps_only_current_oral_tests_and_preserves_written_progress(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        before = executor.migrate([("study", "0090_listening_notebook")])
        attempts = before.apps.get_model("study", "ComprehensionAttempt").objects
        user = factories.make_user("co-import")
        old, *others = [
            factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=number, question_count=1)
            for number in (1, 4, 5, 6, *range(8, 44))
        ]
        archived = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=44)
        tests = [test for test in content.load_comprehension_tests() if test.mode == "orale"]
        command = Command()
        command._import_comprehension_tests([test for test in tests if test.number <= 3])
        new = ComprehensionTest.objects.get(slug="co-test-1")
        written = factories.make_comprehension_test(question_count=1)
        for test in (old, new, written, archived):
            question = test.questions.get(number=1)
            attempt = attempts.create(
                user_id=user.pk, test_id=test.pk, status="completed", score=1, total_questions=1,
            )
            ComprehensionAnswer.objects.create(
                attempt_id=attempt.pk, question=question,
                selected_choice=question.choices.get(is_correct=True), is_correct=True,
            )
            ComprehensionTestCompletion.objects.create(user=user, test=test)
            ComprehensionQuestionStudy.objects.create(user=user, question=question)
        ComprehensionQuestionStudy.objects.create(user=user, question=others[0].questions.get())
        phrase = factories.make_phrase(tier=PhraseTier.COMPREHENSION)
        phrase.source_questions.add(old.questions.get(), written.questions.get(number=1))

        pinned = list(new.questions.filter(number__gte=23).order_by("-number").values("id", "number"))
        active = attempts.create(
            user_id=factories.make_user().pk, test_id=new.pk, current_question=39,
            total_questions=len(pinned), content_snapshot={"questions": pinned},
        )
        ComprehensionAnswer.objects.create(attempt_id=active.pk, question_id=pinned[-1]["id"], is_correct=False)

        MigrationExecutor(connection).migrate([("study", "0096_shared_expression_models")])
        self.assertEqual(
            set(ComprehensionTest.objects.filter(mode="orale").values_list("slug", flat=True)),
            {new.slug, "co-test-2", "co-test-3"},
        )
        command._import_comprehension_tests(tests)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-4").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-5").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-6").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-7").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-8").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-9").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-10").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-11").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-12").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-13").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-14").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-15").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-16").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-17").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-18").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-19").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-20").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-21").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-22").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-23").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-24").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-25").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-26").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-27").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-28").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-29").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-30").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-31").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-32").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-33").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-34").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-35").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-36").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-37").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-38").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-39").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-40").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-101").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-102").question_count, 39)
        self.assertEqual(ComprehensionTest.objects.get(slug="co-test-103").question_count, 39)
        self.assertEqual(phrase.source_questions.get().test, written)
        retained = {new.pk, written.pk}
        self.assertEqual(set(ComprehensionAnswer.objects.values_list("attempt__test_id", flat=True)), retained)
        self.assertEqual(set(ComprehensionTestCompletion.objects.values_list("test_id", flat=True)), retained)
        self.assertEqual(set(ComprehensionQuestionStudy.objects.values_list("question__test_id", flat=True)), retained)
        self.assertEqual(new.attempts.get(user=user).score, 1)
        resumed = new.attempts.get(pk=active.pk)
        self.assertTrue(resumed.counts_for_progress)
        self.assertFalse(resumed.is_simulation)
        self.assertFalse(resumed.audio_played)
        self.assertEqual(resumed.current_question, 24)
        self.assertEqual(resumed.content_snapshot["questions"], pinned)
        self.assertEqual(resumed.answers.get().question.number, 23)


class ReadingMigrationTests(TransactionTestCase):
    def test_reset_removes_only_reading_data_and_keeps_shared_progress(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([("study", "0096_shared_expression_models")])
        user = factories.make_user()
        reading = factories.make_comprehension_test(question_count=1)
        archived = factories.make_comprehension_test(number=2, question_count=1, is_published=False)
        archived.is_active = False
        archived.save(update_fields=["is_active"])
        oral = factories.make_comprehension_test(question_count=1, mode=ComprehensionMode.ORALE)
        for test in (reading, archived, oral):
            question = test.questions.get()
            factories.make_comprehension_attempt(user=user, test=test, answered_questions=1)
            test.explicit_completions.create(user=user)
            test.retry_markers.create(user=user)
            ComprehensionQuestionStudy.objects.create(user=user, question=question)
            ComprehensionQuestionOverride.objects.create(user=user, question=question, kind="completed")
            Annotation.objects.create(
                user=user, kind="note", body=test.slug, source_path=f"/comprehension/{test.mode}/tests/{test.slug}/",
            )
        category = PhraseCategory.objects.create(name="Reading", slug="reading", content_key="reading")
        exclusive = factories.make_phrase(tier=PhraseTier.COMPREHENSION, category=category)
        exclusive.source_questions.add(reading.questions.get())
        orphan = factories.make_phrase(tier=PhraseTier.COMPREHENSION, category=category, is_active=False)
        orphan.phrase_id = "CE02V001"
        orphan.save(update_fields=["phrase_id"])
        shared = factories.make_phrase(tier=PhraseTier.COMPREHENSION)
        shared.source_questions.add(reading.questions.get(), oral.questions.get())
        shared.phrase_id = "CE01V002"
        shared.save(update_fields=["phrase_id"])
        expression = factories.make_phrase(tier=PhraseTier.COMPREHENSION)
        expression.source_questions.add(reading.questions.get())
        expression.source_prompts.add(factories.make_response().prompts.get())
        retired_card, kept_card = [
            factories.make_phrase_card(user=user, phrase=phrase, reps=4) for phrase in (exclusive, shared)
        ]
        for card in (retired_card, kept_card):
            ReviewLog.objects.create(
                user=user, card=card, rating=Rating.GOOD, state_before=CardState.NEW, state_after=CardState.REVIEW,
            )
            Annotation.objects.create(
                user=user, kind="highlight", source_key=f"phrase:{card.phrase.phrase_id}:catalog",
                source_path="/revision/", quote="mot", start_offset=0, end_offset=3,
            )
        Annotation.objects.create(user=user, kind="note", source_path="/vocabulaire/categories/reading/?lot=1")
        Annotation.objects.create(user=user, kind="note", source_path="/ce/tests/test-1/")
        mixed = ReviewSession.objects.create(
            user=user, scope={"kind": "revisit"}, current_card=kept_card, presentation_token="keep",
            previous_card=retired_card, previous_review=retired_card.reviews.get(),
            revisit_seen_card_ids=[str(retired_card.pk), kept_card.pk],
        )
        scoped = ReviewSession.objects.create(
            user=factories.make_user(), scope={"test": reading.slug}, presentation_token="old",
        )
        orphan_card = factories.make_phrase_card(user=factories.make_user(), phrase=orphan)
        revisit = ReviewSession.objects.create(
            user=orphan_card.user, scope={"kind": "revisit"}, current_card=orphan_card,
            presentation_token="retired", revisit_seen_card_ids=[orphan_card.pk],
        )
        deck = ReviewSession.objects.create(
            user=factories.make_user(), scope={"kind": "vocab", "category": category.slug},
        )
        MigrationExecutor(connection).migrate(latest)

        self.assertEqual(ComprehensionTest.objects.get(), oral)
        self.assertEqual(ComprehensionAnswer.objects.get().attempt.test, oral)
        self.assertEqual(ComprehensionTestCompletion.objects.get().test, oral)
        self.assertEqual(ComprehensionQuestionStudy.objects.get().question.test, oral)
        self.assertEqual(ComprehensionQuestionOverride.objects.get().question.test, oral)
        self.assertEqual(user.subject_retries.get().comprehension_test, oral)
        self.assertEqual(set(Phrase.objects.all()), {shared, expression})
        self.assertFalse(PhraseCategory.objects.filter(pk=category.pk).exists())
        self.assertEqual(Card.objects.get(), kept_card)
        self.assertEqual(ReviewLog.objects.get().card, kept_card)
        self.assertEqual(Annotation.objects.get(kind="note").body, oral.slug)
        self.assertEqual(Annotation.objects.get(kind="highlight").source_key, f"phrase:{shared.phrase_id}:catalog")
        mixed.refresh_from_db()
        scoped.refresh_from_db()
        revisit.refresh_from_db()
        deck.refresh_from_db()
        self.assertEqual((mixed.previous_card_id, mixed.previous_review_id), (None, None))
        self.assertEqual((mixed.current_card, mixed.presentation_token, mixed.revisit_seen_card_ids),
                         (kept_card, "keep", [kept_card.pk]))
        self.assertEqual((scoped.scope, scoped.presentation_token), ({}, ""))
        self.assertEqual((revisit.current_card_id, revisit.presentation_token, revisit.revisit_seen_card_ids),
                         (None, "", []))
        self.assertEqual(revisit.scope, {"kind": "revisit"})
        self.assertEqual(deck.scope, {})

        command = Command()
        retained = command._import_phrases([], {})
        command._link_comprehension_vocabulary([], retained=retained)
        self.assertEqual(shared.source_questions.get().test, oral)
        self.assertEqual(set(Phrase.objects.filter(is_active=True)), {shared, expression})
        self.assertEqual(Card.objects.get().reps, 4)


class ComprehensionImportTests(TestCase):
    def test_admin_publishes_custom_banks_independently_and_import_preserves_each_choice(self):
        tests = [t for t in content.load_comprehension_tests() if t.number >= 40]
        command = Command()
        command._import_comprehension_tests(tests)
        learner = factories.make_user()
        admin = get_user_model().objects.create_superuser(username="corn")
        switch = reverse("study:custom_tests_publication")
        reading = reverse("study:comprehension_overview")
        listening_page = reverse("study:comprehension_oral_overview")
        self.client.force_login(learner)
        self.assertNotContains(self.client.get(reading), switch)
        self.assertEqual(self.client.post(switch, {"mode": "ecrite", "publish": "1"}).status_code, 403)
        for url in (reading, listening_page):
            page = self.client.get(url)
            self.assertContains(page, "Test 40")
            self.assertNotContains(page, "Custom")

        self.client.force_login(admin)
        admin_page = reverse("study:administration", query={"tab": "content"})
        hidden = self.client.get(admin_page)
        self.assertContains(hidden, f'action="{switch}"', count=2)
        self.assertContains(hidden, "4 tests personnalisés")
        self.assertContains(hidden, "3 tests personnalisés")
        self.assertEqual(self.client.get(switch).status_code, 405)
        for mode in ([], "ee", ["orale", "ecrite"]):
            self.assertEqual(self.client.post(switch, {"mode": mode, "publish": "1"}).status_code, 400)
        self.assertRedirects(self.client.post(switch, {
            "mode": "orale", "publish": "1", "next": admin_page,
        }), admin_page)
        command._import_comprehension_tests(tests)
        self.assertNotContains(self.client.get(reading), "Test 101")
        self.assertContains(self.client.get(listening_page), "Test 101")
        self.assertEqual(self.client.post(switch, {"mode": "ecrite", "publish": "1"}).status_code, 302)
        command._import_comprehension_tests(tests)
        self.client.force_login(learner)
        for url, numbers in ((reading, [101, 102, 103, 104]), (listening_page, [101, 102, 103])):
            groups = self.client.get(url).context["groups"]
            self.assertEqual([group["label"] for group in groups], ["Batch 8", "Custom"])
            self.assertEqual([slot["number"] for slot in groups[1]["slots"]], numbers)
        self.client.post(reverse("study:comprehension_start", args=["ce-test-101"]))
        attempt = ComprehensionAttempt.objects.get()
        ComprehensionQuestionStudy.objects.create(user=learner, question=attempt.test.questions.first())

        self.client.force_login(admin)
        self.assertEqual(self.client.post(switch, {"mode": "orale", "publish": "0"}).status_code, 302)
        command._import_comprehension_tests(tests)
        self.assertContains(self.client.get(reading), "Test 101")
        self.assertNotContains(self.client.get(listening_page), "Test 101")
        self.assertEqual(self.client.post(switch, {"mode": "ecrite", "publish": "0"}).status_code, 302)
        self.client.force_login(learner)
        self.assertEqual(list(ComprehensionTest.objects.filter(is_published=True).values_list("number", flat=True)), [40, 40])
        self.assertNotContains(self.client.get(reading), "Test 101")
        self.assertNotContains(self.client.get(reverse("study:comprehension_study_list")), "Test 101")
        self.assertEqual(self.client.get(reverse("study:comprehension_test", args=["ce-test-101"])).status_code, 404)
        self.assertEqual(self.client.get(reverse("study:offline_test", args=["co-test-101"])).status_code, 404)
        self.assertTrue(ComprehensionAttempt.objects.filter(pk=attempt.pk).exists())

    def test_reading_card_evidence_is_only_sent_with_the_pinned_correction(self):
        notebook = next(t for t in content.load_comprehension_tests() if t.slug == "ce-test-1")
        Command()._import_comprehension_tests([replace(notebook, questions=notebook.questions[:1])])
        self.client.force_login(factories.make_user())
        test = ComprehensionTest.objects.get()
        question = test.questions.get()
        start = self.client.post(reverse("study:comprehension_start", args=[test.slug]))
        before = self.client.get(start.url)
        self.assertContains(before, "ce-reading-card--poster")
        self.assertContains(before, "Faites connaissance avec des gens du monde entier")
        self.assertNotContains(before, "<mark>")
        self.assertNotContains(before, "meet people from other countries")
        self.assertNotContains(before, "data-co-audio-reader")
        self.assertNotContains(before, "transcription")
        question.listening["reading"].pop("evidence")
        question.save(update_fields=["listening"])
        feedback = self.client.post(start.url, {"action": "reveal"}, HTTP_X_REQUESTED_WITH="fetch")
        attempt = test.attempts.get()
        answer = attempt.answers.get()
        self.assertIsNone(answer.selected_choice_id)
        self.assertEqual(attempt.score, 0)
        answer.full_clean()
        results = self.client.get(reverse("study:comprehension_results", args=[test.slug, attempt.pk]))
        for page in (feedback, results, self.client.get(feedback["Content-Location"])):
            self.assertContains(
                page, "<mark>Faites connaissance avec des gens du monde entier</mark> et découvrez d’autres cultures",
            )
            self.assertContains(page, "<em>“Faites connaissance avec des gens du monde entier”</em>")
            self.assertContains(page, "<strong>meet people from other countries</strong>")
            self.assertContains(page, "Traduction anglaise")
            self.assertNotContains(page, "Transcription française")

    def test_unsupported_reading_answer_shows_the_gap_without_marking_related_text(self):
        notebook = next(t for t in content.load_comprehension_tests() if t.slug == "ce-test-18")
        question = next(q for q in notebook.questions if q.number == 23)
        Command()._import_comprehension_tests([replace(notebook, questions=(question,), expected_question_count=1)])
        self.client.force_login(factories.make_user())
        start = self.client.post(reverse("study:comprehension_start", args=[notebook.slug]))
        feedback = self.client.post(start.url, {"action": "reveal"}, HTTP_X_REQUESTED_WITH="fetch")
        attempt = ComprehensionAttempt.objects.get()
        results = self.client.get(reverse("study:comprehension_results", args=[notebook.slug, attempt.pk]))
        for page in (feedback, results):
            self.assertContains(page, "les larves se nourrissent de matières organiques")
            self.assertNotContains(page, "<mark>")
            self.assertContains(page, "<strong>what the larvae eat, not how much they ate</strong>")

    def test_saved_reading_images_show_matching_text_and_evidence_without_rewriting_answers(self):
        notebook = next(t for t in content.load_comprehension_tests() if t.slug == "ce-test-2")
        notebook = replace(notebook, questions=notebook.questions[-2:], expected_question_count=2)
        images = ("study/images/ce/3c3362d7b06d9bb6a549.webp", "study/images/ce/19695ff6c5b4876dcf28.webp")
        old = tuple(
            replace(
                q, passage_fr="", reading={"image": image, "title": q.reading["title"]},
                correct_explanation="Original explanation.",
            )
            for q, image in zip(notebook.questions, images)
        )
        command = Command()
        command._import_comprehension_tests([replace(notebook, questions=old)])
        self.client.force_login(factories.make_user())
        test = ComprehensionTest.objects.get()
        first = self.client.post(reverse("study:comprehension_start", args=[test.slug])).url
        self.client.post(first, {"action": "reveal"})
        attempt = test.attempts.get()
        last = reverse("study:comprehension_question", args=[test.slug, attempt.pk, 39])
        self.assertContains(self.client.get(last), images[1])

        command._import_comprehension_tests([notebook])
        before = self.client.get(last)
        self.assertContains(before, "L’histoire des sociétés humaines")
        self.assertNotContains(before, "<mark>")
        wrong = test.questions.get(number=39).choices.get(letter="B")
        feedback = self.client.post(last, {"choice": wrong.pk}, HTTP_X_REQUESTED_WITH="fetch")
        results = self.client.get(reverse("study:comprehension_results", args=[test.slug, attempt.pk]))
        for page in (feedback, self.client.get(feedback["Content-Location"]), results):
            self.assertNotContains(page, "ce-reading-card--image")
            self.assertContains(page, "<mark>justifiée par un discours sophistiqué</mark>")
            self.assertContains(page, "<mark>repose souvent sur un mélange de sincérité et d’hypocrisie</mark>")
            self.assertContains(page, "Votre choix : B · Bonne réponse : D")
            self.assertContains(page, "Original explanation.")
        self.assertContains(results, "<mark>perte d’une part de mémoire et de capacité de traitement de l’information</mark>")
        self.assertContains(results, "<mark>une faculté décuplée d’invention et de création</mark>")
        attempt.refresh_from_db()
        self.assertEqual(attempt.score, 0)
        self.assertEqual(attempt.content_snapshot["questions"][1]["reading"]["image"], images[1])
        self.assertEqual(attempt.answers.get(question=wrong.question).question_snapshot["reading"]["image"], images[1])

        test.questions.filter(number=39).update(prompt_fr="A different question about the same article.")
        self.assertContains(self.client.get(feedback["Content-Location"]), images[1])

    def test_first_reading_notebook_has_unscored_review_and_pinned_corrections(self):
        command = Command()
        notebook = reading_test()
        command._import_comprehension_tests([notebook])
        self.client.force_login(factories.make_user())
        test = ComprehensionTest.objects.get()
        question = test.questions.get()
        review = self.client.get(reverse("study:reading_quick_review", args=[test.slug]))
        self.assertContains(review, "Library hours")
        self.assertContains(review, "Look for")
        self.assertNotContains(review, "Listen for")
        study_url = reverse("study:comprehension_question_study", args=[test.slug, 39])
        self.assertNotContains(self.client.get(study_url), "Astuces de lecture")
        study = self.client.post(study_url, {"action": "reveal"})
        self.assertContains(study, "Astuces de lecture")
        self.assertFalse(test.attempts.exists())
        page = self.client.post(reverse("study:comprehension_start", args=[test.slug]), follow=True)
        self.assertContains(page, "Avis aux lecteurs.<br><br>Dès mardi")
        self.assertNotContains(page, "Starting Tuesday")
        self.assertNotContains(page, "at noon")
        self.assertNotContains(page, "Separate the date")
        self.assertNotContains(page, "data-co-audio-reader")
        attempt = page.context["attempt"]
        self.assertEqual(attempt.current_question, 39)
        self.assertNotIn("listening", attempt.content_snapshot["questions"][0])
        command._import_comprehension_tests([reading_test(READING_NOTEBOOK.replace("Separate the date", "Different tip"))])
        url = reverse("study:comprehension_question", args=[test.slug, attempt.pk, 39])
        self.client.post(url, {"choice": question.choices.get(letter="B").pk})
        results = self.client.get(reverse("study:comprehension_results", args=[test.slug, attempt.pk]))
        for response in (results, self.client.get(url + "?correction=1")):
            self.assertContains(response, "<p>Notice to readers.</p>")
            self.assertContains(response, "<p>Starting Tuesday, the library will open at noon.</p>")
            self.assertContains(response, "<td><em>à midi</em></td>")
            self.assertContains(response, "Separate the date")
            self.assertContains(response, "<em>Dès mardi</em> means starting Tuesday.")
            self.assertNotContains(response, "Different tip")

    def test_import_publishes_only_standard_listening_tests_by_default(self):
        Command()._import_comprehension_tests(
            [test for test in content.load_comprehension_tests() if test.mode == "orale"]
        )

        self.assertEqual(
            list(
                ComprehensionTest.objects.order_by(
                    "mode",
                    "number",
                ).values_list(
                    "mode",
                    "number",
                    "is_published",
                )
            ),
            [
                ("orale", 1, True),
                ("orale", 2, True),
                ("orale", 3, True),
                ("orale", 4, True),
                ("orale", 5, True),
                ("orale", 6, True),
                ("orale", 7, True),
                ("orale", 8, True),
                ("orale", 9, True),
                ("orale", 10, True),
                ("orale", 11, True),
                ("orale", 12, True),
                ("orale", 13, True),
                ("orale", 14, True),
                ("orale", 15, True),
                ("orale", 16, True),
                ("orale", 17, True),
                ("orale", 18, True),
                ("orale", 19, True),
                ("orale", 20, True),
                ("orale", 21, True),
                ("orale", 22, True),
                ("orale", 23, True),
                ("orale", 24, True),
                ("orale", 25, True),
                ("orale", 26, True),
                ("orale", 27, True),
                ("orale", 28, True),
                ("orale", 29, True),
                ("orale", 30, True),
                ("orale", 31, True),
                ("orale", 32, True),
                ("orale", 33, True),
                ("orale", 34, True),
                ("orale", 35, True),
                ("orale", 36, True),
                ("orale", 37, True),
                ("orale", 38, True),
                ("orale", 39, True),
                ("orale", 40, True),
                ("orale", 101, False),
                ("orale", 102, False),
                ("orale", 103, False),
            ],
        )
        self.assertEqual(
            {
                (test.mode, test.number): test.questions.filter(
                    is_active=True
                ).count()
                for test in ComprehensionTest.objects.order_by(
                    "mode",
                    "number",
                )
            },
            {
                ("orale", 1): 39,
                ("orale", 2): 39,
                ("orale", 3): 39,
                ("orale", 4): 39,
                ("orale", 5): 39,
                ("orale", 6): 39,
                ("orale", 7): 39,
                ("orale", 8): 39,
                ("orale", 9): 39,
                ("orale", 10): 39,
                ("orale", 11): 39,
                ("orale", 12): 39,
                ("orale", 13): 39,
                ("orale", 14): 39,
                ("orale", 15): 39,
                ("orale", 16): 39,
                ("orale", 17): 39,
                ("orale", 18): 39,
                ("orale", 19): 39,
                ("orale", 20): 39,
                ("orale", 21): 39,
                ("orale", 22): 39,
                ("orale", 23): 39,
                ("orale", 24): 39,
                ("orale", 25): 39,
                ("orale", 26): 39,
                ("orale", 27): 39,
                ("orale", 28): 39,
                ("orale", 29): 39,
                ("orale", 30): 39,
                ("orale", 31): 39,
                ("orale", 32): 39,
                ("orale", 33): 39,
                ("orale", 34): 39,
                ("orale", 35): 39,
                ("orale", 36): 39,
                ("orale", 37): 39,
                ("orale", 38): 39,
                ("orale", 39): 39,
                ("orale", 40): 39,
                ("orale", 101): 39,
                ("orale", 102): 39,
                ("orale", 103): 39,
            },
        )

    def test_expanding_the_notebook_keeps_an_existing_attempt_on_its_original_questions(self):
        test = next(t for t in content.load_comprehension_tests() if t.slug == "co-test-1")
        command = Command()
        command._import_comprehension_tests([
            replace(test, questions=test.questions[-17:], expected_question_count=17)
        ])
        self.client.force_login(factories.make_user("co-first-batch"))
        start = reverse("study:comprehension_oral_start", args=[test.slug])
        first = self.client.post(start, follow=True)
        attempt = first.context["attempt"]
        attempt.content_snapshot["questions"].reverse()
        attempt.current_question = 39
        attempt.save(update_fields=["content_snapshot", "current_question"])
        command._import_comprehension_tests([test])
        resumed = self.client.post(start, follow=True)
        self.assertEqual(resumed.context["question"]["number"], 23)
        self.assertEqual(resumed.context["attempt"].pk, attempt.pk)
        self.assertEqual(resumed.context["attempt"].content_snapshot, attempt.content_snapshot)
        self.assertEqual([q["number"] for q in resumed.context["navigator"]], list(range(23, 40)))
        detail = self.client.get(reverse("study:comprehension_oral_test", args=[test.slug]))
        self.assertContains(detail, "Tentative en cours")
        self.assertContains(detail, 'class="co-track', count=17)
        fresh = self.client.post(start, {"action": "restart"}, follow=True)
        self.assertEqual(fresh.context["total_questions"], 39)
        self.assertEqual(fresh.context["navigator"][0]["number"], 1)

    def test_import_is_idempotent_and_preserves_learner_answers(self):
        tests = [reading_test()]
        command = Command()
        command._import_comprehension_tests(tests)
        test = ComprehensionTest.objects.get(slug="ce-test-1")
        question = test.questions.get(number=39)
        question_pk = question.pk
        user = factories.make_user("ce-import")
        attempt = factories.make_comprehension_attempt(user=user, test=test)
        choice = question.choices.get(is_correct=True)
        answer = ComprehensionAnswer.objects.create(
            attempt=attempt,
            question=question,
            selected_choice=choice,
            is_correct=True,
        )

        first = tests[0]
        updated_question = replace(
            first.questions[0],
            passage_fr="Passage corrigé.",
        )
        command._import_comprehension_tests(
            [
                replace(
                    first,
                    questions=(updated_question, *first.questions[1:]),
                ),
                *tests[1:],
            ]
        )

        question.refresh_from_db()
        answer.refresh_from_db()
        self.assertEqual(question.pk, question_pk)
        self.assertEqual(question.passage_fr, "Passage corrigé.")
        self.assertEqual(answer.question_id, question_pk)
        self.assertEqual(answer.selected_choice_id, choice.pk)

    def test_unchanged_import_skips_all_comprehension_bulk_updates(self):
        tests = content.load_comprehension_tests()
        command = Command()
        command._import_comprehension_tests(tests)

        with (
            patch.object(
                ComprehensionTest.objects,
                "bulk_update",
                wraps=ComprehensionTest.objects.bulk_update,
            ) as test_bulk_update,
            patch.object(
                ComprehensionQuestion.objects,
                "bulk_update",
                wraps=ComprehensionQuestion.objects.bulk_update,
            ) as question_bulk_update,
            patch.object(
                ComprehensionChoice.objects,
                "bulk_update",
                wraps=ComprehensionChoice.objects.bulk_update,
            ) as choice_bulk_update,
        ):
            command._import_comprehension_tests(tests)

        test_bulk_update.assert_not_called()
        question_bulk_update.assert_not_called()
        choice_bulk_update.assert_not_called()

    def test_removed_choice_is_archived_and_reuses_its_id_when_restored(self):
        notebook = next(test for test in content.load_comprehension_tests() if test.mode == "orale")
        question = notebook.questions[0]
        original = replace(notebook, questions=(question,), expected_question_count=1)
        command = Command()
        command._import_comprehension_tests([original])
        test = ComprehensionTest.objects.get(slug=notebook.slug)
        attempt = factories.make_comprehension_attempt(user=factories.make_user(), test=test, answered_questions=1)
        answer = attempt.answers.get()
        remaining = tuple(choice for choice in question.choices if choice.letter != answer.selected_letter)
        command._import_comprehension_tests([replace(original, questions=(replace(question, choices=remaining),))])
        self.assertFalse(ComprehensionChoice.objects.get(pk=answer.selected_choice_id).is_active)
        self.assertEqual(test.questions.get().choices.filter(is_active=True).count(), 3)
        command._import_comprehension_tests([original])
        self.assertTrue(attempt.answers.get().selected_choice.is_active)
        self.assertEqual(attempt.answers.get().selected_choice_id, answer.selected_choice_id)

    def test_missing_shared_test_is_archived_not_deleted(self):
        test = factories.make_comprehension_test()
        user = factories.make_user("ce-archive")
        attempt = factories.make_comprehension_attempt(user=user, test=test)

        Command()._import_comprehension_tests([])

        test.refresh_from_db()
        self.assertFalse(test.is_active)
        self.assertFalse(test.is_published)
        self.assertTrue(
            ComprehensionAttempt.objects.filter(pk=attempt.pk).exists()
        )

    def test_vocabulary_import_links_sources_and_preserves_card_progress(self):
        tests = [reading_test()]
        vocabulary = [content.ComprehensionVocabularyData(
            test_slug=tests[0].slug, question_numbers=(39,),
            phrase=content.PhraseData(
                phrase_id="CE01V001", tier="comprehension", category="Compréhension · Mots clés",
                english_cue="at noon", expression="à midi", anchor="à midi", example="Elle ouvre à midi.",
                note="Time", sources_raw="CE · Test 1 · Q39", sources=(), order=1,
            ),
        )]
        command = Command()
        command._import_phrases(
            [item.phrase for item in vocabulary],
            {},
        )
        command._import_comprehension_tests(tests)
        command._link_comprehension_vocabulary(vocabulary)

        self.assertEqual(
            Phrase.objects.filter(
                tier=PhraseTier.COMPREHENSION,
                is_active=True,
            ).count(),
            1,
        )
        first_item = vocabulary[0]
        first_phrase = Phrase.objects.get(
            phrase_id=first_item.phrase.phrase_id
        )
        self.assertEqual(
            set(
                first_phrase.source_questions.values_list(
                    "test__slug",
                    "number",
                )
            ),
            {
                (first_item.test_slug, number)
                for number in first_item.question_numbers
            },
        )
        self.assertFalse(
            Phrase.objects.filter(
                tier=PhraseTier.COMPREHENSION,
                source_questions__isnull=True,
            ).exists()
        )

        user = factories.make_user("ce-vocabulary-import")
        command._sync_cards({}, user=user)
        cards = Card.objects.filter(
            user=user,
            phrase__tier=PhraseTier.COMPREHENSION,
        )
        self.assertEqual(cards.count(), 1)
        self.assertEqual(
            set(cards.values_list("card_type", flat=True)),
            {CardType.PHRASE_PRODUCTION},
        )
        card = cards.get(phrase=first_phrase)
        card.reps = 7
        card.interval_days = 18
        card.save(update_fields=["reps", "interval_days"])

        command._import_phrases(
            [item.phrase for item in vocabulary],
            {},
        )
        command._link_comprehension_vocabulary(vocabulary)
        command._sync_cards({}, user=user)

        card.refresh_from_db()
        self.assertEqual(card.reps, 7)
        self.assertEqual(card.interval_days, 18)

        retained = command._import_phrases([], {})
        command._link_comprehension_vocabulary([], retained=retained)
        first_phrase.refresh_from_db()
        self.assertFalse(first_phrase.is_active)
        self.assertFalse(first_phrase.source_questions.exists())
        self.assertEqual(Card.objects.get(pk=card.pk).reps, 7)


class ComprehensionModelTests(TestCase):
    def test_test_numbers_are_unique_within_each_mode(self):
        factories.make_comprehension_test(
            number=1,
            mode=ComprehensionMode.ECRITE,
        )
        oral = factories.make_comprehension_test(
            number=1,
            mode=ComprehensionMode.ORALE,
        )

        self.assertEqual(oral.number, 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ComprehensionTest.objects.create(
                slug="another-oral-test",
                mode=ComprehensionMode.ORALE,
                number=1,
                title="Another oral test",
            )

    def test_only_one_active_attempt_is_allowed_per_user_and_test(self):
        user = factories.make_user("ce-unique")
        test = factories.make_comprehension_test()
        factories.make_comprehension_attempt(user=user, test=test)

        with self.assertRaises(IntegrityError), transaction.atomic():
            factories.make_comprehension_attempt(user=user, test=test)

    def test_explicit_completion_is_unique_per_user_and_test(self):
        user = factories.make_user("ce-completion-unique")
        test = factories.make_comprehension_test()
        ComprehensionTestCompletion.objects.create(user=user, test=test)

        with self.assertRaises(IntegrityError), transaction.atomic():
            ComprehensionTestCompletion.objects.create(user=user, test=test)

    def test_answer_rejects_a_choice_from_another_question(self):
        user = factories.make_user("ce-validation")
        test = factories.make_comprehension_test()
        attempt = factories.make_comprehension_attempt(user=user, test=test)
        questions = list(test.questions.all())
        answer = ComprehensionAnswer(
            attempt=attempt,
            question=questions[0],
            selected_choice=questions[1].choices.first(),
            is_correct=False,
        )

        with self.assertRaises(ValidationError):
            answer.full_clean()


class ComprehensionFlowTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("ce-learner")
        self.other_user = factories.make_user("ce-other")
        self.client.force_login(self.user)
        self.test = factories.make_comprehension_test(question_count=3)
        self.draft = factories.make_comprehension_test(
            number=2,
            question_count=2,
            is_published=False,
        )

    def start(self):
        response = self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {"action": "continue"},
        )
        self.assertEqual(response.status_code, 302)
        return ComprehensionAttempt.objects.get(
            user=self.user,
            test=self.test,
            status=ComprehensionAttemptStatus.IN_PROGRESS,
        )

    def submit(self, attempt, question_number, letter):
        question = self.test.questions.get(number=question_number)
        choice = question.choices.get(letter=letter)
        return self.client.post(
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, question_number],
            ),
            {"choice": choice.pk},
        )

    def test_breadcrumb_follows_the_mode_and_test_to_the_question(self):
        oral = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        for test, prefix in ((self.test, "comprehension"), (oral, "comprehension_oral")):
            with self.subTest(mode=test.mode):
                overview = reverse(f"study:{prefix}_overview")
                detail = reverse(f"study:{prefix}_test", args=[test.slug])
                question = reverse(f"study:{prefix}_question_study", args=[test.slug, 1])
                self.assertContains(
                    self.client.get(overview), f'<strong aria-current="page">{test.get_mode_display()}</strong>', html=True,
                )
                self.assertContains(self.client.get(detail), f'<strong aria-current="page">{test.title}</strong>', html=True)
                page = self.client.get(question)
                self.assertContains(page, 'aria-label="Fil d’Ariane"', count=1)
                self.assertContains(page, f"""
                    <nav class="task-context" aria-label="Fil d’Ariane">
                      <a href="{reverse('study:comprehension_hub')}">Compréhension</a>
                      <span aria-hidden="true">›</span>
                      <a href="{overview}">{test.get_mode_display()}</a>
                      <span aria-hidden="true">›</span>
                      <a href="{detail}">{test.title}</a>
                      <span aria-hidden="true">›</span>
                      <strong aria-current="page">Question 1</strong>
                    </nav>""", html=True)

    def test_written_library_batches_tests_in_fixed_sets_of_five(self):
        attempt = factories.make_comprehension_attempt(
            user=self.user,
            test=self.test,
            answered_questions=1,
        )

        overview = self.client.get(reverse("study:comprehension_overview"))
        group = self.client.get(
            reverse("study:comprehension_group", args=[1])
        )

        self.assertContains(overview, 'data-collection-view-mode="table"')
        self.assertTemplateUsed(overview, "study/comprehension/comprehension_overview.html")
        self.assertTemplateUsed(overview, "study/comprehension/co/base.html")
        self.assertContains(overview, "Batch 1")
        self.assertNotContains(overview, "Lot 1")
        self.assertNotContains(overview, "Groupe 1")
        self.assertContains(
            overview,
            "data-comprehension-batch-group=",
            count=1,
        )
        self.assertContains(overview, "data-subject-collection", count=1)
        self.assertContains(overview, "data-t1-table-theme", count=1)
        for page in (overview, group):
            self.assertContains(page, "data-comprehension-reset-form", count=1)
            self.assertContains(page, reverse("study:comprehension_start", args=[self.test.slug]))
            self.assertContains(page, reverse("study:reading_quick_review", args=[self.test.slug]))
            self.assertContains(page, reverse("study:reading_simulation", query={"test": self.test.slug}))
            self.assertContains(page, reverse("study:comprehension_retry", args=[self.test.slug]))
            self.assertNotContains(page, "Une écoute par question")
        self.assertEqual(len(overview.context["groups"][0]["slots"]), 5)
        self.assertContains(overview, self.test.title)
        self.assertContains(overview, "1/3")
        self.assertContains(overview, "Bientôt")
        self.assertContains(
            overview,
            reverse("study:comprehension_test", args=[self.test.slug]),
        )
        self.assertNotContains(
            overview,
            reverse("study:comprehension_test", args=[self.draft.slug]),
        )
        self.assertEqual(len(group.context["group"]["slots"]), 5)
        self.assertEqual(group.context["group_label"], "Batch")
        self.assertContains(group, "Batch 01")
        self.assertContains(group, "1/3")
        self.assertContains(group, "Bientôt")
        self.assertContains(
            group,
            reverse("study:comprehension_test", args=[self.test.slug]),
        )
        self.assertNotContains(
            group,
            reverse("study:comprehension_test", args=[self.draft.slug]),
        )
        self.assertEqual(attempt.answers.count(), 1)

    def test_test_progress_bubbles_to_group_and_written_overview(self):
        def assert_progress(status, completed):
            overview = self.client.get(reverse("study:comprehension_overview"))
            group = overview.context["groups"][0]
            self.assertEqual(group["slots"][0]["test"].progress.status, status)
            self.assertEqual(group["progress"].status, status)
            self.assertEqual(overview.context["completed_count"], completed)

        assert_progress("new", 0)
        attempt = self.start()
        assert_progress("active", 0)

        for question_number in range(1, 4):
            self.submit(attempt, question_number, "A")
        assert_progress("active", 0)

        self.client.post(
            reverse(
                "study:comprehension_test_completion",
                args=[self.test.slug],
            ),
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        assert_progress("done", 1)

    def test_explicit_completion_is_reversible_and_user_owned(self):
        completion_url = reverse(
            "study:comprehension_test_completion",
            args=[self.test.slug],
        )
        initial = self.client.get(
            reverse("study:comprehension_test", args=[self.test.slug])
        )

        self.assertEqual(initial.context["test"].progress.status, "new")
        self.assertContains(initial, f'aria-label="Marquer ce test comme terminé : {self.test.title}"')
        self.assertContains(initial, 'data-comprehension-question-completion=', count=3)
        self.assertFalse(initial.context["test"].explicitly_completed)

        completed = self.client.post(
            completion_url,
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )

        self.assertEqual(completed.status_code, 200)
        self.assertTrue(completed.json()["completed"])
        self.assertEqual(completed.json()["test"]["status"], "done")
        self.assertTrue(
            ComprehensionTestCompletion.objects.filter(
                user=self.user,
                test=self.test,
            ).exists()
        )
        self.assertFalse(
            ComprehensionTestCompletion.objects.filter(
                user=self.other_user,
                test=self.test,
            ).exists()
        )

        cleared = self.client.post(
            completion_url,
            {"completed": "0"},
            HTTP_X_REQUESTED_WITH="fetch",
        )

        self.assertEqual(cleared.json()["test"]["status"], "new")
        self.assertFalse(
            ComprehensionTestCompletion.objects.filter(
                user=self.user,
                test=self.test,
            ).exists()
        )

        self.start()
        self.client.post(
            completion_url,
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        active = self.client.post(
            completion_url,
            {"completed": "0"},
            HTTP_X_REQUESTED_WITH="fetch",
        )

        self.assertEqual(active.json()["test"]["status"], "active")

    def test_completion_rejects_invalid_state_mode_and_foreign_history(self):
        completion_url = reverse(
            "study:comprehension_test_completion",
            args=[self.test.slug],
        )
        invalid = self.client.post(
            completion_url,
            {"completed": "yes"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        wrong_mode = self.client.post(
            reverse(
                "study:comprehension_oral_test_completion",
                args=[self.test.slug],
            ),
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        private_test = factories.make_comprehension_test(number=3)
        private_test.is_active = False
        private_test.is_published = False
        private_test.save(update_fields=["is_active", "is_published"])
        factories.make_comprehension_attempt(
            user=self.other_user,
            test=private_test,
        )
        foreign_history = self.client.post(
            reverse(
                "study:comprehension_test_completion",
                args=[private_test.slug],
            ),
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )

        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(
            invalid.json()["error"],
            "État de progression invalide.",
        )
        self.assertEqual(wrong_mode.status_code, 404)
        self.assertEqual(foreign_history.status_code, 404)

    def test_written_batches_follow_available_tests_past_batch_eight(self):
        self.assertEqual(
            self.client.get(
                reverse("study:comprehension_group", args=[9])
            ).status_code,
            404,
        )
        factories.make_comprehension_test(number=41, question_count=1)
        self.assertEqual(self.client.get(reverse("study:comprehension_group", args=[9])).status_code, 200)
        self.assertContains(self.client.get(reverse("study:comprehension_overview")), "Batch 9")

    def test_reset_keeps_reading_bookmarks_and_only_stops_the_current_learners_practice(self):
        attempt = self.start()
        other = factories.make_comprehension_attempt(user=self.other_user, test=self.test)
        self.submit(attempt, 1, "A")
        self.test.explicit_completions.create(user=self.user)
        retry = reverse("study:comprehension_retry", args=[self.test.slug])
        self.assertEqual(self.client.post(retry, {"retry": "1"}, HTTP_X_REQUESTED_WITH="fetch").json()["mode_marked_count"], 3)
        toggle = reverse("study:comprehension_question_study_toggle", args=[self.test.slug, 2])
        self.assertEqual(self.client.post(toggle, {"study": "0"}, HTTP_X_REQUESTED_WITH="fetch").json()["test_marked_count"], 2)
        reset = reverse("study:comprehension_test_completion", args=[self.test.slug])
        response = self.client.post(reset, {"completed": "0", "action": "reset"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.json()["test"]["status"], "new")
        attempt.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(attempt.status, ComprehensionAttemptStatus.ABANDONED)
        self.assertFalse(attempt.counts_for_progress)
        self.assertEqual(attempt.answers.count(), 1)
        self.assertEqual(other.status, ComprehensionAttemptStatus.IN_PROGRESS)
        overview = self.client.get(reverse("study:comprehension_overview"))
        self.assertEqual(overview.context["study_marked_count"], 2)
        self.assertEqual(overview.context["completed_count"], 0)

    def test_oral_library_groups_published_tests_in_fives_with_row_actions(self):
        oral = factories.make_comprehension_test(
            number=1,
            question_count=3,
            mode=ComprehensionMode.ORALE,
        )
        oral_draft = factories.make_comprehension_test(
            number=2,
            question_count=2,
            mode=ComprehensionMode.ORALE,
            is_published=False,
        )
        sixth = factories.make_comprehension_test(number=6, mode=ComprehensionMode.ORALE)
        factories.make_comprehension_attempt(
            user=self.user,
            test=oral,
            answered_questions=1,
        )

        overview = self.client.get(
            reverse("study:comprehension_oral_overview")
        )
        group = self.client.get(
            reverse("study:comprehension_oral_group", args=[1])
        )

        self.assertTemplateUsed(overview, "study/comprehension/partials/comprehension_batch_collection.html")
        self.assertContains(overview, 'data-collection-view-mode="table"')
        self.assertContains(overview, "data-comprehension-batch-group=", count=2)
        self.assertEqual(
            [[slot["number"] for slot in batch["slots"]] for batch in overview.context["groups"]],
            [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10]],
        )
        self.assertEqual(overview.context["groups"][1]["slots"][0]["test"], sixth)
        self.assertContains(overview, "data-comprehension-reset-form", count=2)
        self.assertContains(overview, "data-comprehension-completion-form", count=2)
        self.assertContains(overview, "1/3")
        for page in (overview, group):
            self.assertContains(page, reverse("study:comprehension_oral_start", args=[oral.slug]))
            self.assertContains(page, "Continuer à la question 2")
            self.assertContains(page, reverse("study:listening_simulation", query={"test": oral.slug}))
            self.assertNotContains(page, 'name="action" value="simulation"')
        self.assertContains(
            overview,
            reverse("study:comprehension_oral_test", args=[oral.slug]),
        )
        self.assertNotContains(
            overview,
            reverse("study:comprehension_oral_test", args=[oral_draft.slug]),
        )
        self.assertEqual(len(group.context["group"]["slots"]), 5)
        self.assertEqual(group.context["group_label"], "Batch")
        self.assertContains(group, "Batch 01")
        self.assertContains(
            group,
            reverse("study:comprehension_oral_test", args=[oral.slug]),
        )
        self.assertNotContains(
            group,
            reverse("study:comprehension_oral_test", args=[oral_draft.slug]),
        )

    def test_oral_batch_outside_the_curriculum_is_not_found(self):
        self.assertEqual(
            self.client.get(
                reverse("study:comprehension_oral_group", args=[3])
            ).status_code,
            404,
        )

    def test_unpublished_test_cannot_be_opened_or_started(self):
        detail = self.client.get(
            reverse("study:comprehension_test", args=[self.draft.slug])
        )
        start = self.client.post(
            reverse("study:comprehension_start", args=[self.draft.slug]),
            {"action": "continue"},
        )

        self.assertEqual(detail.status_code, 404)
        self.assertEqual(start.status_code, 404)
        self.assertFalse(
            ComprehensionAttempt.objects.filter(test=self.draft).exists()
        )

    def test_test_page_lists_every_question_before_practice(self):
        response = self.client.get(
            reverse("study:comprehension_test", args=[self.test.slug])
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "study/comprehension/co/test.html")
        self.assertContains(response, 'class="co-index"', count=2)
        self.assertContains(response, "Nouvelle pratique")
        self.assertContains(response, reverse("study:reading_quick_review", args=[self.test.slug]))
        self.assertNotContains(response, "data-co-series")
        for question in self.test.questions.all():
            with self.subTest(question=question.number):
                self.assertContains(response, f'aria-label="Question {question.number}"')
                self.assertContains(response, reverse("study:comprehension_question_marker", args=[self.test.slug, question.number]))
                self.assertContains(
                    response,
                    reverse(
                        "study:comprehension_question_study",
                        args=[self.test.slug, question.number],
                    ),
                )

    def test_study_question_gates_learning_content_without_starting_practice(self):
        question = self.test.questions.get(number=1)
        url = reverse("study:comprehension_question_study", args=[self.test.slug, question.number])
        before = self.client.get(url)
        self.assertTemplateUsed(before, "study/comprehension/co/question.html")
        self.assertContains(before, question.passage_fr)
        self.assertContains(before, question.prompt_fr)
        self.assertNotContains(before, question.passage_en)
        self.assertNotContains(before, question.correct_explanation)
        response = self.client.post(url, {"action": "reveal"})
        self.assertContains(response, question.passage_en)
        self.assertContains(response, question.prompt_en)
        self.assertContains(response, question.correct_explanation)
        self.assertContains(response, "Rationale for B on question 1.")
        self.assertContains(response, "Bonne réponse")
        self.assertContains(response, "Réponse consultée")
        self.assertNotContains(response, "Transcription")
        self.assertNotContains(response, "data-co-audio-reader")
        self.assertFalse(self.test.attempts.exists())

    def test_unpublished_question_cannot_be_studied(self):
        response = self.client.get(
            reverse(
                "study:comprehension_question_study",
                args=[self.draft.slug, 1],
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_quiz_choices_are_immediate_submit_buttons(self):
        attempt = self.start()
        response = self.client.get(
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 1],
            )
        )

        self.assertContains(
            response,
            'class="co-choice" type="submit" name="choice"',
            count=4,
        )
        self.assertContains(response, "Voir la réponse")
        self.assertNotContains(response, "Valider ma réponse")

    def test_start_is_resumable_and_does_not_duplicate_active_attempt(self):
        attempt = self.start()

        second = self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {"action": "continue"},
        )

        self.assertRedirects(
            second,
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 1],
            ),
            fetch_redirect_response=False,
        )
        self.assertEqual(
            ComprehensionAttempt.objects.filter(
                user=self.user,
                test=self.test,
                status=ComprehensionAttemptStatus.IN_PROGRESS,
            ).count(),
            1,
        )

    def test_reading_history_resumes_and_deletes_only_the_selected_practice(self):
        first = self.start()
        self.submit(first, 1, "A")
        start = reverse("study:comprehension_start", args=[self.test.slug])
        self.client.post(start, {"action": "restart"})
        second = self.test.attempts.exclude(pk=first.pk).get()
        detail = reverse("study:comprehension_test", args=[self.test.slug])
        page = self.client.get(detail)
        self.assertEqual(len(page.context["saved_sessions"]), 2)
        self.assertContains(page, "En pause")
        resume = self.client.post(start, {"action": "resume", "attempt_id": first.pk})
        self.assertRedirects(resume, reverse("study:comprehension_question", args=[self.test.slug, first.pk, 2]))
        delete = reverse("study:reading_session_delete", args=[self.test.slug])
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.post(delete, {"simulation": first.pk}).status_code, 404)
        self.client.force_login(self.user)
        self.assertRedirects(self.client.post(delete, {"simulation": second.pk}), detail + "#lv-saved-title")
        self.assertEqual(self.test.attempts.get(), first)
        self.assertEqual(first.answers.count(), 1)

    def test_translation_is_hidden_until_answer_and_submission_is_immutable(self):
        attempt = self.start()
        question = self.test.questions.get(number=1)
        url = reverse(
            "study:comprehension_question",
            args=[self.test.slug, attempt.pk, 1],
        )

        before = self.client.get(url)
        self.assertContains(before, "1 sur 3 · 3 pts")
        self.assertNotContains(before, question.passage_en)
        self.assertNotContains(before, question.choices.get(letter="B").text_en)

        response = self.submit(attempt, 1, "B")
        self.assertRedirects(response, url, fetch_redirect_response=False)
        after = self.client.get(url)
        self.assertContains(after, question.passage_en)
        self.assertContains(after, "Pourquoi pas B ?")
        self.assertContains(after, question.correct_explanation)
        correct_choice = question.choices.get(is_correct=True)
        self.assertContains(after, f"Votre choix : B · Bonne réponse : {correct_choice.letter}")
        self.assertContains(after, correct_choice.text_fr)
        self.assertNotContains(
            after,
            "Bien joué, vous avez repéré l’information essentielle.",
        )
        self.assertContains(after, "Question suivante")

        self.submit(attempt, 1, "A")
        answer = attempt.answers.get(question=question)
        self.assertEqual(answer.selected_choice.letter, "B")
        self.assertFalse(answer.is_correct)

    def test_invalid_or_foreign_choice_is_rejected(self):
        attempt = self.start()
        url = reverse(
            "study:comprehension_question",
            args=[self.test.slug, attempt.pk, 1],
        )
        foreign_choice = self.test.questions.get(number=2).choices.first()

        missing = self.client.post(url, {})
        foreign = self.client.post(url, {"choice": foreign_choice.pk})

        self.assertEqual(missing.status_code, 400)
        self.assertEqual(foreign.status_code, 400)
        self.assertContains(
            missing,
            "Choisissez une réponse",
            status_code=400,
        )
        self.assertEqual(attempt.answers.count(), 0)

    def test_legacy_attempt_does_not_restore_a_deactivated_choice(self):
        attempt = factories.make_comprehension_attempt(
            user=self.user,
            test=self.test,
        )
        question = self.test.questions.get(number=1)
        removed_choice = question.choices.get(letter="D")
        removed_choice.is_active = False
        removed_choice.save(update_fields=["is_active"])
        url = reverse(
            "study:comprehension_question",
            args=[self.test.slug, attempt.pk, 1],
        )

        response = self.client.get(url)
        rejected = self.client.post(
            url,
            {"choice": removed_choice.pk},
        )

        self.assertEqual(len(response.context["choices"]), 3)
        self.assertNotContains(response, removed_choice.text_fr)
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(attempt.answers.count(), 0)

    def test_free_navigation_allows_jumping_and_resume_advances(self):
        attempt = self.start()
        future_url = reverse(
            "study:comprehension_question",
            args=[self.test.slug, attempt.pk, 3],
        )

        future = self.client.get(future_url)
        self.assertEqual(future.status_code, 200)
        self.assertNotContains(future, "is-locked")
        self.assertEqual(len(future.context["navigator"]), 3)
        self.assertTrue(
            all(
                not item["is_answered"]
                for item in future.context["navigator"]
            )
        )

        middle = self.client.get(
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 2],
            )
        )
        self.assertContains(middle, "Passer : Q3")
        self.assertContains(middle, "Question précédente")
        self.assertEqual(attempt.answers.count(), 0)

        self.submit(attempt, 1, "A")
        resume = self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {"action": "continue"},
        )
        self.assertRedirects(
            resume,
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 2],
            ),
            fetch_redirect_response=False,
        )

    def test_completion_scores_results_and_allows_a_retake(self):
        attempt = self.start()
        self.submit(attempt, 1, "A")
        self.submit(attempt, 2, "B")
        final = self.submit(attempt, 3, "A")
        correction_url = (
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 3],
            )
            + "?correction=1"
        )
        result_url = reverse(
            "study:comprehension_results",
            args=[self.test.slug, attempt.pk],
        )

        self.assertRedirects(
            final,
            correction_url,
            fetch_redirect_response=False,
        )
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, ComprehensionAttemptStatus.COMPLETED)
        self.assertEqual(attempt.score, 2)
        self.assertEqual(attempt.total_questions, 3)
        correction = self.client.get(correction_url)
        self.assertContains(correction, "Voir mes résultats")
        results = self.client.get(result_url)
        self.assertContains(results, "2")
        self.assertContains(results, "sur 3")
        self.assertContains(results, "67 %")
        self.assertContains(results, "Score indicatif : <b>6/9 pts</b>")
        self.assertContains(results, "0/3 pts", count=1)
        self.assertNotContains(results, "Niveau estimé")
        self.assertContains(results, "Correction détaillée")
        self.assertContains(results, "Tentative terminée")
        self.assertContains(results, "J’ai terminé ce test")
        self.assertNotContains(results, "Test terminé")
        self.assertEqual(results.context["test"].progress.status, "active")

        retry = self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {"action": "restart"},
        )
        self.assertEqual(retry.status_code, 302)
        self.assertEqual(
            ComprehensionAttempt.objects.filter(
                user=self.user,
                test=self.test,
            ).count(),
            2,
        )

    def test_reading_practice_uses_the_latest_weighted_score_across_views(self):
        self.test = factories.make_comprehension_test(number=3, question_count=39)
        factories.make_comprehension_attempt(
            user=self.user, test=self.test, status=ComprehensionAttemptStatus.COMPLETED, answered_questions=39,
        )
        attempt = self.start()
        for number in range(1, 40):
            self.submit(attempt, number, "A" if number <= 30 else "B")

        results = self.client.get(reverse("study:comprehension_results", args=[self.test.slug, attempt.pk]))
        self.assertContains(results, "Tentative terminée · <b>63 %</b>")
        self.assertContains(results, "Score indicatif : <b>437/699 pts</b>")
        self.assertContains(results, "Niveau estimé : <b>B2</b>")
        self.assertContains(results, "0/33 pts", count=4)
        for url in (reverse("study:comprehension_overview"), reverse("study:comprehension_group", args=[1])):
            table = self.client.get(url)
            self.assertContains(table, '<strong class="co-score--mid">')
            self.assertContains(table, "63 %")
            self.assertContains(table, "437/699")
            self.assertContains(table, "≈ B2")
            self.assertNotContains(table, "699/699")
        history = self.client.get(reverse("study:comprehension_test", args=[self.test.slug]))
        self.assertContains(history, "30/39")
        self.assertContains(history, "63 %")
        self.assertContains(history, "437/699")
        self.assertContains(history, "Niveau estimé : B2")
        self.assertContains(history, "699/699")

    def test_completed_attempt_can_retrain_only_its_wrong_answers(self):
        source = self.start()
        self.submit(source, 1, "B")
        self.submit(source, 2, "A")
        self.submit(source, 3, "B")
        source.refresh_from_db()

        response = self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {
                "action": "errors",
                "attempt_id": source.pk,
            },
        )

        focused = ComprehensionAttempt.objects.exclude(pk=source.pk).get(
            user=self.user,
            test=self.test,
        )
        self.assertRedirects(
            response,
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, focused.pk, 1],
            ),
            fetch_redirect_response=False,
        )
        self.assertEqual(focused.total_questions, 2)
        self.assertEqual(
            [
                question["number"]
                for question in focused.content_snapshot["questions"]
            ],
            [1, 3],
        )
        self.assertEqual(
            focused.content_snapshot["source_attempt_id"],
            source.pk,
        )

        self.submit(focused, 1, "A")
        self.submit(focused, 3, "A")
        focused.refresh_from_db()
        self.assertEqual(focused.score, 2)
        self.assertEqual(focused.total_questions, 2)
        results = self.client.get(
            reverse(
                "study:comprehension_results",
                args=[self.test.slug, focused.pk],
            )
        )
        self.assertTrue(results.context["is_error_practice"])
        self.assertContains(results, "Entraînement ciblé terminé")
        self.assertContains(results, "Score indicatif : <b>6/6 pts</b>")
        self.assertNotContains(results, "Niveau estimé")

    def test_completed_results_keep_the_original_question_and_answer_key(self):
        attempt = self.start()
        self.submit(attempt, 1, "A")
        self.submit(attempt, 2, "A")
        self.submit(attempt, 3, "A")
        question = self.test.questions.get(number=1)
        original_passage = question.passage_fr
        question.passage_fr = "Contenu remplacé après la tentative."
        question.save(update_fields=["passage_fr"])
        question.choices.update(is_correct=False)
        question.choices.filter(letter="B").update(is_correct=True)

        response = self.client.get(
            reverse(
                "study:comprehension_results",
                args=[self.test.slug, attempt.pk],
            )
        )
        first_item = response.context["review_items"][0]

        self.assertEqual(first_item["question"]["passage_fr"], original_passage)
        self.assertEqual(first_item["correct_choice"]["letter"], "A")
        self.assertTrue(first_item["answer"].is_correct)
        self.assertNotContains(response, "Contenu remplacé")

    def test_attempt_keeps_a_question_archived_after_it_started(self):
        attempt = self.start()
        self.submit(attempt, 1, "A")
        self.test.questions.filter(number=2).update(is_active=False)
        stale_url = reverse(
            "study:comprehension_question",
            args=[self.test.slug, attempt.pk, 2],
        )

        response = self.client.get(stale_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["question"]["number"], 2)
        self.assertEqual(response.context["total_questions"], 3)
        attempt.refresh_from_db()
        self.assertEqual(attempt.current_question, 2)

    def test_archived_answer_remains_in_the_attempt_progress_total(self):
        attempt = self.start()
        self.submit(attempt, 1, "A")
        self.test.questions.filter(number=1).update(is_active=False)
        self.submit(attempt, 2, "A")

        response = self.client.get(
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 2],
            )
        )

        self.assertEqual(response.context["answered_count"], 2)
        self.assertEqual(response.context["total_questions"], 3)
        self.assertContains(response, '<progress value="2" max="3" aria-label="Questions terminées">')

    def test_attempt_does_not_shrink_when_remaining_questions_are_archived(self):
        attempt = self.start()
        self.submit(attempt, 1, "A")
        self.test.questions.filter(number__gte=2).update(is_active=False)

        response = self.client.get(
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 2],
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["question"]["number"], 2)
        self.assertEqual(response.context["total_questions"], 3)
        attempt.refresh_from_db()
        self.assertEqual(
            attempt.status,
            ComprehensionAttemptStatus.IN_PROGRESS,
        )
        self.assertEqual(attempt.total_questions, 3)

    def test_submission_uses_the_answer_key_pinned_when_attempt_started(self):
        attempt = self.start()
        question = self.test.questions.get(number=1)
        original_passage = question.passage_fr
        self.client.get(
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 1],
            )
        )
        question.passage_fr = "Passage changed by a later import."
        question.save(update_fields=["passage_fr"])
        question.choices.filter(letter="A").update(is_correct=False)
        question.choices.filter(letter="B").update(is_correct=True)

        response = self.submit(attempt, 1, "A")
        answer = attempt.answers.get(question=question)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(answer.is_correct)
        self.assertEqual(
            answer.question_snapshot["passage_fr"],
            original_passage,
        )
        self.assertEqual(
            next(
                choice["letter"]
                for choice in answer.question_snapshot["choices"]
                if choice["is_correct"]
            ),
            "A",
        )

    def test_newly_imported_question_does_not_enter_an_existing_attempt(self):
        attempt = self.start()
        question = ComprehensionQuestion.objects.create(
            test=self.test,
            content_key="ce:test-1:q04",
            number=4,
            passage_fr="Nouveau passage.",
            passage_en="New passage.",
            prompt_fr="Nouvelle question ?",
            prompt_en="New question?",
        )
        for letter in "ABCD":
            ComprehensionChoice.objects.create(
                question=question,
                letter=letter,
                text_fr=f"Nouveau choix {letter}",
                text_en=f"New choice {letter}",
                is_correct=(letter == "A"),
            )
        self.submit(attempt, 1, "A")
        self.submit(attempt, 2, "A")
        final = self.submit(attempt, 3, "A")

        self.assertIn("?correction=1", final.url)
        attempt.refresh_from_db()
        self.assertEqual(attempt.total_questions, 3)
        correction = self.client.get(final.url)
        self.assertEqual(correction.context["total_questions"], 3)
        self.assertEqual(len(correction.context["navigator"]), 3)

    def test_archived_test_keeps_owned_history_without_dead_retake_action(self):
        attempt = self.start()
        self.submit(attempt, 1, "A")
        self.submit(attempt, 2, "A")
        self.submit(attempt, 3, "A")
        self.test.is_active = False
        self.test.is_published = False
        self.test.save(update_fields=["is_active", "is_published"])

        overview = self.client.get(reverse("study:comprehension_overview"))
        group = self.client.get(
            reverse("study:comprehension_group", args=[1])
        )
        detail = self.client.get(
            reverse("study:comprehension_test", args=[self.test.slug])
        )
        results = self.client.get(
            reverse(
                "study:comprehension_results",
                args=[self.test.slug, attempt.pk],
            )
        )

        self.assertContains(overview, "Historique disponible")
        self.assertContains(group, "Archivé")
        self.assertContains(group, "Voir l’historique")
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Vos résultats précédents")
        self.assertEqual(results.status_code, 200)
        self.assertNotContains(results, "Refaire ce test")
        self.assertContains(results, "ne peut pas être recommencé")

    def test_archived_completion_without_an_attempt_remains_reachable(self):
        self.client.post(
            reverse(
                "study:comprehension_test_completion",
                args=[self.test.slug],
            ),
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        self.test.is_active = False
        self.test.is_published = False
        self.test.save(update_fields=["is_active", "is_published"])

        overview = self.client.get(reverse("study:comprehension_overview"))
        group = self.client.get(
            reverse("study:comprehension_group", args=[1])
        )
        detail = self.client.get(
            reverse("study:comprehension_test", args=[self.test.slug])
        )

        self.assertContains(overview, "Historique disponible")
        self.assertContains(group, self.test.title)
        self.assertContains(group, 'aria-checked="true"')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.context["test"].progress.status, "done")

    def test_unpublished_test_keeps_owned_history_visible(self):
        attempt = self.start()
        self.submit(attempt, 1, "A")
        self.submit(attempt, 2, "A")
        self.submit(attempt, 3, "A")
        self.test.is_published = False
        self.test.save(update_fields=["is_published"])

        overview = self.client.get(reverse("study:comprehension_overview"))
        group = self.client.get(
            reverse("study:comprehension_group", args=[1])
        )

        self.assertContains(overview, "Historique disponible")
        self.assertContains(group, "Indisponible")
        self.assertContains(group, "Voir l’historique")
        self.assertContains(
            group,
            reverse("study:comprehension_test", args=[self.test.slug]),
        )
        self.assertTrue(
            ComprehensionAttempt.objects.filter(pk=attempt.pk).exists()
        )

    def test_attempts_are_private(self):
        attempt = self.start()
        question_url = reverse(
            "study:comprehension_question",
            args=[self.test.slug, attempt.pk, 1],
        )
        result_url = reverse(
            "study:comprehension_results",
            args=[self.test.slug, attempt.pk],
        )
        self.client.force_login(self.other_user)

        self.assertEqual(self.client.get(question_url).status_code, 404)
        self.assertEqual(self.client.get(result_url).status_code, 404)

    def test_account_export_contains_owned_comprehension_progress(self):
        attempt = self.start()
        self.submit(attempt, 1, "A")
        own_completion = ComprehensionTestCompletion.objects.create(
            user=self.user,
            test=self.test,
        )
        ComprehensionTestCompletion.objects.create(
            user=self.other_user,
            test=self.test,
        )

        response = self.client.get(reverse("study:export_account"))
        payload = json.loads(response.content)

        self.assertEqual(payload["version"], ACCOUNT_EXPORT_VERSION)
        self.assertEqual(len(payload["comprehension_attempts"]), 1)
        exported = payload["comprehension_attempts"][0]
        self.assertEqual(exported["test"], self.test.slug)
        self.assertEqual(exported["answers"][0]["selected_choice"], "A")
        self.assertEqual(exported["content_snapshot"], {})
        self.assertEqual(
            payload["comprehension_test_completions"],
            [
                {
                    "test": self.test.slug,
                    "completed_at": own_completion.completed_at.isoformat(
                        timespec="milliseconds"
                    ).replace("+00:00", "Z"),
                }
            ],
        )
        self.assertNotIn("Correct explanation 2.", response.content.decode())

    def test_progress_reset_removes_only_the_current_users_comprehension_data(self):
        self.start()
        other_attempt = factories.make_comprehension_attempt(
            user=self.other_user,
            test=self.test,
        )
        ComprehensionTestCompletion.objects.create(
            user=self.user,
            test=self.test,
        )
        other_completion = ComprehensionTestCompletion.objects.create(
            user=self.other_user,
            test=self.test,
        )

        response = self.client.post(
            reverse("study:reset_progress"),
            {
                "current_pin": "123456",
                "confirmation": "REINITIALISER",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            ComprehensionAttempt.objects.filter(user=self.user).exists()
        )
        self.assertTrue(
            ComprehensionAttempt.objects.filter(pk=other_attempt.pk).exists()
        )
        self.assertFalse(
            ComprehensionTestCompletion.objects.filter(user=self.user).exists()
        )
        self.assertTrue(
            ComprehensionTestCompletion.objects.filter(
                pk=other_completion.pk
            ).exists()
        )


class ReadingSimulationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = factories.make_user("ce-exam")
        notebook = next(t for t in content.load_comprehension_tests() if t.slug == "ce-test-1")
        Command()._import_comprehension_tests([notebook])
        cls.test = ComprehensionTest.objects.get(slug=notebook.slug)
        cls.start = reverse("study:comprehension_start", args=[cls.test.slug])
        cls.setup = reverse("study:reading_simulation", query={"test": cls.test.slug})

    def setUp(self):
        self.client.force_login(self.user)

    def question_url(self, attempt, number):
        return reverse("study:comprehension_question", args=[self.test.slug, attempt.pk, number])

    def test_exam_only_and_practice_only_enforce_the_saved_attempt_type(self):
        access = AccountAccess.objects.create(user=self.user, ce=False, sim_ce=True)
        detail = reverse("study:comprehension_test", args=[self.test.slug])
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.get(reverse("study:offline_test", args=[self.test.slug])).status_code, 404)
        self.assertEqual(self.client.post(self.start, {"action": "continue"}).status_code, 403)
        exam_url = self.client.post(self.start, {"action": "simulation"}).url
        exam = self.test.attempts.get()
        self.assertEqual(self.client.get(exam_url).status_code, 200)
        access.ce, access.sim_ce = True, False
        access.save()
        self.assertNotContains(self.client.get(detail), self.setup)
        self.assertEqual(self.client.post(self.start, {"action": "simulation"}).status_code, 403)
        self.assertEqual(self.client.get(exam_url).status_code, 403)
        self.assertEqual(self.client.post(exam_url, {"action": "finish"}).status_code, 403)
        report = reverse("study:comprehension_results", args=[self.test.slug, exam.pk])
        self.assertEqual(self.client.get(report).status_code, 403)
        delete = reverse("study:reading_session_delete", args=[self.test.slug])
        self.assertEqual(self.client.post(delete, {"simulation": exam.pk}).status_code, 403)
        practice_url = self.client.post(self.start).url
        self.assertNotEqual(practice_url, exam_url)
        self.assertEqual(self.client.get(practice_url).status_code, 200)
        access.ce, access.sim_ce = False, True
        access.save()
        self.assertEqual(self.client.get(practice_url).status_code, 403)
        self.assertEqual(self.client.post(exam_url, {"action": "finish"}).url, report)
        self.assertNotContains(self.client.get(report), "Retour à l’entraînement")

    def test_simulation_only_highlights_follow_the_attempt_not_the_shared_test_path(self):
        practice = self.client.post(self.start).url
        exam = self.client.post(self.start, {"action": "simulation"}).url
        report = self.client.post(exam, {"action": "finish"}).url
        access = AccountAccess.objects.create(user=self.user, ce=False)
        save = reverse("study:annotation_create")
        load = reverse("study:annotations_for_source")
        folder = reverse("study:comprehension_notes", args=["ecrite"])
        selection = {"kind": "highlight", "quote": "Examen", "start_offset": 0, "end_offset": 6}
        self.assertEqual(self.client.post(save, {**selection, "source_path": practice}).status_code, 403)
        self.assertEqual(self.client.post(save, {**selection, "source_path": report}).status_code, 201)
        self.assertEqual(self.client.get(load, {"source_path": report}).json()["highlights"][0]["quote"], "Examen")
        self.assertContains(self.client.get(folder, {"tab": "highlights"}), "Examen")
        access.ce, access.sim_ce = True, False
        access.save()
        self.assertEqual(self.client.get(load, {"source_path": report}).status_code, 403)
        self.assertNotContains(self.client.get(folder, {"tab": "highlights"}), "Examen")

    def test_exam_only_archived_question_returns_to_simulations(self):
        AccountAccess.objects.create(user=self.user, ce=False)
        picker = reverse("study:reading_simulation")
        self.assertNotContains(self.client.get(picker), "À refaire")
        question = self.client.post(self.start, {"action": "simulation"}).url
        ComprehensionTest.objects.filter(pk=self.test.pk).update(is_active=False)
        self.assertRedirects(self.client.get(question), picker)

    def test_filtered_simulation_picker_only_groups_matching_published_tests(self):
        for number in (2, 6, 101):
            factories.make_comprehension_test(number=number)
        factories.make_comprehension_test(number=102, is_published=False)
        page = self.client.get(reverse("study:reading_simulation"), {
            "q": "Test", "etat": "new", "tri": "za",
        }, HTTP_X_REQUESTED_WITH="fetch")
        self.assertContains(page, "data-comprehension-batch-group", count=3)
        self.assertContains(page, "Compréhension écrite · Custom")
        self.assertNotContains(page, "Test 102")
        self.assertEqual([test.number for test in page.context["page"]], [101, 6, 2, 1])

    def test_picker_and_history_keep_exam_separate_from_practice(self):
        oral = factories.make_comprehension_test(mode=ComprehensionMode.ORALE)
        draft = factories.make_comprehension_test(number=2, is_published=False)
        practice = factories.make_comprehension_attempt(user=self.user, test=self.test, answered_questions=2)
        picker = reverse("study:reading_simulation")
        detail = reverse("study:comprehension_test", args=[self.test.slug])
        review = reverse("study:reading_quick_review", args=[self.test.slug])
        self.assertContains(self.client.get(reverse("study:simulation")), f'href="{picker}"')
        listing = self.client.get(picker)
        self.assertEqual(listing.context["active_nav_area"], "simulation")
        self.assertEqual(list(listing.context["page"]), [self.test])
        self.assertContains(listing, "60 min")
        self.assertContains(listing, self.setup)
        self.assertContains(self.client.get(detail), self.setup)
        for test in (oral, draft):
            self.assertEqual(self.client.get(picker, {"test": test.slug}).status_code, 404)
        self.assertNotContains(self.client.get(self.setup), self.question_url(practice, 3))
        self.assertFalse(self.test.attempts.filter(is_simulation=True).exists())

        first = self.client.post(self.start, {"action": "simulation"}).url
        exam = self.test.attempts.get(is_simulation=True)
        self.assertFalse(exam.counts_for_progress)
        self.assertContains(self.client.get(self.setup), first)
        self.assertNotContains(self.client.get(detail), review)
        for url in (self.question_url(practice, 1), review,
                    reverse("study:comprehension_question_study", args=[self.test.slug, 2])):
            self.assertRedirects(self.client.get(url), first, fetch_redirect_response=False)
        self.assertRedirects(self.client.post(self.start, {"action": "restart"}), first, fetch_redirect_response=False)
        report = self.client.post(first, {"action": "finish"}).url
        results = self.client.get(report)
        self.assertContains(results, f'<a href="{picker}">Compréhension écrite</a>', html=True)
        self.assertContains(results, f'<a href="{self.setup}">{self.test.title}</a>', html=True)
        self.assertContains(results, '<strong aria-current="page">Résultats</strong>', html=True)
        self.assertContains(self.client.get(self.setup), report)
        self.assertNotContains(self.client.get(detail), report)
        self.assertRedirects(self.client.post(self.start), self.question_url(practice, 3))
        self.assertEqual(practice.answers.count(), 2)
        delete = reverse("study:reading_session_delete", args=[self.test.slug])
        self.assertRedirects(self.client.post(delete, {"simulation": exam.pk}), self.setup + "#lv-saved-title")
        self.assertEqual(self.test.attempts.get(), practice)

    def test_revisiting_an_answer_keeps_the_correction_hidden_and_scores_the_final_choices(self):
        first = self.client.post(self.start, {"action": "simulation"}).url
        exam = self.test.attempts.get()
        second = self.question_url(exam, 2)
        last = self.question_url(exam, 39)
        question = self.test.questions.get(number=1)
        wrong = question.choices.filter(is_correct=False).first()
        correct = question.choices.get(is_correct=True)
        final = self.test.questions.get(number=39).choices.get(is_correct=True)
        for data in ({"action": "play"}, {"action": "timeout"}, {"action": "reveal"}, {"action": "save"},
                     {"target": "40"}, {"target": "2", "action": "save", "choice": correct.pk},
                     {"target": "2", "action": "finish"}, {"choice": [wrong.pk, correct.pk]}, {"choice": final.pk}):
            self.assertEqual(self.client.post(first, data).status_code, 400)
        self.assertFalse(exam.answers.exists())
        self.assertRedirects(self.client.post(first, {"choice": wrong.pk, "target": 2}), second)
        self.assertRedirects(self.client.post(second, {"target": 1}), first)
        revisited = self.client.get(first + "?correction=1")
        self.assertContains(revisited, f'value="{wrong.pk}" checked')
        self.assertContains(revisited, "Faites connaissance avec des gens du monde entier")
        self.assertEqual(revisited.context["answered_count"], 1)
        for text in ("data-answer-seconds", "data-co-audio-reader", "Voir la réponse", "<mark>",
                     "Traduction anglaise", "meet people from other countries", "Astuces de lecture", "Bonne réponse"):
            self.assertNotContains(revisited, text)
        self.assertRedirects(self.client.post(first, {"choice": correct.pk, "target": 39}), last)
        self.assertEqual(exam.answers.get().selected_choice, correct)
        self.assertRedirects(self.client.post(self.start, {"action": "simulation"}), last)
        self.test.questions.filter(number=2).update(is_active=False)
        report = self.client.post(last, {"choice": final.pk, "action": "finish"}, follow=True)
        self.assertEqual(report.context["attempt"].score, 2)
        self.assertEqual(len(report.context["review_items"]), 39)
        self.assertContains(report, "Simulation terminée · <b>5 %</b>")
        self.assertContains(report, "36/699 pts")
        self.assertContains(report, "37 sans réponse")
        self.assertContains(report, "Question 2, sans réponse")
        self.assertContains(report, "<em>“Faites connaissance avec des gens du monde entier”</em>")
        self.assertContains(report, self.setup)
        self.assertNotContains(report, reverse("study:listening_simulation"))
        self.assertNotContains(report, "Niveau estimé")
        self.client.post(first, {"choice": wrong.pk})
        self.assertEqual(exam.answers.get(question=question).selected_choice, correct)

    def test_reading_clock_survives_resume_and_rejects_late_changes(self):
        first = self.client.post(self.start, {"action": "simulation"}).url
        exam = self.test.attempts.get()
        deadline = exam.started_at + timedelta(minutes=60)
        question = self.test.questions.get(number=1)
        wrong = question.choices.filter(is_correct=False).first()
        for choice in (wrong, question.choices.get(is_correct=True)):
            saved = self.client.post(first, {"action": "save", "choice": choice.pk})
            self.assertEqual(saved.status_code, 204)
            self.assertEqual(exam.answers.get().selected_choice, choice)
        with patch("study.views.comprehension.timezone.now", return_value=deadline - timedelta(seconds=7)):
            resumed = self.client.post(self.start, {"action": "simulation"}, follow=True)
            self.assertEqual(resumed.context["question"]["number"], 1)
            self.assertContains(resumed, 'data-remaining="7"')
            self.assertContains(resumed, "00:07")
        with patch("study.views.comprehension.timezone.now", return_value=deadline):
            report = self.client.post(first, {"choice": wrong.pk, "action": "save"}, follow=True)
        self.assertEqual(report.context["attempt"].completed_at, deadline)
        self.assertContains(report, "3/699 pts")
        self.assertContains(report, "38 sans réponse")
        self.assertContains(self.client.get(reverse("study:reading_quick_review", args=[self.test.slug])), "Quick review")


class ListeningScoreTests(SimpleTestCase):
    def test_estimated_levels_only_apply_to_the_full_listening_scale(self):
        for low, high, level in (
            (0, 100, "A1 non atteint"), (101, 199, "A1"), (200, 299, "A2"),
            (300, 399, "B1"), (400, 499, "B2"), (500, 599, "C1"), (600, 699, "C2"),
        ):
            for points in (low, high):
                with self.subTest(points=points):
                    self.assertEqual(_weighted_practice_score(points, 699)["level"], level)
        partial = _weighted_practice_score(21, 24)
        self.assertEqual(partial["percentage"], 88)
        self.assertNotIn("level", partial)

    def test_practice_color_uses_weighted_points_and_splits_b2_at_450(self):
        for points, level, band in (
            (299, "A2", "low"), (300, "B1", "mid"), (449, "B2", "mid"), (450, "B2", "high"),
        ):
            with self.subTest(points=points):
                score = _weighted_practice_score(points, 699)
                self.assertEqual((score["level"], score["band"]), (level, band))


class OralComprehensionFlowTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("co-learner")
        self.client.force_login(self.user)
        self.notebooks = [t for t in content.load_comprehension_tests() if t.mode == "orale"]
        Command()._import_comprehension_tests(self.notebooks[:1])
        self.test = ComprehensionTest.objects.get(slug="co-test-1")

    def question_url(self, attempt, number):
        return reverse("study:comprehension_oral_question", args=[self.test.slug, attempt.pk, number])

    def test_listening_exam_only_keeps_result_highlights_but_not_practice_links(self):
        access = AccountAccess.objects.create(user=self.user, co=False)
        start = reverse("study:comprehension_oral_start", args=[self.test.slug])
        question = self.client.post(start, {"action": "simulation"}).url
        report = self.client.post(question, {"action": "finish"}).url
        results = self.client.get(report)
        self.assertContains(results, f'href="{reverse("study:listening_simulation")}"')
        self.assertNotContains(results, reverse("study:comprehension_oral_test_vocabulary", args=[self.test.slug]))
        self.assertNotContains(results, "Retour à l’entraînement")
        saved = self.client.post(reverse("study:annotation_create"), {
            "source_path": report, "kind": "highlight", "quote": "Écoute", "start_offset": 0, "end_offset": 6,
        })
        self.assertEqual(saved.status_code, 201)
        load = reverse("study:annotations_for_source", query={"source_path": report})
        folder = reverse("study:comprehension_notes", args=["orale"], query={"tab": "highlights"})
        self.assertEqual(self.client.get(load).json()["highlights"][0]["quote"], "Écoute")
        self.assertContains(self.client.get(folder), "Écoute")
        access.co, access.sim_co = True, False
        access.save()
        self.assertEqual(self.client.get(report).status_code, 403)
        self.assertNotContains(self.client.get(folder), "Écoute")

    def test_simulation_picker_filters_and_sorts_only_the_learners_exam_sessions(self):
        picker = reverse("study:listening_simulation")
        second = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=2)
        tenth = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=10)
        factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=3, question_count=0)
        factories.make_comprehension_test(number=4)
        factories.make_comprehension_attempt(user=self.user, test=second)
        self.client.post(reverse("study:comprehension_oral_test_completion", args=[second.slug]), {"completed": "1"})
        first = self.client.post(reverse("study:comprehension_oral_start", args=[self.test.slug]), {"action": "simulation"})
        self.client.post(first.url, {"action": "finish"})
        self.client.post(reverse("study:comprehension_oral_start", args=[tenth.slug]), {"action": "simulation"})

        def numbers(**filters):
            return [test.number for test in self.client.get(picker, filters).context["page"]]

        self.assertEqual(numbers(tri="az"), [1, 2, 10])
        self.assertEqual(numbers(tri="za"), [10, 2, 1])
        self.assertEqual(numbers(tri="least"), [2, 1, 10])
        self.assertEqual(numbers(tri="recent"), [10, 1, 2])
        self.assertEqual(numbers(etat="new"), [2])
        self.assertEqual(numbers(etat="active"), [10])
        self.assertEqual(numbers(etat="done"), [1])
        self.assertEqual(numbers(q=" TEST 1 ", tri="za"), [10, 1])
        self.assertEqual(numbers(q="10", etat="done"), [])
        self.client.post(reverse("study:comprehension_oral_start", args=[self.test.slug]), {"action": "simulation"})
        active = self.client.get(picker, {"etat": "active", "tri": "recent"})
        self.assertContains(active, "data-comprehension-batch-group", count=2)
        self.assertEqual([(test.number, test.simulation_count) for test in active.context["page"]], [(1, 2), (10, 1)])
        self.assertContains(active, "Dernière séance :", count=2)
        self.assertEqual(numbers(etat="done"), [])
        self.client.force_login(factories.make_user("other-listener"))
        self.assertEqual(numbers(etat="new"), [1, 2, 10])

    def test_simulation_picker_keeps_bookmarks_and_filter_state_for_full_and_partial_results(self):
        picker = reverse("study:listening_simulation")
        retry = reverse("study:comprehension_oral_retry", args=[self.test.slug])
        filtered = f"{picker}?q=Test&etat=retry&tri=za"
        self.assertContains(self.client.get(filtered), "Aucun test ne correspond à ces filtres.")
        self.assertRedirects(self.client.post(retry, {"retry": "1", "next": filtered}), filtered)
        listing = self.client.get(filtered)
        self.assertContains(listing, 'name="retry" value="0"')
        self.assertContains(listing, 'aria-label="Réinitialiser les filtres"')
        self.assertContains(listing, 'aria-sort="descending"')
        self.assertNotContains(listing, 'name="theme"')
        self.assertNotContains(listing, 'name="deduplicate"')
        fragment = self.client.get(filtered, headers={"x-requested-with": "fetch"})
        self.assertContains(fragment, 'id="co-test-results"')
        self.assertContains(fragment, f'aria-label="À refaire : {self.test.title}"')
        self.assertNotContains(fragment, "<html")
        self.client.force_login(factories.make_user("other-listener"))
        self.assertContains(self.client.get(filtered), "Aucun test ne correspond à ces filtres.")

    def test_simulation_pins_one_play_and_one_question_until_early_finish(self):
        start = reverse("study:comprehension_oral_start", args=[self.test.slug])
        practice = factories.make_comprehension_attempt(test=self.test, user=self.user, answered_questions=2)
        picker = reverse("study:listening_simulation")
        hub = self.client.get(reverse("study:simulation"))
        self.assertContains(hub, f'href="{picker}"')
        self.assertNotContains(hub, "TCF Canada · Entraînement")
        Command()._import_comprehension_tests(self.notebooks)
        other = ComprehensionTest.objects.get(slug="co-test-2")
        draft = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=44, is_published=False)
        listing = self.client.get(picker)
        self.assertEqual(listing.context["active_nav_area"], "simulation")
        self.assertContains(listing, start)
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=[other.slug]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-3"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-4"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-5"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-6"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-7"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-8"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-9"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-10"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-11"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-12"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-13"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-14"]))
        self.assertContains(listing, reverse("study:comprehension_oral_start", args=["co-test-15"]))
        self.assertContains(listing, 'rel="next" href="?page=2"')
        self.assertNotContains(listing, draft.slug)
        second_page = self.client.get(picker, {"page": 2})
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-16"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-17"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-18"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-19"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-20"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-21"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-22"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-23"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-24"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-25"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-26"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-27"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-28"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-29"]))
        self.assertContains(second_page, reverse("study:comprehension_oral_start", args=["co-test-30"]))
        self.assertNotContains(second_page, draft.slug)
        self.assertContains(second_page, 'rel="next" href="?page=3"')
        third_page = self.client.get(picker, {"page": 3})
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-31"]))
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-32"]))
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-33"]))
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-34"]))
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-35"]))
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-36"]))
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-37"]))
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-38"]))
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-39"]))
        self.assertContains(third_page, reverse("study:comprehension_oral_start", args=["co-test-40"]))
        self.assertNotContains(third_page, "co-test-101")
        self.assertNotContains(third_page, draft.slug)
        response = self.client.post(start, {"action": "simulation"}, follow=True)
        exam = response.context["attempt"]
        first = self.question_url(exam, 1)
        second = self.question_url(exam, 2)
        results = reverse("study:comprehension_oral_results", args=[self.test.slug, exam.pk])
        self.assertTrue(exam.is_simulation)
        self.assertContains(response, "1 sur 39 · 3 pts")
        batch = self.client.get(reverse("study:comprehension_oral_group", args=[1]))
        setup = reverse("study:listening_simulation", query={"test": self.test.slug})
        self.assertContains(batch, f'href="{setup}"')
        self.assertContains(self.client.get(setup), f'href="{first}"')
        self.assertNotContains(batch, self.question_url(practice, 3))
        self.assertNotContains(batch, reverse("study:listening_quick_review", args=[self.test.slug]))
        self.assertNotContains(response, "anniversaire")
        self.assertNotContains(response, "Voir la réponse")
        self.assertNotContains(response, "data-co-transcript")
        self.assertNotContains(response, "co-map")
        self.assertNotContains(response, "data-eo3-nav")
        self.assertTemplateNotUsed(response, "study/expression/partials/subject_navigation.html")
        self.assertNotContains(self.client.get(reverse("study:comprehension_oral_test", args=[self.test.slug])), "co-track")
        for url in (
            second + "?correction=1", results, self.question_url(practice, 1),
            reverse("study:listening_quick_review", args=[self.test.slug]),
            reverse("study:comprehension_oral_question_study", args=[self.test.slug, 26]) + "?review=1",
        ):
            self.assertRedirects(self.client.get(url), first, fetch_redirect_response=False)
        review = self.client.get(reverse("study:listening_quick_review", args=[other.slug]))
        self.assertNotContains(review, reverse("study:listening_quick_review", args=[self.test.slug]))
        self.assertContains(review, "1 · At the gym")
        self.assertContains(review, "39 · A dispute with a bank")
        self.assertContains(review, "what he <strong>had to</strong> do")
        self.assertRedirects(self.client.post(second, {"action": "finish"}), first, fetch_redirect_response=False)
        choice = self.test.questions.get(number=1).choices.get(letter="C")
        for data in ({"action": "reveal"}, {"action": "play", "choice": choice.pk},
                     {"action": "save", "choice": choice.pk}, {"choice": [choice.pk] * 2}):
            self.assertEqual(self.client.post(first, data).status_code, 400)
        self.assertFalse(exam.answers.exists())
        self.assertEqual(len(self.client.post(first, {"action": "play"}).json()["parts"]), 5)
        self.assertContains(self.client.post(start, {"action": "simulation"}, follow=True), "data-co-played")
        self.assertEqual(self.client.post(first, {"action": "play"}).status_code, 409)
        self.assertRedirects(self.client.post(first, {"choice": choice.pk}), second)
        self.assertRedirects(self.client.post(first, {"action": "finish"}), second)
        self.assertNotContains(self.client.get(second), "data-co-played")
        export = self.client.get(reverse("study:export_account")).json()["comprehension_attempts"]
        saved = next(item for item in export if item["is_simulation"])
        self.assertEqual(saved["content_snapshot"], {})
        self.assertEqual(saved["answers"][0]["selected_choice"], "C")
        self.assertNotIn("is_correct", saved["answers"][0])
        self.assertNotIn("question_snapshot", saved["answers"][0])
        self.assertRedirects(self.client.post(second, {"action": "finish"}), results, fetch_redirect_response=False)
        report = self.client.get(results)
        self.assertContains(report, "38 sans réponse")
        self.assertContains(report, "Simulation terminée · <b>3 %</b>")
        self.assertContains(report, "3/699 pts")
        self.assertNotContains(report, "Niveau estimé")
        self.assertContains(report, "3/3 pts", count=1)
        self.assertContains(report, "0/33 pts", count=4)
        self.assertContains(report, "Q1 — Bon anniversaire, maman !")
        self.assertContains(report, "Question 2, sans réponse")
        self.assertNotContains(report, "Réponse consultée")
        self.assertEqual(report.context["attempt"].score, 1)
        self.assertEqual(exam.answers.get().question_snapshot, {})
        self.assertRedirects(self.client.get(first + "?correction=1"), results, fetch_redirect_response=False)
        self.assertRedirects(self.client.post(start), self.question_url(practice, 3))
        self.assertEqual(practice.answers.count(), 2)
        retake = self.client.post(start, {"action": "simulation"})
        self.assertRedirects(self.client.get(results), retake.url, fetch_redirect_response=False)
        self.client.force_login(factories.make_user("co-other"))
        self.assertEqual(self.client.post(first, {"action": "play"}).status_code, 404)
        self.assertEqual(self.client.get(results).status_code, 404)

    def test_simulation_points_use_original_question_numbers_even_for_a_partial_test(self):
        numbers = [4, 5, 10, 11, 19, 20, 29, 30, 35, 36]
        self.test.questions.exclude(number__in=numbers).update(is_active=False)
        start = reverse("study:comprehension_oral_start", args=[self.test.slug])
        response = self.client.post(start, {"action": "simulation"})
        for number in numbers:
            question = self.test.questions.get(number=number)
            choice = question.choices.filter(is_correct=number in (5, 20, 36)).first()
            response = self.client.post(response.url, {"choice": choice.pk})

        report = self.client.get(response.url)
        self.assertEqual(report.context["attempt"].score, 3)
        self.assertEqual(
            [item["points"] for item in report.context["review_items"]],
            [3, 9, 9, 15, 15, 21, 21, 26, 26, 33],
        )
        self.assertContains(report, "63/178 pts")
        self.assertContains(report, "0/26 pts", count=2)

    def test_simulation_timeout_moves_past_unanswered_questions_in_exam_order(self):
        self.test.questions.exclude(number__in=[1, 3, 5]).update(is_active=False)
        start = reverse("study:comprehension_oral_start", args=[self.test.slug])
        first = self.client.post(start, {"action": "simulation"}).url
        exam = self.test.attempts.get()
        second = self.question_url(exam, 3)
        last = self.question_url(exam, 5)
        timeout = {"action": "timeout"}
        self.assertEqual(self.client.post(first, timeout).status_code, 400)
        self.client.post(first, {"action": "play"})
        self.assertRedirects(self.client.post(first, timeout), second)
        self.assertFalse(exam.answers.exists())
        self.assertRedirects(self.client.post(first, timeout), second, fetch_redirect_response=False)
        self.assertNotContains(self.client.get(second), "data-co-played")

        choice = self.test.questions.get(number=3).choices.get(is_correct=True)
        self.assertRedirects(self.client.post(second, {"choice": choice.pk}), last)
        self.client.post(last, {"action": "play"})
        report = self.client.post(last, timeout, follow=True)
        self.assertEqual(report.context["attempt"].score, 1)
        self.assertContains(report, "2 sans réponse")
        self.assertContains(report, "Question 1, sans réponse")
        self.assertNotContains(report, "Réponse consultée")
        practice = self.client.post(start).url
        self.assertEqual(self.client.post(practice, timeout).status_code, 400)

    def test_simulation_deadline_survives_resume_and_rejects_late_audio_and_answers(self):
        start = reverse("study:comprehension_oral_start", args=[self.test.slug])
        practice = factories.make_comprehension_attempt(test=self.test, user=self.user, answered_questions=2)
        first = self.client.post(start, {"action": "simulation"}, follow=True)
        exam = first.context["attempt"]
        results = reverse("study:comprehension_oral_results", args=[self.test.slug, exam.pk])
        choice = self.test.questions.get(number=1).choices.get(is_correct=True)
        second = self.client.post(self.question_url(exam, 1), {"choice": choice.pk}).url
        deadline = exam.started_at + timedelta(minutes=35)
        with patch("study.views.comprehension.timezone.now", return_value=deadline - timedelta(seconds=7)):
            resumed = self.client.post(start, {"action": "simulation"}, follow=True)
            self.assertContains(resumed, 'data-remaining="7"')
            self.assertContains(resumed, "00:07")
        with patch("study.views.comprehension.timezone.now", return_value=deadline):
            late = self.test.questions.get(number=2).choices.get(is_correct=True)
            self.assertRedirects(self.client.post(second, {"choice": late.pk}), results, fetch_redirect_response=False)
            self.assertRedirects(self.client.post(second, {"action": "play"}), results, fetch_redirect_response=False)
            self.assertRedirects(self.client.post(start), self.question_url(practice, 3))
        exam.refresh_from_db()
        self.assertEqual(exam.completed_at, deadline)
        self.assertFalse(exam.audio_played)
        self.assertEqual(exam.score, 1)
        self.assertEqual(exam.answers.count(), 1)
        self.assertContains(self.client.get(results), "38 sans réponse")

    def test_expired_simulation_no_longer_blocks_the_test_list_or_review(self):
        start = reverse("study:comprehension_oral_start", args=[self.test.slug])
        self.client.post(start, {"action": "simulation"})
        exam = self.test.attempts.get()
        with patch("study.views.comprehension.timezone.now", return_value=exam.started_at + timedelta(hours=1)):
            overview = self.client.get(reverse("study:comprehension_oral_overview"))
            self.assertContains(overview, "Pratique : Test 1")
            self.assertContains(overview, reverse("study:listening_quick_review", args=[self.test.slug]))
            picker = self.client.get(reverse("study:listening_simulation"), {"etat": "done"})
            self.assertEqual(list(picker.context["page"]), [self.test])
        exam.refresh_from_db()
        self.assertEqual(exam.score, 0)
        self.assertEqual(exam.completed_at, exam.started_at + timedelta(minutes=35))

    def test_simulation_finishes_with_last_choice(self):
        self.test.questions.exclude(number__in=[23, 26]).update(is_active=False)
        first = self.client.post(reverse("study:comprehension_oral_start", args=[self.test.slug]), {"action": "simulation"})
        question = self.test.questions.get(number=23)
        self.assertEqual(self.client.post(first.url, {"action": "play"}).json()["parts"],
                         [question.passage_fr, question.prompt_fr])
        last = self.client.post(first.url, {"choice": question.choices.get(is_correct=True).pk})
        page = self.client.get(last.url)
        self.assertContains(page, "Question 26")
        self.assertNotContains(page, "Suivante")
        self.assertNotContains(page, "Le français, une langue vivante")
        final_choice = self.test.questions.get(number=26).choices.get(is_correct=True)
        report = self.client.post(last.url, {"choice": final_choice.pk, "action": "finish"}, follow=True)
        self.assertEqual(report.context["attempt"].score, 2)
        self.assertEqual(report.context["unanswered_count"], 0)
        self.assertContains(report, "Le français, une langue vivante")
        self.assertFalse(self.test.explicit_completions.exists())

    def test_bulk_markers_include_questions_outside_error_practice_and_keep_individual_bookmarks(self):
        start = reverse("study:comprehension_oral_start", args=[self.test.slug])
        detail = reverse("study:comprehension_oral_test", args=[self.test.slug])
        retry = reverse("study:comprehension_oral_retry", args=[self.test.slug])
        done = reverse("study:comprehension_oral_test_completion", args=[self.test.slug])
        individual = reverse("study:comprehension_oral_question_marker", args=[self.test.slug, 39])
        bookmark = reverse("study:comprehension_oral_question_study_toggle", args=[self.test.slug, 38])
        listing = reverse("study:comprehension_oral_study_list")
        other = factories.make_user("co-other")
        source = factories.make_comprehension_attempt(
            user=self.user, test=self.test, status=ComprehensionAttemptStatus.COMPLETED, answered_questions=39,
        )
        source.answers.filter(question__number=1).update(is_correct=False)
        question = self.test.questions.get(number=39)
        ComprehensionQuestionStudy.objects.create(user=self.user, question=question)
        self.assertEqual(self.client.post(individual, {"retry": "1", "completed": "1"}).status_code, 400)
        self.assertEqual(self.client.post(individual, {"retry": "1"}).status_code, 400)
        self.assertEqual(self.client.post(retry, {"retry": ["0", "1"]}).status_code, 400)
        self.client.post(start, {"action": "errors", "attempt_id": source.pk})
        errors = self.client.get(detail)
        self.assertEqual(len(errors.context["questions"]), 1)
        self.assertContains(errors, 'class="co-index"', count=1)
        self.assertContains(errors, "À revoir")
        self.client.post(retry, {"retry": "1"})
        self.client.post(done, {"completed": "1"})
        self.client.post(start, {"action": "restart"})
        rows = self.client.get(detail).context["questions"]
        self.assertEqual(len(rows), 39)
        self.assertTrue(all(row["is_to_study"] and row["question"].explicitly_completed for row in rows))
        self.assertEqual(self.client.get(listing).context["marked_count"], 39)
        self.assertEqual(ComprehensionQuestionStudy.objects.count(), 1)
        removed = self.client.post(bookmark, {"study": "0"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(removed.json()["test_marked_count"], 38)
        self.client.post(individual, {"completed": "0"})
        page = self.client.get(detail)
        self.assertEqual(page.context["test"].study_marked_count, 38)
        rows = page.context["questions"]
        self.assertFalse(rows[-1]["question"].explicitly_completed)
        self.assertFalse(rows[-2]["is_to_study"])
        self.assertTrue(rows[0]["question"].explicitly_completed)
        self.assertTrue(rows[0]["is_to_study"])
        self.client.force_login(other)
        untouched = self.client.get(detail).context["questions"]
        self.assertFalse(any(row["is_to_study"] or row["question"].explicitly_completed for row in untouched))
        self.client.post(bookmark, {"study": "1"})
        self.client.force_login(self.user)
        self.client.post(done, {"completed": "0"})
        self.assertEqual(self.client.get(listing).context["marked_count"], 38)
        self.client.post(retry, {"retry": "0"})
        rows = self.client.get(detail).context["questions"]
        self.assertFalse(any(row["question"].explicitly_completed for row in rows))
        self.assertEqual([row["question"].number for row in rows if row["is_to_study"]], [39])
        self.assertEqual(source.answers.count(), 39)
        self.client.force_login(other)
        self.assertTrue(self.client.get(detail).context["questions"][-2]["is_to_study"])

    def test_oral_test_and_quick_review_navigation_use_available_tests_in_catalogue_order(self):
        previous = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=7)
        previous.order = 0
        previous.save(update_fields=["order"])
        following = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=4)
        ComprehensionAttempt.objects.create(user=factories.make_user("co-other"), test=previous, is_simulation=True)
        factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=2, is_published=False)
        archived = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=3)
        archived.is_active = False
        archived.save(update_fields=["is_active"])
        factories.make_comprehension_test()

        for route in ("study:comprehension_oral_test", "study:listening_quick_review"):
            with self.subTest(route=route):
                urls = [reverse(route, args=[item.slug]) for item in (previous, self.test, following)]
                page = self.client.get(urls[1])
                self.assertTemplateUsed(page, "study/expression/partials/subject_navigation.html", count=2)
                self.assertEqual([choice["url"] for choice in page.context["choices"]], urls)
                self.assertContains(page, f'href="{urls[0]}" rel="prev"', count=2)
                self.assertContains(page, f'href="{urls[2]}" rel="next"', count=2)
        self.assertFalse(ComprehensionAttempt.objects.filter(user=self.user).exists())

    def test_quick_review_preserves_notebook_topics_and_uses_unscored_question_links(self):
        review = self.client.get(reverse("study:listening_quick_review", args=[self.test.slug]))
        self.assertContains(review, f'href="{reverse("study:comprehension_oral_test", args=[self.test.slug])}"')
        self.assertEqual([q.number for q in review.context["questions"]], list(range(1, 40)))
        self.assertContains(review, "26 · French as a living language")
        self.assertContains(review, "<em>il évolue vite</em>")
        self.assertContains(review, "A and C both say <em>maman</em>.")
        url = reverse("study:comprehension_oral_question_study", args=[self.test.slug, 26]) + "?review=1"
        self.assertContains(review, f'href="{url}"')
        page = self.client.get(url)
        self.assertContains(page, "Écoute libre · Sans score")
        self.assertTemplateUsed(page, "study/expression/partials/subject_navigation.html", count=1)
        self.assertContains(page, f'href="{review.wsgi_request.path}#q26"')
        for number in (25, 27):
            adjacent = reverse("study:comprehension_oral_question_study", args=[self.test.slug, number])
            self.assertContains(page, f'href="{adjacent}?review=1"', count=2)
        self.assertFalse(self.test.attempts.exists())
        practice = factories.make_comprehension_attempt(test=self.test, user=self.user)
        self.assertContains(self.client.post(url, {"action": "reveal"}), "Le français, une langue vivante")
        feedback = self.client.post(url, {"action": "reveal"}, headers={"X-Requested-With": "fetch"})
        self.assertContains(feedback, "Le français, une langue vivante")
        self.assertContains(feedback, "Réponse consultée · C")
        self.assertContains(feedback, '?review=1"')
        self.assertNotContains(feedback, "<html")
        self.assertNotContains(feedback, "data-co-audio-reader")
        self.assertFalse(practice.answers.exists())

    def test_fetch_returns_the_saved_correction_and_progress_without_redirecting(self):
        self.test.questions.exclude(number__in=[1, 26]).update(is_active=False)
        start = self.client.post(reverse("study:comprehension_oral_start", args=[self.test.slug]))
        attempt = self.test.attempts.get()
        question = self.test.questions.get(number=26)
        ComprehensionQuestionStudy.objects.create(user=self.user, question=question)
        url = self.question_url(attempt, 26)
        headers = {"X-Requested-With": "fetch"}
        wrong = question.choices.get(letter="B")
        response = self.client.post(url, {"choice": wrong.pk}, headers=headers)

        self.assertContains(response, "Votre choix : B · Bonne réponse : C")
        self.assertEqual(response["Content-Location"], url)
        self.assertContains(response, "Q26 — Le français, une langue vivante")
        self.assertContains(response, 'aria-label="Question 26, terminée, à refaire"')
        self.assertContains(response, "1 / 2")
        self.assertContains(response, f'href="{start.url}" rel="next" aria-label="Question suivante : Q1"')
        for extra in ("<html", "data-co-audio-reader", "data-question-study-button", 'name="choice"'):
            self.assertNotContains(response, extra)
        retry = self.client.post(url, {"action": "reveal"}, headers=headers)
        self.assertContains(retry, "Votre choix : B · Bonne réponse : C")
        self.assertEqual(attempt.answers.get().selected_choice_id, wrong.pk)

        correction_url = start.url + "?correction=1"
        last = self.client.post(start.url, {"action": "reveal"}, headers=headers)
        self.assertEqual(last["Content-Location"], correction_url)
        self.assertContains(last, "Voir mes résultats")
        self.assertContains(last, "2 / 2")
        correct = self.test.questions.get(number=1).choices.get(is_correct=True)
        duplicate = self.client.post(start.url, {"choice": correct.pk}, headers=headers)
        self.assertEqual(duplicate["Content-Location"], correction_url)
        for page in (last, duplicate, self.client.get(correction_url)):
            self.assertContains(page, "Réponse consultée · C · 0 point")
        attempt.refresh_from_db()
        self.assertEqual(attempt.score, 0)
        self.assertEqual(attempt.answers.count(), 2)
        history = self.client.get(reverse("study:comprehension_oral_test", args=[self.test.slug]))
        self.assertContains(history, "0/24")
        self.assertNotContains(history, "Niveau estimé")

    def test_practice_and_results_use_the_same_spoken_replies_from_the_attempt(self):
        self.test.questions.exclude(number=2).update(is_active=False)
        start = self.client.post(reverse("study:comprehension_oral_start", args=[self.test.slug]))
        question = self.test.questions.get(number=2)
        choice = question.choices.get(letter="B")
        correction = self.client.post(start.url, {"choice": choice.pk}, follow=True)
        attempt = correction.context["attempt"]
        self.assertEqual(attempt.answers.get().question_snapshot, {})
        question.choices.update(text_fr="Nouvelle réponse", text_en="New reply")
        results = self.client.get(reverse("study:comprehension_oral_results", args=[self.test.slug, attempt.pk]))
        for page in (correction, results):
            self.assertContains(page, "Votre choix : B · Bonne réponse : A")
            panel = page.content.decode().split("Transcription et traduction</summary>")[1].split("</details>")[0]
            self.assertEqual(panel.count("À midi et demi."), 1)
            self.assertEqual(panel.count("At 12:30 p.m."), 1)
            self.assertNotIn("Nouvelle réponse", panel)
            self.assertNotIn("New reply", panel)

    def test_oral_library_and_test_keep_original_question_numbers(self):
        overview = self.client.get(
            reverse("study:comprehension_oral_overview")
        )
        group = self.client.get(
            reverse("study:comprehension_oral_group", args=[1])
        )
        detail = self.client.get(
            reverse(
                "study:comprehension_oral_test",
                args=[self.test.slug],
            )
        )

        self.assertEqual(overview.status_code, 200)
        self.assertContains(
            overview,
            reverse(
                "study:comprehension_oral_test",
                args=[self.test.slug],
            ),
        )
        self.assertContains(overview, "data-comprehension-batch-group=", count=1)
        self.assertContains(overview, "À venir", count=4)
        for listing in (overview, group):
            self.assertContains(listing, "Test 01")
            self.assertContains(listing, "Test 05")
            self.assertNotContains(listing, "39 questions")
            self.assertContains(listing, reverse("study:listening_quick_review", args=[self.test.slug]))
        self.assertContains(
            group,
            reverse(
                "study:comprehension_oral_test",
                args=[self.test.slug],
            ),
        )
        self.assertContains(detail, "Compréhension orale")
        self.assertNotContains(detail, "questions disponibles")
        self.assertContains(detail, 'aria-label="Questions 1 à 20"')
        self.assertContains(detail, 'aria-label="Questions 21 à 39"')
        self.assertContains(detail, "<strong>01</strong>")
        self.assertContains(detail, "<strong>39</strong>")
        self.assertNotContains(detail, "Q39")
        self.assertNotContains(detail, "À étudier")
        self.assertContains(detail, "data-question-study-button", count=39)
        self.assertContains(detail, 'data-subject-retry-key=', count=1)
        self.assertEqual([item["question"].number for item in detail.context["questions"]], list(range(1, 40)))
        self.assertContains(detail, 'aria-label="Question 1"')
        self.assertContains(detail, "A present for Mum")
        self.assertContains(detail, "Household finances")
        self.assertNotContains(detail, "il évolue vite")
        self.assertNotContains(detail, "Le français, une langue vivante")
        self.assertNotContains(detail, "Étienne")
        self.assertEqual(
            self.client.get(
                reverse(
                    "study:comprehension_test",
                    args=[self.test.slug],
                )
            ).status_code,
            404,
        )

    def test_incomplete_legacy_practice_keeps_its_original_percentage(self):
        attempt = factories.make_comprehension_attempt(
            user=self.user, test=self.test, status=ComprehensionAttemptStatus.COMPLETED, answered_questions=30,
        )
        for url in (
            reverse("study:comprehension_oral_overview"),
            reverse("study:comprehension_oral_test", args=[self.test.slug]),
            reverse("study:comprehension_oral_results", args=[self.test.slug, attempt.pk]),
        ):
            page = self.client.get(url)
            self.assertContains(page, "77 %")
            self.assertNotContains(page, "437/437")
            self.assertNotContains(page, "Niveau estimé")

    def test_table_shows_the_last_finished_practice_not_the_best_or_last_started(self):
        perfect = factories.make_comprehension_attempt(
            user=self.user, test=self.test, status=ComprehensionAttemptStatus.COMPLETED, answered_questions=39,
        )
        resumed = factories.make_comprehension_attempt(
            user=self.user, test=self.test, status=ComprehensionAttemptStatus.COMPLETED, answered_questions=30,
        )
        resumed.started_at = perfect.started_at - timedelta(days=1)
        resumed.save(update_fields=["started_at"])
        ComprehensionAnswer.objects.bulk_create([
            ComprehensionAnswer(attempt=resumed, question=question, is_correct=False)
            for question in self.test.questions.filter(number__gt=30)
        ])
        self.client.post(reverse("study:comprehension_oral_start", args=[self.test.slug]), {"action": "simulation"})
        exam = self.test.attempts.get(is_simulation=True)
        self.client.post(self.question_url(exam, 1), {"action": "finish"})

        for url in (reverse("study:comprehension_oral_overview"), reverse("study:comprehension_oral_group", args=[1])):
            table = self.client.get(url)
            self.assertNotContains(table, "Meilleur score")
            self.assertContains(table, '<strong class="co-score--mid">')
            self.assertContains(table, "63 %")
            self.assertContains(table, "437/699")
            self.assertContains(table, "Niveau estimé : B2")
            self.assertContains(table, "≈ B2")
            self.assertNotContains(table, "699/699")
        history = self.client.get(reverse("study:comprehension_oral_test", args=[self.test.slug]))
        self.assertContains(history, "30/39")
        self.assertContains(history, "63 %")
        self.assertContains(history, "437/699")
        self.assertContains(history, "699/699")
        self.assertContains(history, "Niveau estimé :", count=2)
        report = self.client.get(reverse("study:comprehension_oral_results", args=[self.test.slug, resumed.pk]))
        self.assertContains(report, "63 %")
        self.assertContains(report, "437/699 pts")

    def test_oral_attempt_runs_from_q1_through_q39(self):
        start = self.client.post(
            reverse(
                "study:comprehension_oral_start",
                args=[self.test.slug],
            ),
            {"action": "continue"},
        )
        attempt = ComprehensionAttempt.objects.get(
            user=self.user,
            test=self.test,
        )
        url = self.question_url(attempt, 1)
        self.assertRedirects(start, url, fetch_redirect_response=False)
        first = self.client.get(url)
        self.assertEqual(first.context["position"], 1)
        self.assertContains(first, "1 sur 39 · 3 pts")
        self.assertEqual(first.context["question"]["number"], 1)
        self.assertEqual([q["number"] for q in first.context["navigator"]], list(range(1, 40)))
        self.assertContains(first, 'aria-label="Lecteur audio français"')
        self.assertContains(first, 'class="co-picture"')
        self.assertContains(first, 'data-co-audio-target="dialogue"', count=1)
        self.assertNotContains(first, 'data-co-audio-target="question"')
        self.assertTemplateUsed(first, "study/audio/partials/timed_player.html")
        self.assertNotContains(first, "data-eo3-time")
        self.assertNotContains(first, "data-eo3-seek")
        self.assertNotContains(first, "data-eo3-prepare")
        self.assertNotContains(first, "data-co-prepare")

        for number in range(1, 40):
            question = self.test.questions.get(number=number)
            choice = question.choices.get(is_correct=True)
            response = self.client.post(
                self.question_url(attempt, number),
                {"choice": choice.pk} if number != 23 else {"action": "reveal"},
            )
            if number == 1:
                attempt.refresh_from_db()
                self.assertEqual(attempt.current_question, 2)
                self.assertContains(self.client.get(response.url), "Q1 — Bon anniversaire, maman !")

        attempt.refresh_from_db()
        self.assertEqual(attempt.status, ComprehensionAttemptStatus.COMPLETED)
        self.assertEqual(attempt.current_question, 39)
        self.assertEqual(attempt.total_questions, 39)
        self.assertEqual(attempt.score, 38)
        self.assertFalse(attempt.answers.exclude(question_snapshot={}).exists())
        self.assertRedirects(
            response,
            self.question_url(attempt, 39) + "?correction=1",
            fetch_redirect_response=False,
        )
        self.assertContains(self.client.get(response.url), "Q39 — L’entretien d’évaluation")
        results = self.client.get(
            reverse(
                "study:comprehension_oral_results",
                args=[self.test.slug, attempt.pk],
            )
        )
        self.assertEqual(results.status_code, 200)
        self.assertEqual([item["question"]["number"] for item in results.context["review_items"]], list(range(1, 40)))
        self.assertContains(results, "sur 39")
        self.assertContains(results, "97 %")
        self.assertContains(results, "Score indicatif : <b>678/699 pts</b>")
        self.assertContains(results, "Niveau estimé : <b>C2</b>")
        self.assertContains(results, "0/21 pts", count=1)
        self.assertContains(results, 'data-co-audio-reader', count=39)
        self.assertNotContains(results, "data-eo3-nav")
        self.assertNotContains(results, 'id="co-question-player"')
        self.assertNotContains(results, 'data-co-audio-target="question"')
        self.assertContains(results, 'data-co-audio-text="choice"', count=36)
        self.assertContains(results, 'class="co-picture"', count=1)
        self.assertContains(results, "dont 1 réponse consultée")
        self.assertContains(results, 'aria-label="Question 23, réponse consultée"')
        self.assertNotContains(results, "Pratiquer le vocabulaire")
        retry = self.client.post(
            reverse("study:comprehension_oral_start", args=[self.test.slug]),
            {"action": "errors", "attempt_id": attempt.pk}, follow=True,
        )
        self.assertEqual(retry.context["total_questions"], 1)
        self.assertContains(retry, "Question 23")
        self.assertContains(retry, "À revoir · 1 sur 1 · 21 pts")
        self.assertNotContains(retry, "Deux parents aux fourneaux")
        focused = retry.context["attempt"]
        correct = self.test.questions.get(number=23).choices.get(is_correct=True)
        self.client.post(self.question_url(focused, 23), {"choice": correct.pk})
        report = self.client.get(reverse("study:comprehension_oral_results", args=[self.test.slug, focused.pk]))
        self.assertContains(report, "Score indicatif : <b>21/21 pts</b>")
        self.assertNotContains(report, "Niveau estimé")
        overview = self.client.get(reverse("study:comprehension_oral_overview"))
        self.assertContains(overview, "21/21")
        self.assertNotContains(overview, "678/699")
        self.assertNotContains(overview, "Niveau estimé")
        self.assertNotContains(overview, "co-score--")

    def test_wrong_choice_and_explicit_reveal_pin_distinct_immutable_corrections(self):
        self.client.post(reverse("study:comprehension_oral_start", args=[self.test.slug]))
        attempt = self.test.attempts.get()
        question = self.test.questions.get(number=26)
        title = "Q26 — Le français, une langue vivante"
        url = self.question_url(attempt, 26)
        question.listening = {"title": "Replacement"}
        question.save(update_fields=["listening"])
        before = self.client.get(url)
        self.assertNotContains(before, title)
        self.assertNotContains(before, "Replacement")
        self.assertNotContains(before, "Note de transcription")
        self.assertContains(before, "Voir la transcription")
        self.assertNotContains(before, "Bonne réponse :")
        self.assertNotContains(before, "Autres choix et indices décisifs")
        self.assertContains(before, 'name="choice"', count=4)
        self.assertContains(before, "Voir la réponse")
        self.assertRedirects(
            self.client.get(reverse("study:comprehension_oral_question_study", args=[self.test.slug, 26])),
            url,
        )
        wrong = question.choices.get(letter="B")
        mixed = self.client.post(url, {"action": "reveal", "choice": wrong.pk})
        self.assertEqual(mixed.status_code, 400)
        self.assertFalse(attempt.answers.exists())
        after = self.client.post(url, {"choice": wrong.pk}, follow=True)
        self.assertContains(after, title)
        self.assertContains(after, "Votre choix : B · Bonne réponse : C")
        self.assertContains(after, "English influences French.")
        self.assertContains(after, "Traduction anglaise")
        self.assertContains(after, "Vocabulaire et expressions")
        self.assertContains(after, "Astuces d’écoute")
        self.assertNotContains(after, 'name="choice"')
        self.client.post(url, {"action": "reveal"})
        self.assertEqual(attempt.answers.get().selected_letter, "B")

        last = self.test.questions.get(number=39)
        last_url = self.question_url(attempt, 39)
        revealed = self.client.post(last_url, {"action": "reveal"}, follow=True)
        self.assertContains(revealed, "Q39 — L’entretien d’évaluation")
        self.assertContains(revealed, "Réponse consultée · A · 0 point")
        self.assertEqual(revealed.context["next_number"], 1)
        self.client.post(last_url, {"choice": last.choices.get(is_correct=True).pk})
        answer = attempt.answers.get(question=last)
        self.assertIsNone(answer.selected_choice_id)
        self.assertFalse(answer.is_correct)
        index = self.client.get(reverse("study:comprehension_oral_test", args=[self.test.slug]))
        self.assertNotContains(index, 'data-icon="eye"')
        self.assertNotContains(index, "co-wrong")
        exported = self.client.get(reverse("study:export_account")).json()
        self.assertEqual(exported["comprehension_attempts"][0]["answers"][-1]["selected_choice"], "")

    def test_practice_history_switches_the_saved_attempt_and_deletes_only_its_answers(self):
        start = reverse("study:comprehension_oral_start", args=[self.test.slug])
        detail = reverse("study:comprehension_oral_test", args=[self.test.slug])
        delete = reverse("study:listening_session_delete", args=[self.test.slug])
        question = self.test.questions.get(number=1)
        marker = ComprehensionQuestionStudy.objects.create(user=self.user, question=question)
        completion = ComprehensionTestCompletion.objects.create(user=self.user, test=self.test)
        first = self.client.post(start, follow=True).context["attempt"]
        self.client.post(self.question_url(first, 1), {"choice": question.choices.get(is_correct=True).pk})
        second = self.client.post(start, {"action": "restart"}, follow=True).context["attempt"]
        self.client.post(self.question_url(second, 1), {"action": "reveal"})
        listing = self.client.get(detail)
        self.assertNotContains(listing, "co-right")
        self.assertEqual([row["id"] for row in listing.context["saved_sessions"]], [second.pk, first.pk])
        self.assertContains(listing, "En pause · 1/39")
        self.assertRedirects(
            self.client.post(start, {"action": "resume", "attempt_id": first.pk}),
            self.question_url(first, 2),
        )
        self.assertTrue(first.answers.get().is_correct)
        self.assertIsNone(second.answers.get().selected_choice_id)
        self.assertRedirects(self.client.post(start), self.question_url(first, 2))
        self.assertEqual(self.client.get(delete).status_code, 405)
        self.assertEqual(self.client.post(delete, {"simulation": [first.pk, second.pk]}).status_code, 404)
        self.client.post(delete, {"simulation": second.pk})
        self.assertEqual(list(self.test.attempts.all()), [first])
        self.assertFalse(ComprehensionAnswer.objects.filter(attempt=second).exists())
        marker.refresh_from_db()
        completion.refresh_from_db()

    def test_session_controls_are_scoped_to_the_learner_test_and_mode(self):
        start = reverse("study:comprehension_oral_start", args=[self.test.slug])
        delete = reverse("study:listening_session_delete", args=[self.test.slug])
        setup = reverse("study:listening_simulation", query={"test": self.test.slug})
        other = factories.make_user("second-listener")
        second = factories.make_comprehension_test(mode=ComprehensionMode.ORALE, number=2)
        for test, user in ((self.test, other), (second, self.user)):
            foreign = factories.make_comprehension_attempt(test=test, user=user)
            self.assertEqual(self.client.post(start, {"action": "resume", "attempt_id": foreign.pk}).status_code, 404)
            self.assertEqual(self.client.post(delete, {"simulation": foreign.pk}).status_code, 404)
            foreign.refresh_from_db()
        practice = factories.make_comprehension_attempt(test=self.test, user=self.user, answered_questions=2)
        self.assertFalse(self.client.get(setup).context["saved_sessions"])
        self.assertEqual(self.test.attempts.filter(user=self.user).count(), 1)
        exam = self.client.post(start, {"action": "simulation"}, follow=True).context["attempt"]
        self.client.post(self.question_url(exam, 1), {"action": "play"})
        history = self.client.get(setup)
        self.assertEqual([row["id"] for row in history.context["saved_sessions"]], [exam.pk])
        self.assertNotContains(history, "Résultats")
        self.assertRedirects(
            self.client.post(start, {"action": "resume", "attempt_id": practice.pk}),
            self.question_url(exam, 1),
        )
        self.assertEqual(self.client.post(self.question_url(exam, 1), {"action": "play"}).status_code, 409)
        self.client.post(self.question_url(exam, 1), {"action": "finish"})
        self.assertContains(self.client.get(setup), reverse("study:comprehension_oral_results", args=[self.test.slug, exam.pk]))
        self.assertEqual(self.client.post(start, {"action": "resume", "attempt_id": exam.pk}).status_code, 404)
        self.assertRedirects(self.client.post(delete, {"simulation": exam.pk}), setup + "#lv-saved-title")
        self.assertEqual(practice.answers.count(), 2)
        self.assertFalse(self.client.get(setup).context["saved_sessions"])

    def test_standalone_listening_keeps_the_same_gate_without_starting_an_attempt(self):
        url = reverse("study:comprehension_oral_question_study", args=[self.test.slug, 26])
        self.assertNotContains(self.client.get(url), "Le français, une langue vivante")
        response = self.client.post(url, {"action": "reveal"})
        self.assertContains(response, "Q26 — Le français, une langue vivante")
        self.assertEqual(response.context["previous_number"], 25)
        self.assertEqual(response.context["next_number"], 27)
        self.assertFalse(self.test.attempts.exists())

    def test_inactive_oral_tests_do_not_reappear_in_the_library_or_hub(self):
        factories.make_comprehension_attempt(
            user=self.user,
            test=self.test,
            status=ComprehensionAttemptStatus.COMPLETED,
            answered_questions=39,
        )
        self.test.is_active = False
        self.test.save(update_fields=["is_active"])
        factories.make_comprehension_test(mode="orale", number=2, is_published=False)

        hub = self.client.get(reverse("study:comprehension_hub"))
        overview = self.client.get(
            reverse("study:comprehension_oral_overview")
        )
        group = self.client.get(
            reverse("study:comprehension_oral_group", args=[1])
        )

        self.assertNotContains(hub, reverse("study:comprehension_oral_overview"))
        self.assertContains(hub, 'class="home-destination home-destination--co" aria-disabled="true"')
        self.assertContains(hub, "Parcours en préparation")
        self.assertContains(hub, reverse("study:comprehension_overview"))
        self.assertContains(overview, "Aucun test disponible.")
        self.assertNotContains(overview, "Historique des anciens tests")
        self.assertNotContains(overview, self.test.slug)
        self.assertEqual(group.status_code, 404)

    def test_reset_returns_only_this_learners_test_to_new_without_erasing_history_or_bookmarks(self):
        past = factories.make_comprehension_attempt(
            test=self.test, user=self.user, status=ComprehensionAttemptStatus.COMPLETED, answered_questions=39,
        )
        active = factories.make_comprehension_attempt(test=self.test, user=self.user, answered_questions=1)
        other = factories.make_comprehension_attempt(test=self.test, user=factories.make_user("another-learner"))
        written = factories.make_comprehension_attempt(test=factories.make_comprehension_test(), user=self.user)
        marker = ComprehensionQuestionStudy.objects.create(user=self.user, question=self.test.questions.get(number=3))
        url = reverse("study:comprehension_oral_test_completion", args=[self.test.slug])
        self.client.post(url, {"completed": "1"})
        self.assertEqual(self.client.post(url, {"completed": "1", "action": "reset"}).status_code, 400)
        response = self.client.post(url, {"completed": "0", "action": "reset"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.json()["test"]["status"], "new")
        self.assertFalse(self.test.explicit_completions.exists())
        active.refresh_from_db()
        self.assertEqual(active.status, ComprehensionAttemptStatus.ABANDONED)
        for untouched in (other, written):
            untouched.refresh_from_db()
            self.assertTrue(untouched.counts_for_progress)
            self.assertEqual(untouched.status, ComprehensionAttemptStatus.IN_PROGRESS)
        marker.refresh_from_db()
        self.assertEqual(past.answers.count(), 39)
        exported = self.client.get(reverse("study:export_account")).json()["comprehension_attempts"]
        self.assertCountEqual(
            [(item["status"], item["counts_for_progress"]) for item in exported if item["test"] == self.test.slug],
            [("completed", False), ("abandoned", False)],
        )
        detail = self.client.get(reverse("study:comprehension_oral_test", args=[self.test.slug]))
        self.assertEqual(detail.context["test"].progress.status, "new")
        self.assertEqual([row["id"] for row in detail.context["saved_sessions"]], [active.pk, past.pk])
        self.assertIsNone(detail.context["test"].latest_attempt)
        overview = self.client.get(reverse("study:comprehension_oral_overview"))
        self.assertEqual(overview.context["groups"][0]["progress"].status, "new")
        self.assertNotContains(overview, "co-score--")
        fresh = self.client.post(reverse("study:comprehension_oral_start", args=[self.test.slug]), follow=True)
        self.assertNotEqual(fresh.context["attempt"].pk, active.pk)
        self.assertEqual(fresh.context["question"]["number"], 1)
        self.assertEqual(fresh.context["answered_count"], 0)

    def test_oral_test_uses_the_same_explicit_completion_flow(self):
        completion = self.client.post(
            reverse(
                "study:comprehension_oral_test_completion",
                args=[self.test.slug],
            ),
            {"completed": "1"},
            HTTP_X_REQUESTED_WITH="fetch",
        )
        overview = self.client.get(reverse("study:comprehension_oral_overview"))
        group = self.client.get(
            reverse("study:comprehension_oral_group", args=[1])
        )

        self.assertEqual(completion.status_code, 200)
        self.assertEqual(completion.json()["test"]["status"], "done")
        self.assertTrue(
            ComprehensionTestCompletion.objects.filter(
                user=self.user,
                test=self.test,
            ).exists()
        )
        self.assertEqual(overview.context["groups"][0]["progress"].status, "done")
        self.assertEqual(overview.context["completed_count"], 1)
        self.assertContains(group, 'aria-checked="true"')


class ComprehensionQuestionStudyModelTests(TestCase):
    def test_marker_is_unique_per_user_and_question(self):
        user = factories.make_user("ce-study-unique")
        test = factories.make_comprehension_test()
        question = test.questions.get(number=1)
        ComprehensionQuestionStudy.objects.create(user=user, question=question)

        with self.assertRaises(IntegrityError), transaction.atomic():
            ComprehensionQuestionStudy.objects.create(
                user=user,
                question=question,
            )

    def test_marker_is_private_to_each_learner(self):
        first = factories.make_user("ce-study-first")
        second = factories.make_user("ce-study-second")
        test = factories.make_comprehension_test()
        question = test.questions.get(number=1)
        ComprehensionQuestionStudy.objects.create(user=first, question=question)
        ComprehensionQuestionStudy.objects.create(
            user=second,
            question=question,
        )

        self.assertEqual(
            ComprehensionQuestionStudy.objects.filter(
                question=question,
            ).count(),
            2,
        )
        self.assertEqual(
            ComprehensionQuestionStudy.objects.filter(user=first).count(),
            1,
        )

    def test_marker_reads_as_a_question_level_study_flag(self):
        user = factories.make_user("ce-study-str")
        test = factories.make_comprehension_test()
        marker = ComprehensionQuestionStudy.objects.create(
            user=user,
            question=test.questions.get(number=1),
        )

        self.assertIn("à étudier", str(marker))
        self.assertIn("Q1", str(marker))

    def test_deleting_a_question_clears_its_markers(self):
        user = factories.make_user("ce-study-cascade")
        test = factories.make_comprehension_test()
        question = test.questions.get(number=1)
        ComprehensionQuestionStudy.objects.create(user=user, question=question)

        question.delete()

        self.assertFalse(ComprehensionQuestionStudy.objects.exists())


class ComprehensionQuestionStudyTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("ce-study-learner")
        self.other_user = factories.make_user("ce-study-other")
        self.client.force_login(self.user)
        self.test = factories.make_comprehension_test(question_count=3)
        self.oral_test = factories.make_comprehension_test(
            number=1,
            question_count=2,
            mode=ComprehensionMode.ORALE,
        )

    def toggle(self, test=None, number=1, value="1", route=None, **extra):
        test = test or self.test
        route = route or (
            "study:comprehension_question_study_toggle"
            if test.mode == ComprehensionMode.ECRITE
            else "study:comprehension_oral_question_study_toggle"
        )
        return self.client.post(
            reverse(route, args=[test.slug, number]),
            {"study": value} if value is not None else {},
            **extra,
        )

    def marked_numbers(self, test=None, user=None):
        test = test or self.test
        return sorted(
            ComprehensionQuestionStudy.objects.filter(
                user=user or self.user,
                question__test=test,
            ).values_list("question__number", flat=True)
        )

    def test_written_marker_is_added_and_removed_over_json(self):
        added = self.toggle(value="1", HTTP_X_REQUESTED_WITH="fetch")
        payload = added.json()

        self.assertEqual(added.status_code, 200)
        self.assertTrue(payload["is_to_study"])
        self.assertEqual(payload["mode"], "ecrite")
        self.assertEqual(payload["test_slug"], self.test.slug)
        self.assertEqual(payload["question_number"], 1)
        self.assertEqual(
            payload["question_id"],
            self.test.questions.get(number=1).pk,
        )
        self.assertEqual(payload["mode_marked_count"], 1)
        self.assertEqual(payload["test_marked_count"], 1)
        self.assertEqual(self.marked_numbers(), [1])

        removed = self.toggle(value="0", HTTP_X_REQUESTED_WITH="fetch")

        self.assertFalse(removed.json()["is_to_study"])
        self.assertEqual(removed.json()["mode_marked_count"], 0)
        self.assertEqual(self.marked_numbers(), [])

    def test_oral_marker_is_added_and_removed_over_json(self):
        added = self.toggle(
            test=self.oral_test,
            value="1",
            HTTP_X_REQUESTED_WITH="fetch",
        )

        self.assertEqual(added.json()["mode"], "orale")
        self.assertEqual(added.json()["mode_marked_count"], 1)
        self.assertEqual(self.marked_numbers(self.oral_test), [1])

        self.toggle(
            test=self.oral_test,
            value="0",
            HTTP_X_REQUESTED_WITH="fetch",
        )

        self.assertEqual(self.marked_numbers(self.oral_test), [])

    def test_marking_twice_stays_idempotent(self):
        self.toggle(value="1")
        self.toggle(value="1")
        self.toggle(value="0")
        self.toggle(value="0")

        self.assertEqual(self.marked_numbers(), [])
        self.assertEqual(ComprehensionQuestionStudy.objects.count(), 0)

    def test_invalid_state_is_rejected(self):
        for value in ("", "yes", "2", None):
            with self.subTest(value=value):
                response = self.toggle(value=value)
                self.assertEqual(response.status_code, 400)

        json_response = self.toggle(value="maybe", HTTP_X_REQUESTED_WITH="fetch")

        self.assertEqual(json_response.status_code, 400)
        self.assertIn("error", json_response.json())
        self.assertFalse(ComprehensionQuestionStudy.objects.exists())

    def test_get_requests_are_not_allowed(self):
        response = self.client.get(
            reverse(
                "study:comprehension_question_study_toggle",
                args=[self.test.slug, 1],
            )
        )

        self.assertEqual(response.status_code, 405)

    def test_unknown_question_test_or_mode_is_not_found(self):
        wrong_number = self.toggle(number=99)
        wrong_test = self.client.post(
            reverse(
                "study:comprehension_question_study_toggle",
                args=["unknown-test", 1],
            ),
            {"study": "1"},
        )
        wrong_mode = self.toggle(
            test=self.test,
            number=1,
            route="study:comprehension_oral_question_study_toggle",
        )

        self.assertEqual(wrong_number.status_code, 404)
        self.assertEqual(wrong_test.status_code, 404)
        self.assertEqual(wrong_mode.status_code, 404)
        self.assertFalse(ComprehensionQuestionStudy.objects.exists())

    def test_form_post_returns_to_a_validated_same_origin_page(self):
        target = reverse("study:comprehension_test", args=[self.test.slug])
        response = self.client.post(
            reverse(
                "study:comprehension_question_study_toggle",
                args=[self.test.slug, 1],
            ),
            {"study": "1", "next": target},
        )

        self.assertRedirects(response, target)

    def test_form_post_refuses_an_off_site_next(self):
        response = self.client.post(
            reverse(
                "study:comprehension_question_study_toggle",
                args=[self.test.slug, 2],
            ),
            {"study": "1", "next": "https://evil.example.com/steal"},
        )

        self.assertRedirects(
            response,
            reverse(
                "study:comprehension_question_study",
                args=[self.test.slug, 2],
            ),
        )

    def test_one_learner_cannot_change_another_learners_marker(self):
        question = self.test.questions.get(number=1)
        ComprehensionQuestionStudy.objects.create(
            user=self.other_user,
            question=question,
        )

        self.toggle(value="0", HTTP_X_REQUESTED_WITH="fetch")

        self.assertTrue(
            ComprehensionQuestionStudy.objects.filter(
                user=self.other_user,
                question=question,
            ).exists()
        )
        self.assertFalse(
            ComprehensionQuestionStudy.objects.filter(
                user=self.user,
                question=question,
            ).exists()
        )

    def test_archived_content_can_still_be_unmarked(self):
        question = self.test.questions.get(number=1)
        ComprehensionQuestionStudy.objects.create(
            user=self.user,
            question=question,
        )
        self.test.is_published = False
        self.test.save(update_fields=["is_published"])
        question.is_active = False
        question.save(update_fields=["is_active"])

        response = self.toggle(value="0", HTTP_X_REQUESTED_WITH="fetch")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(ComprehensionQuestionStudy.objects.exists())

    def test_marker_survives_answers_restarts_and_completion(self):
        question = self.test.questions.get(number=1)
        self.toggle(value="1")
        self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {"action": "continue"},
        )
        attempt = ComprehensionAttempt.objects.get(
            user=self.user,
            test=self.test,
            status=ComprehensionAttemptStatus.IN_PROGRESS,
        )
        self.client.post(
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 1],
            ),
            {"choice": question.choices.get(letter="B").pk},
        )
        self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {"action": "restart"},
        )
        self.client.post(
            reverse(
                "study:comprehension_test_completion",
                args=[self.test.slug],
            ),
            {"completed": "1"},
        )

        self.assertTrue(
            ComprehensionQuestionStudy.objects.filter(
                user=self.user,
                question=question,
            ).exists()
        )

    def test_marker_appears_on_every_question_surface(self):
        self.toggle(value="1")
        toggle_url = reverse(
            "study:comprehension_question_study_toggle",
            args=[self.test.slug, 1],
        )

        detail = self.client.get(
            reverse("study:comprehension_test", args=[self.test.slug])
        )
        study = self.client.get(
            reverse(
                "study:comprehension_question_study",
                args=[self.test.slug, 1],
            )
        )

        self.assertContains(detail, toggle_url)
        self.assertContains(detail, 'aria-pressed="true"')
        self.assertTrue(detail.context["questions"][0]["is_to_study"])
        self.assertFalse(detail.context["questions"][1]["is_to_study"])
        self.assertEqual(detail.context["test"].study_marked_count, 1)
        self.assertContains(study, toggle_url)
        self.assertTrue(study.context["is_to_study"])
        self.assertContains(study, "Retirer de l’étude")

    def test_every_marker_form_carries_a_csrf_token(self):
        self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {"action": "continue"},
        )
        attempt = ComprehensionAttempt.objects.get(
            user=self.user,
            test=self.test,
            status=ComprehensionAttemptStatus.IN_PROGRESS,
        )
        for number in (1, 2, 3):
            self.client.post(
                reverse(
                    "study:comprehension_question",
                    args=[self.test.slug, attempt.pk, number],
                ),
                {
                    "choice": self.test.questions.get(number=number)
                    .choices.get(letter="A")
                    .pk
                },
            )
        ComprehensionQuestionStudy.objects.create(
            user=self.user,
            question=self.test.questions.get(number=1),
        )
        urls = [
            reverse("study:comprehension_test", args=[self.test.slug]),
            reverse(
                "study:comprehension_question_study",
                args=[self.test.slug, 1],
            ),
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 1],
            )
            + "?correction=1",
            reverse(
                "study:comprehension_results",
                args=[self.test.slug, attempt.pk],
            ),
            reverse("study:comprehension_study_list"),
        ]

        for url in urls:
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                marker_forms = re.findall(
                    r"<form[^>]*data-question-study-form.*?</form>",
                    html,
                    re.S,
                )
                self.assertTrue(marker_forms)
                for form in marker_forms:
                    self.assertIn("csrfmiddlewaretoken", form)

    def test_marker_appears_on_the_attempt_navigator_and_results(self):
        self.toggle(value="1")
        self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {"action": "continue"},
        )
        attempt = ComprehensionAttempt.objects.get(
            user=self.user,
            test=self.test,
            status=ComprehensionAttemptStatus.IN_PROGRESS,
        )
        question = self.client.get(
            reverse(
                "study:comprehension_question",
                args=[self.test.slug, attempt.pk, 1],
            )
        )

        self.assertTrue(question.context["is_to_study"])
        self.assertTrue(question.context["navigator"][0]["is_to_study"])
        self.assertFalse(question.context["navigator"][1]["is_to_study"])
        self.assertContains(
            question,
            reverse(
                "study:comprehension_question_study_toggle",
                args=[self.test.slug, 1],
            ),
        )
        self.assertContains(question, "is-to-study")

        for number in (1, 2, 3):
            self.client.post(
                reverse(
                    "study:comprehension_question",
                    args=[self.test.slug, attempt.pk, number],
                ),
                {
                    "choice": self.test.questions.get(number=number)
                    .choices.get(letter="A")
                    .pk
                },
            )
        results = self.client.get(
            reverse(
                "study:comprehension_results",
                args=[self.test.slug, attempt.pk],
            )
        )

        self.assertTrue(results.context["review_items"][0]["is_to_study"])
        self.assertFalse(results.context["review_items"][1]["is_to_study"])
        self.assertContains(
            results,
            reverse(
                "study:comprehension_question_study_toggle",
                args=[self.test.slug, 3],
            ),
        )

    def test_attempt_and_test_pages_keep_marker_forms_unnested(self):
        self.client.post(
            reverse("study:comprehension_start", args=[self.test.slug]),
            {"action": "continue"},
        )
        attempt = ComprehensionAttempt.objects.get(
            user=self.user,
            test=self.test,
            status=ComprehensionAttemptStatus.IN_PROGRESS,
        )
        pages = [
            self.client.get(
                reverse("study:comprehension_test", args=[self.test.slug])
            ),
            self.client.get(
                reverse(
                    "study:comprehension_question",
                    args=[self.test.slug, attempt.pk, 1],
                )
            ),
            self.client.get(
                reverse(
                    "study:comprehension_question_study",
                    args=[self.test.slug, 1],
                )
            ),
        ]

        for page in pages:
            with self.subTest(page=page.request["PATH_INFO"]):
                html = page.content.decode()
                self.assertNotRegex(
                    html,
                    re.compile(r"<form[^>]*>(?:(?!</form>).)*<form", re.S),
                )
                self.assertNotRegex(
                    html,
                    re.compile(r"<a\b[^>]*>(?:(?!</a>).)*<form", re.S),
                )

    def test_overviews_expose_the_marked_count_without_extra_queries(self):
        self.toggle(value="1")
        self.toggle(number=2, value="1")
        self.toggle(test=self.oral_test, value="1")

        written = self.client.get(reverse("study:comprehension_overview"))
        oral = self.client.get(reverse("study:comprehension_oral_overview"))

        self.assertEqual(written.context["study_marked_count"], 2)
        self.assertEqual(oral.context["study_marked_count"], 1)
        self.assertContains(written, "Questions à étudier")
        self.assertContains(
            written,
            reverse("study:comprehension_study_list"),
        )
        self.assertContains(
            oral,
            reverse("study:comprehension_oral_study_list"),
        )

    def test_overview_query_count_does_not_grow_with_more_tests(self):
        self.client.get(reverse("study:comprehension_overview"))
        with self.assertNumQueries(5):
            self.client.get(reverse("study:comprehension_overview"))

        for number in range(3, 8):
            extra = factories.make_comprehension_test(
                number=number,
                question_count=3,
            )
            ComprehensionQuestionStudy.objects.create(
                user=self.user,
                question=extra.questions.get(number=1),
            )

        with self.assertNumQueries(5):
            self.client.get(reverse("study:comprehension_overview"))

    def test_test_detail_loads_markers_in_one_query(self):
        for number in (1, 2, 3):
            ComprehensionQuestionStudy.objects.create(
                user=self.user,
                question=self.test.questions.get(number=number),
            )
        url = reverse("study:comprehension_test", args=[self.test.slug])
        self.client.get(url)

        expected = 4 if connection.vendor == "postgresql" else 5
        with self.assertNumQueries(expected):
            response = self.client.get(url)

        self.assertEqual(
            [item["is_to_study"] for item in response.context["questions"]],
            [True, True, True],
        )

        larger = factories.make_comprehension_test(
            number=3,
            question_count=12,
        )
        for number in range(1, 13):
            ComprehensionQuestionStudy.objects.create(
                user=self.user,
                question=larger.questions.get(number=number),
            )
        larger_url = reverse("study:comprehension_test", args=[larger.slug])
        self.client.get(larger_url)

        with self.assertNumQueries(expected):
            larger_response = self.client.get(larger_url)

        self.assertEqual(
            [
                item["is_to_study"]
                for item in larger_response.context["questions"]
            ],
            [True] * 12,
        )


class ComprehensionStudyListTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("ce-list-learner")
        self.other_user = factories.make_user("ce-list-other")
        self.client.force_login(self.user)
        self.first = factories.make_comprehension_test(
            number=1,
            question_count=3,
        )
        self.second = factories.make_comprehension_test(
            number=2,
            question_count=3,
        )
        self.oral = factories.make_comprehension_test(
            number=1,
            question_count=3,
            mode=ComprehensionMode.ORALE,
        )

    def mark(self, test, number, user=None):
        return ComprehensionQuestionStudy.objects.create(
            user=user or self.user,
            question=test.questions.get(number=number),
        )

    def miss(self, attempt, number):
        question = attempt.test.questions.get(number=number)
        attempt.answers.create(question=question, selected_choice=question.choices.get(letter="B"), is_correct=False)

    def test_errors_keep_each_missed_question_once_across_tests_and_resets(self):
        first = factories.make_comprehension_attempt(user=self.user, test=self.first)
        self.miss(first, 3)
        self.miss(first, 1)
        self.client.post(reverse("study:comprehension_test_completion", args=[self.first.slug]), {
            "completed": "0", "action": "reset",
        })
        retry = factories.make_comprehension_attempt(user=self.user, test=self.first, answered_questions=1)
        retry.answers.create(question=self.first.questions.get(number=2), is_correct=False)
        self.miss(retry, 3)
        self.miss(factories.make_comprehension_attempt(user=self.user, test=self.second), 1)
        self.miss(factories.make_comprehension_attempt(user=self.other_user, test=self.second), 2)
        self.miss(factories.make_comprehension_attempt(user=self.user, test=self.oral), 2)
        self.mark(self.first, 3)

        url = reverse("study:comprehension_error_list")
        overview = self.client.get(reverse("study:comprehension_overview"))
        self.assertContains(overview, url)
        self.assertEqual(overview.context["error_count"], 3)
        self.assertEqual(overview.context["study_marked_count"], 1)
        with self.assertNumQueries(3):
            listing = self.client.get(url)
        self.assertEqual(listing.context["error_count"], 3)
        self.assertContains(listing, 'class="co-index"', count=2)
        groups = listing.context["groups"]
        self.assertEqual([group["test"] for group in groups], [self.first, self.second])
        self.assertEqual(
            [(item["question"].number, item["question"].error_count, item["is_to_study"])
             for group in groups for item in group["items"]],
            [(1, 1, False), (3, 2, True), (1, 1, False)],
        )
        self.assertNotContains(listing, "Passage français")
        self.assertEqual(self.client.get(reverse("study:comprehension_study_list")).context["marked_count"], 1)
        oral = self.client.get(reverse("study:comprehension_oral_error_list"))
        self.assertEqual(oral.context["error_count"], 1)
        self.assertContains(oral, reverse("study:comprehension_oral_question_study", args=[self.oral.slug, 2]))

    def test_simulation_errors_and_topics_are_hidden_until_the_exam_ends(self):
        question = self.mark(self.first, 1).question
        question.listening = {"reading": {"topic": "Open house"}}
        question.save(update_fields=["listening"])
        exam = self.first.attempts.create(user=self.user, is_simulation=True, counts_for_progress=False)
        self.miss(exam, 1)
        url = reverse("study:comprehension_error_list")
        self.assertContains(self.client.get(url), "Aucune erreur pour le moment")
        self.assertEqual(self.client.get(reverse("study:comprehension_overview")).context["error_count"], 0)
        self.assertNotContains(self.client.get(reverse("study:comprehension_study_list")), "Open house")

        exam.status = ComprehensionAttemptStatus.COMPLETED
        exam.save(update_fields=["status"])
        listing = self.client.get(url)
        self.assertContains(listing, "Open house")
        self.assertEqual(listing.context["error_count"], 1)
        question.is_active = False
        question.save(update_fields=["is_active"])
        archived = self.client.get(url)
        self.assertContains(archived, "Indisponible")
        self.assertNotContains(archived, "Open house")
        self.assertNotContains(archived, 'href="%s"' % reverse(
            "study:comprehension_question_study", args=[self.first.slug, 1],
        ))

    def test_empty_state_links_back_to_the_mode_overview(self):
        response = self.client.get(reverse("study:comprehension_study_list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["marked_count"], 0)
        self.assertEqual(response.context["groups"], [])
        self.assertContains(response, "Aucune question à étudier")
        self.assertContains(
            response,
            reverse("study:comprehension_overview"),
        )

    def test_list_groups_by_test_and_orders_by_question_number(self):
        self.mark(self.second, 2)
        self.mark(self.first, 3)
        self.mark(self.first, 1)

        response = self.client.get(reverse("study:comprehension_study_list"))
        groups = response.context["groups"]

        self.assertContains(response, 'class="co-index"', count=2)
        self.assertEqual(response.context["marked_count"], 3)
        self.assertEqual(
            [group["test"].slug for group in groups],
            [self.first.slug, self.second.slug],
        )
        self.assertEqual(
            [item["question"].number for item in groups[0]["items"]],
            [1, 3],
        )
        self.assertEqual(
            groups[0]["items"][0]["study_url"],
            reverse(
                "study:comprehension_question_study",
                args=[self.first.slug, 1],
            ),
        )
        self.assertContains(response, "Étudier la question 1")
        self.assertNotContains(response, "Passage français 1.")

    def test_lists_are_scoped_to_one_mode(self):
        self.mark(self.first, 1)
        self.mark(self.oral, 2)
        self.mark(self.oral, 1)

        written = self.client.get(reverse("study:comprehension_study_list"))
        oral = self.client.get(
            reverse("study:comprehension_oral_study_list")
        )

        self.assertEqual(written.context["marked_count"], 1)
        self.assertEqual(oral.context["marked_count"], 2)
        self.assertEqual([item["question"].number for item in oral.context["groups"][0]["items"]], [1, 2])
        self.assertEqual(
            written.context["groups"][0]["test"].slug,
            self.first.slug,
        )
        self.assertEqual(
            oral.context["groups"][0]["test"].slug,
            self.oral.slug,
        )

    def test_list_only_shows_the_signed_in_learners_markers(self):
        self.mark(self.first, 1)
        self.mark(self.second, 1, user=self.other_user)

        response = self.client.get(reverse("study:comprehension_study_list"))

        self.assertEqual(response.context["marked_count"], 1)
        self.assertEqual(
            response.context["groups"][0]["test"].slug,
            self.first.slug,
        )
        self.assertNotContains(
            response,
            reverse("study:comprehension_test", args=[self.second.slug]),
        )

    def test_hero_count_matches_the_list_for_archived_tests(self):
        self.mark(self.first, 1)
        self.mark(self.second, 1)
        self.second.is_active = False
        self.second.save(update_fields=["is_active"])

        overview = self.client.get(reverse("study:comprehension_overview"))
        listing = self.client.get(reverse("study:comprehension_study_list"))

        self.assertEqual(overview.context["study_marked_count"], 2)
        self.assertEqual(
            listing.context["marked_count"],
            overview.context["study_marked_count"],
        )

    def test_archived_items_are_kept_but_not_linkable(self):
        self.mark(self.first, 1)
        self.mark(self.second, 1)
        self.first.is_published = False
        self.first.save(update_fields=["is_published"])
        question = self.second.questions.get(number=1)
        question.is_active = False
        question.save(update_fields=["is_active"])

        response = self.client.get(reverse("study:comprehension_study_list"))
        groups = response.context["groups"]

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["marked_count"], 2)
        self.assertFalse(groups[0]["is_available"])
        self.assertEqual(groups[0]["items"][0]["study_url"], "")
        self.assertTrue(groups[1]["is_available"])
        self.assertFalse(groups[1]["items"][0]["is_available"])
        self.assertContains(response, "Indisponible")
        self.assertNotContains(
            response,
            'href="{}"'.format(
                reverse(
                    "study:comprehension_question_study",
                    args=[self.first.slug, 1],
                )
            ),
        )

    def test_removing_from_the_list_returns_to_the_list(self):
        self.mark(self.first, 1)
        target = reverse("study:comprehension_study_list")

        response = self.client.post(
            reverse(
                "study:comprehension_question_study_toggle",
                args=[self.first.slug, 1],
            ),
            {"study": "0", "next": target},
        )

        self.assertRedirects(response, target)
        self.assertFalse(ComprehensionQuestionStudy.objects.exists())
        self.assertEqual(
            self.client.get(target).context["marked_count"],
            0,
        )

    def test_list_query_count_does_not_grow_with_the_number_of_markers(self):
        self.mark(self.first, 1)
        url = reverse("study:comprehension_study_list")
        self.client.get(url)

        with self.assertNumQueries(3):
            self.client.get(url)

        self.mark(self.first, 2)
        self.mark(self.first, 3)
        self.mark(self.second, 1)
        self.mark(self.second, 2)

        with self.assertNumQueries(3):
            response = self.client.get(url)

        self.assertEqual(response.context["marked_count"], 5)


class ComprehensionQuestionStudyAccountTests(TestCase):
    def setUp(self):
        self.user = factories.make_user("ce-study-account")
        self.other_user = factories.make_user("ce-study-account-other")
        self.client.force_login(self.user)
        self.test = factories.make_comprehension_test(question_count=3)
        self.oral_test = factories.make_comprehension_test(
            number=1,
            question_count=2,
            mode=ComprehensionMode.ORALE,
        )

    def test_export_lists_markers_with_stable_content_keys(self):
        written = self.test.questions.get(number=2)
        oral = self.oral_test.questions.get(number=1)
        first = ComprehensionQuestionStudy.objects.create(
            user=self.user,
            question=written,
        )
        second = ComprehensionQuestionStudy.objects.create(
            user=self.user,
            question=oral,
        )
        ComprehensionQuestionStudy.objects.create(
            user=self.other_user,
            question=self.test.questions.get(number=1),
        )

        payload = json.loads(
            self.client.get(reverse("study:export_account")).content
        )

        self.assertEqual(payload["version"], ACCOUNT_EXPORT_VERSION)
        self.assertEqual(
            payload["comprehension_question_studies"],
            [
                {
                    "question_key": written.content_key,
                    "test": self.test.slug,
                    "mode": "ecrite",
                    "created_at": first.created_at.isoformat(
                        timespec="milliseconds"
                    ).replace("+00:00", "Z"),
                },
                {
                    "question_key": oral.content_key,
                    "test": self.oral_test.slug,
                    "mode": "orale",
                    "created_at": second.created_at.isoformat(
                        timespec="milliseconds"
                    ).replace("+00:00", "Z"),
                },
            ],
        )

    def test_reset_removes_only_the_current_learners_markers(self):
        ComprehensionQuestionStudy.objects.create(
            user=self.user,
            question=self.test.questions.get(number=1),
        )
        kept = ComprehensionQuestionStudy.objects.create(
            user=self.other_user,
            question=self.test.questions.get(number=1),
        )

        response = self.client.post(
            reverse("study:reset_progress"),
            {
                "current_pin": "123456",
                "confirmation": "REINITIALISER",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            ComprehensionQuestionStudy.objects.filter(
                user=self.user,
            ).exists()
        )
        self.assertTrue(
            ComprehensionQuestionStudy.objects.filter(pk=kept.pk).exists()
        )

    def test_account_deletion_cascades_to_markers(self):
        ComprehensionQuestionStudy.objects.create(
            user=self.user,
            question=self.test.questions.get(number=1),
        )
        kept = ComprehensionQuestionStudy.objects.create(
            user=self.other_user,
            question=self.test.questions.get(number=2),
        )

        response = self.client.post(
            reverse("study:delete_account"),
            {
                "current_pin": "123456",
                "username_confirmation": self.user.get_username(),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            list(ComprehensionQuestionStudy.objects.values_list("pk", flat=True)),
            [kept.pk],
        )
