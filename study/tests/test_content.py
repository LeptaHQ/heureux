"""Validation tests for the bundled phrase bank."""

from __future__ import annotations

import csv
import json
import re
import tempfile
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase
from django.urls import reverse

from study.catalogue import loader as content


# Keep the corpus check limited to constructions audited as subjunctive.
CLEAR_SUBJUNCTIVE_MARKER = re.compile(
    r"(?:"
    r"\b(?:à condition|à moins|avant|bien|pour|sans|jusqu'à ce) "
    r"qu(?:e\b|['’])"
    r"|\bil (?:ne )?faut(?: aussi| donc| pas| seulement| surtout)? "
    r"qu(?:e\b|['’])"
    r"|\bil (?:est|serait|semble)(?: donc)? "
    r"(?:important|essentiel|juste|logique|normal|rare) qu(?:e\b|['’])"
    r"|\bil (?:se peut|suffit) qu(?:e\b|['’])"
    r"|\b(?:le plus important|le risque) est qu(?:e\b|['’])"
    r"|\b(?:accepter|garantissent pas) qu(?:e\b|['’])"
    r"|\bje ne pense pas qu(?:e\b|['’])"
    r"|\bje comprends que certaines personnes aient\b"
    r"|\bcomprendre que certaines personnes veuillent\b"
    r"|\bqu(?:el|elle|els|elles) qu(?:e\b|['’])"
    r"|\bqui que ce soit\b"
    r"|\bqu['’]il (?:s['’]agisse|soit motivé)"
    r"|\bun (?:système qui prenne|revenu qui permette)"
    r")",
    re.IGNORECASE,
)


class AppCopyTests(SimpleTestCase):
    def test_user_facing_sources_omit_exam_brand_acronyms(self):
        project_root = Path(__file__).resolve().parents[2]
        roots = (project_root / "study", project_root / "templates")
        suffixes = {
            ".css",
            ".html",
            ".js",
            ".json",
            ".md",
            ".py",
            ".tsv",
            ".txt",
        }
        forbidden = ("T" + "CF", "T" + "EF")
        exam_specific_sources = {
            project_root / "study/content/expression/eo/tache_2/EDITORIAL_PLAYBOOK.md",
            project_root / "study/content/expression/ee/tache_1/ai_examiner_prompt.md",
            project_root / "study/content/expression/ee/tache_2/ai_examiner_prompt.md",
            project_root / "study/content/expression/ee/tache_3/ai_examiner_prompt.md",
        }
        # Curriculum citations/lessons and internal audit records are not app
        # branding. Keep production templates, static assets and expression banks
        # covered; only these exact course disclaimers may name the exam.
        excluded_roots = (
            project_root / "study/tests",
            project_root / "study/content/learning",
        )
        approved_disclaimers = {
            project_root / "study/templates/study/learning/course_attempt.html": (
                "Not CEFR/TCF certification."
            ),
            project_root / "study/templates/study/learning/course_practice.html": (
                "These bounded exercises are not CEFR/TCF certification "
                "or a prediction of NCLC scores."
            ),
        }
        pattern = re.compile(
            r"\b(?:" + "|".join(re.escape(item) for item in forbidden) + r")\b",
            re.IGNORECASE,
        )
        violations = []

        for root in roots:
            for path in root.rglob("*"):
                if (
                    path.suffix.lower() not in suffixes
                    or path in exam_specific_sources
                    or any(path.is_relative_to(excluded) for excluded in excluded_roots)
                ):
                    continue
                text = path.read_text(encoding="utf-8")
                if disclaimer := approved_disclaimers.get(path):
                    self.assertEqual(text.count(disclaimer), 1, path)
                    text = text.replace(disclaimer, "", 1)
                text = re.sub(r"https?://[^\"'\s>]+", "", text)
                if match := pattern.search(text):
                    violations.append(
                        f"{path.relative_to(project_root)}: {match.group(0)}"
                    )

        self.assertEqual(violations, [])


class _SubjectLinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == "a" and "subject-table-row-link" in attributes.get("class", "").split():
            self.links.append(attributes)


class SubjectNavigationTemplateTests(SimpleTestCase):
    def assert_subject_links(self, rendered, expected_urls):
        parser = _SubjectLinkParser()
        parser.feed(rendered)
        self.assertEqual(len(parser.links), len(expected_urls))
        self.assertEqual({link["href"] for link in parser.links}, set(expected_urls))
        for link in parser.links:
            self.assertEqual(link.get("target"), "_blank")
            self.assertEqual(set(link.get("rel", "").split()), {"noopener", "noreferrer"})

    def test_detail_navigation_stays_in_the_current_tab(self):
        rendered = render_to_string(
            "study/expression/partials/subject_navigation.html",
            {
                "position": 2,
                "total": 3,
                "previous_url": "/sujets/1/",
                "previous_title": "Premier sujet",
                "next_url": "/sujets/3/",
                "next_title": "Dernier sujet",
            },
        )
        links = re.findall(r'<a class="prompt-nav__link[^"]*"[^>]*>', rendered)
        self.assertEqual(len(links), 2)
        self.assertTrue(all('target="_blank"' not in link for link in links))

        templates = (
            Path(__file__).resolve().parents[2] / "study/templates"
        )
        for name in (
            "study/expression/eo/tache_2/partials/tache_two_subject_navigation.html",
            "study/expression/partials/prompt_navigation.html",
            "study/expression/ee/partials/writing_sujet_navigation.html",
            "study/expression/ee/formulations/partials/formulation_navigation.html",
        ):
            with self.subTest(template=name):
                source = (templates / name).read_text(encoding="utf-8")
                self.assertIn(
                    '{% include "study/expression/partials/subject_navigation.html"', source,
                )
                self.assertNotIn('target="_blank"', source)

    def test_subject_picker_renders_flat_choices_without_empty_groups(self):
        rendered = render_to_string(
            "study/expression/partials/subject_navigation.html",
            {
                "position": 2,
                "total": 2,
                "choices": [
                    {
                        "position": 1,
                        "label": "Premier sujet",
                        "url": "/sujets/1/?deduplicate=0",
                        "selected": False,
                    },
                    {
                        "position": 2,
                        "label": "Des idées & des projets ?",
                        "url": "/sujets/2/?deduplicate=0",
                        "selected": True,
                    },
                ],
            },
        )

        self.assertInHTML(
            '<option value="/sujets/2/?deduplicate=0" '
            'data-short-label="Sujet 2 sur 2" selected>'
            "Sujet 2 · Des idées &amp; des projets ?</option>",
            rendered,
        )
        self.assertNotIn("<optgroup", rendered)
        self.assertIn('data-custom-select data-subject-select', rendered)

    def test_subject_navigation_renders_round_arrows_around_position_pill(self):
        rendered = render_to_string(
            "study/expression/partials/subject_navigation.html",
            {
                "position": 2,
                "total": 3,
                "previous_url": "/sujets/1/",
                "previous_title": "Premier sujet",
                "next_url": "/sujets/3/",
                "next_title": "Dernier sujet",
            },
        )
        self.assertInHTML(
            '<span class="prompt-nav__position"><span>Sujet</span>'
            "<strong>2</strong><span>sur 3</span></span>",
            rendered,
        )
        self.assertIn(
            '<nav class="prompt-nav prompt-nav--subject" '
            'aria-label="Navigation entre les sujets">',
            rendered,
        )
        self.assertIn(
            'class="prompt-nav__link prompt-nav__link--previous" '
            'href="/sujets/1/" rel="prev" '
            'aria-label="Sujet précédent : Premier sujet" title="Premier sujet"',
            rendered,
        )
        self.assertIn(
            'class="prompt-nav__link prompt-nav__link--next" '
            'href="/sujets/3/" rel="next" '
            'aria-label="Sujet suivant : Dernier sujet" title="Dernier sujet"',
            rendered,
        )
        self.assertIn('data-icon="arrow-left"', rendered)
        self.assertIn('data-icon="arrow-right"', rendered)

        first = render_to_string(
            "study/expression/partials/subject_navigation.html",
            {
                "bottom": True,
                "label": "Navigation entre les formulations",
                "noun": "Formulation",
                "position": 1,
                "total": 2,
                "next_url": "/formulations/2/",
                "next_title": "Deuxième formulation",
                "next_action": "Formulation suivante",
            },
        )
        self.assertIn(
            'class="prompt-nav prompt-nav--subject prompt-nav--bottom" '
            'aria-label="Navigation entre les formulations"',
            first,
        )
        self.assertInHTML(
            '<span class="prompt-nav__position"><span>Formulation</span>'
            "<strong>1</strong><span>sur 2</span></span>",
            first,
        )
        self.assertNotIn('rel="prev"', first)
        self.assertIn(
            'aria-label="Formulation suivante : Deuxième formulation"', first,
        )

    def test_subject_directories_keep_opening_items_in_new_tabs(self):
        progress = {"status": "new", "label": "À commencer", "completed": 0, "total": 2}
        for tache in (1, 2):
            with self.subTest(tache=tache):
                subjects = [
                    {
                        "sujet": {"pk": number},
                        "prompt": f"Sujet de rédaction {number}",
                        "progress": progress,
                        "source": {
                            "source_key": f"ee-tache{tache}:janvier:combinaison-{number}",
                            "month_name": "Janvier",
                            "year": 2025,
                        },
                        "version_count": 1,
                    }
                    for number in (1, 2)
                ]
                rendered = render_to_string("study/expression/task_subjects.html", {
                    "part": {"slug": "ee", "short_name": "Expression écrite"},
                    "task": {"slug": f"tache-{tache}", "name": f"Tâche {tache}", "icon": "pen"},
                    "directory": {
                        "kind": "writing",
                        "groups": [{
                            "slug": "invitations", "label": "Invitations",
                            "sujets": subjects, "count": len(subjects), "progress": progress,
                        }],
                        "progress": progress,
                        "secondary_label": "Versions",
                    },
                    "csrf_token": "test-token",
                })
                self.assert_subject_links(
                    rendered,
                    {
                        reverse("study:writing_sujet_detail", args=["ee", f"tache-{tache}", number])
                        for number in (1, 2)
                    },
                )

    def test_shared_subject_directories_render_new_tab_links_for_every_kind(self):
        progress = {"status": "new", "label": "À commencer", "completed": 0, "total": 1}
        subject = {
            "title": "Sujet oral", "month_slug": "janvier", "batch_number": 1,
            "number": 1, "response_id": 7, "progress": progress,
            "prompt": {"pk": 3, "text": "Sujet publié", "response_id": 7},
        }
        for kind, part_slug, task_slug in (
            ("eo2", "eo", "tache-2"),
            ("eo3", "eo", "tache-3"),
            ("ee3", "ee", "tache-3"),
        ):
            with self.subTest(kind=kind):
                rendered = render_to_string("study/expression/partials/subject_collection.html", {
                    "kind": kind,
                    "part": {"slug": part_slug},
                    "task": {"slug": task_slug},
                    "groups": [{
                        "slug": "theme", "name": "Thème", "subjects": [subject],
                        "subject_count": 1, "progress": progress,
                    }],
                    "csrf_token": "test-token",
                })
                expected_url = (
                    reverse("study:task_subject_detail", args=[part_slug, task_slug, "janvier", 1, 1])
                    if kind == "eo2"
                    else reverse("study:response_detail", args=[part_slug, task_slug, 3])
                )
                self.assert_subject_links(rendered, {expected_url})


class PhraseParserTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.responses = content.parse_responses()
        cls.response = cls.responses[0]
        cls.prompt = cls.response.prompts[0]

    def valid_row(self, phrase_id="TEST1", **overrides):
        example = self.response.position_claire
        row = {
            "id": phrase_id,
            "tier": "shared",
            "category": "Test",
            "english_cue": "Test cue",
            "expression": example[:30],
            "anchor": example[:30],
            "example": example,
            "sources": f"{self.prompt.theme} P{self.prompt.number}",
            "note": "",
        }
        row.update(overrides)
        return row

    def test_every_response_uses_a_clear_subjunctive_construction(self):
        missing = [
            response.content_key
            for response in self.responses
            if not CLEAR_SUBJUNCTIVE_MARKER.search(response.body)
        ]

        self.assertEqual(missing, [])

    def parse_rows(self, rows):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "phrases.tsv"
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(
                    handle,
                    fieldnames=content.PHRASE_FIELDS,
                    delimiter="\t",
                    lineterminator="\n",
                )
                writer.writeheader()
                writer.writerows(rows)
            with (
                patch.object(content, "PHRASES_PATH", path),
                patch.object(content, "EXPECTED_PHRASES", len(rows)),
            ):
                return content.parse_phrases(self.responses)

    def test_accepts_verbatim_phrase(self):
        phrases = self.parse_rows([self.valid_row()])
        self.assertEqual(phrases[0].phrase_id, "TEST1")
        self.assertEqual(phrases[0].tier, "shared")

    def test_rejects_unknown_tier(self):
        with self.assertRaisesRegex(ValueError, "invalid tier"):
            self.parse_rows([self.valid_row(tier="global")])

    def test_rejects_anchor_missing_from_example(self):
        with self.assertRaisesRegex(ValueError, "anchor is not present"):
            self.parse_rows([self.valid_row(anchor="not in the response")])

    def test_rejects_partial_highlight_for_a_literal_expression(self):
        row = self.valid_row()
        row["anchor"] = row["expression"][:10]
        with self.assertRaisesRegex(ValueError, "does not cover its full"):
            self.parse_rows([row])

    def test_rejects_ambiguous_repeated_highlight_target(self):
        with self.assertRaisesRegex(ValueError, "occurs more than once"):
            self.parse_rows(
                [
                    self.valid_row(
                        expression="[…] certaines habitudes […]",
                        anchor="certaines habitudes",
                    )
                ]
            )

    def test_rejects_non_verbatim_example(self):
        row = self.valid_row()
        row["example"] = f"{row['example']} This was not in the source."
        with self.assertRaisesRegex(ValueError, "example is not verbatim"):
            self.parse_rows([row])

    def test_accepts_reuse_with_a_different_surface_form(self):
        row = self.valid_row()
        other_prompt = next(
            prompt
            for response in self.responses[1:]
            for prompt in response.prompts
            if row["anchor"].casefold() not in response.body.casefold()
        )
        row["sources"] += (
            f"; {other_prompt.theme} P{other_prompt.number}"
        )

        phrases = self.parse_rows([row])

        self.assertEqual(len(phrases[0].sources), 2)

    def test_rejects_values_too_long_for_database_fields(self):
        with self.assertRaisesRegex(ValueError, "english_cue.*exceeds 200"):
            self.parse_rows([self.valid_row(english_cue="x" * 201)])

    def test_rejects_malformed_or_unknown_sources(self):
        for source, error in (
            ("Culture #1", "malformed source"),
            ("Unknown P1", "unknown source theme"),
            ("Culture P999", "unknown prompt"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, error):
                    self.parse_rows([self.valid_row(sources=source)])

    def test_rejects_duplicate_ids_and_anchors(self):
        first = self.valid_row()
        with self.assertRaisesRegex(ValueError, "Duplicate phrase id"):
            self.parse_rows([first, self.valid_row()])

        with self.assertRaisesRegex(ValueError, "Duplicate phrase anchor"):
            self.parse_rows([first, self.valid_row(phrase_id="TEST2")])

    def test_bundled_bank_keeps_rich_coverage_outside_the_shared_catalog(self):
        phrases = content.parse_phrases(self.responses)
        prompt_to_response = {
            (prompt.theme, prompt.number): response.content_key
            for response in self.responses
            for prompt in response.prompts
        }
        coverage = Counter()
        for phrase in phrases:
            for response_key in {
                prompt_to_response[source] for source in phrase.sources
            }:
                coverage[response_key] += 1

        self.assertEqual(
            Counter(phrase.tier for phrase in phrases),
            {"response": 1184, "shared": 226},
        )
        self.assertEqual(len(coverage), len(self.responses))
        self.assertGreaterEqual(min(coverage.values()), 1)
        storage_by_prompt = {
            (prompt.theme, prompt.number): response.content_key
            for response in content.parse_response_storage()
            for prompt in response.prompts
        }
        storage_coverage = Counter()
        for phrase in phrases:
            storage_coverage.update({storage_by_prompt[source] for source in phrase.sources})
        self.assertGreaterEqual(min(storage_coverage.values()), 12)

    def test_response_vocabulary_uses_its_semantic_topic_category(self):
        categories = {
            phrase.phrase_id: phrase.category
            for phrase in content.parse_phrases(self.responses)
        }
        expected = {
            "A34": "Santé",
            "C55": "Famille et relations",
            "C102": "Éducation et apprentissage",
            "C116": "Éducation et apprentissage",
            "C149": "Famille et relations",
            "H18": "Travail et économie",
            "A149": "Éducation et apprentissage",
            "A182": "Environnement et transports",
            "A183": "Environnement et transports",
            "A184": "Environnement et transports",
            "A246": "Environnement et transports",
            "C251": "Famille et relations",
            "C258": "Famille et relations",
            "C338": "Environnement et transports",
            "C360": "Travail et économie",
            "N145": "Famille et relations",
        }
        self.assertEqual(
            {phrase_id: categories[phrase_id] for phrase_id in expected},
            expected,
        )

    def test_subject_vocabulary_has_fifty_grounded_entries_per_response(self):
        vocabulary = content.parse_subject_vocabulary(self.responses)
        prompt_to_response = {
            (prompt.theme, prompt.number): response.content_key
            for response in self.responses
            for prompt in response.prompts
        }
        prompts_by_response = {
            response.content_key: {
                (prompt.theme, prompt.number) for prompt in response.prompts
            }
            for response in self.responses
        }
        coverage = Counter()
        for phrase in vocabulary:
            self.assertEqual(phrase.tier, "subject")
            response_keys = {
                prompt_to_response[source] for source in phrase.sources
            }
            self.assertEqual(len(response_keys), 1)
            response_key = response_keys.pop()
            self.assertLessEqual(set(phrase.sources), prompts_by_response[response_key])
            coverage[response_key] += 1

        semantic_by_key = {
            prompt.content_key: response.content_key
            for response in self.responses for prompt in response.prompts
        }
        deck_count = sum(
            len({semantic_by_key[prompt.content_key] for prompt in response.prompts})
            for response in content.parse_response_storage()
        )
        self.assertEqual(len(vocabulary), deck_count * 50)
        self.assertEqual(
            set(coverage),
            {response.content_key for response in self.responses},
        )
        self.assertTrue(all(count >= 50 and count % 50 == 0 for count in coverage.values()))
        self.assertTrue(
            {
                phrase.phrase_id.casefold()
                for phrase in content.parse_phrases(self.responses)
            }.isdisjoint(
                phrase.phrase_id.casefold() for phrase in vocabulary
            )
        )
        self.assertEqual(
            Counter(phrase.category for phrase in vocabulary),
            {
                "Mots clés du sujet": deck_count * 10,
                "Collocations du sujet": deck_count * 10,
                "Expressions du sujet": deck_count * 10,
                "Tournures pour l'oral": deck_count * 10,
                "Phrases modèles": deck_count * 10,
            },
        )


class ComprehensionVocabularyParserTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tests = content.load_comprehension_tests()

    def test_bundled_bank_has_fifty_source_grounded_entries_per_test(self):
        vocabulary = content.parse_comprehension_vocabulary(self.tests)
        response_ids = {
            phrase.phrase_id.casefold()
            for phrase in content.parse_phrases(content.parse_responses())
        }
        subject_ids = {
            phrase.phrase_id.casefold()
            for phrase in content.parse_subject_vocabulary(
                content.parse_responses()
            )
        }

        self.assertEqual(len(vocabulary), 450)
        self.assertEqual(
            Counter(item.test_slug for item in vocabulary),
            {
                f"test-{number}": 50
                for number in (1, 2, 3, 4, 5, 6, 7, 9, 10)
            },
        )
        self.assertEqual(
            Counter(item.phrase.category for item in vocabulary),
            {
                category: 90
                for category in content.COMPREHENSION_VOCABULARY_CATEGORIES.values()
            },
        )
        self.assertTrue(
            all(item.phrase.tier == "comprehension" for item in vocabulary)
        )
        comprehension_ids = {
            item.phrase.phrase_id.casefold() for item in vocabulary
        }
        self.assertEqual(len(comprehension_ids), 450)
        self.assertTrue(comprehension_ids.isdisjoint(response_ids))
        self.assertTrue(comprehension_ids.isdisjoint(subject_ids))

    def test_parser_rejects_a_target_absent_from_its_cited_questions(self):
        payload = json.loads(
            (
                content.COMPREHENSION_VOCABULARY_DIR / "test_01.json"
            ).read_text(encoding="utf-8")
        )
        payload["entries"][0]["french"] = "terme totalement absent"
        payload["entries"][0]["example"] = (
            "Ce terme totalement absent ne vient pas de la source."
        )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test_01.json"
            path.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
            with patch.object(
                content,
                "COMPREHENSION_VOCABULARY_DIR",
                Path(directory),
            ):
                with self.assertRaisesRegex(
                    ValueError,
                    "french target is not present",
                ):
                    content.parse_comprehension_vocabulary([self.tests[0]])
