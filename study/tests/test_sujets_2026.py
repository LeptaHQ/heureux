from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from study.accounts.services import provision_user_study_data
from study.catalogue import registry, sujets_2026
from study.models import Card, CardState, PersonalWritingResponse, Prompt, WritingSujet, WrittenResponseCompletion
from study.navigation.routing import prompt_detail_url

from . import factories


class Sujets2026Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("import_content", stdout=StringIO())
        cls.user = factories.make_user("learner")
        provision_user_study_data(cls.user)
        cls.admin = get_user_model().objects.create_superuser(username="corn")
        cls.oral = Prompt.objects.get(content_key="tache2:2026:batch-01:subject-01")
        cls.opinion = Prompt.objects.get(content_key="tache3:2026:p02")
        cls.writing = WritingSujet.objects.get(task__part__slug="ee", task__slug="tache-2", slug="2026-combinaison-1")
        cls.debate = Prompt.objects.get(content_key="ee-tache3:2026:combinaison-1")

    def setUp(self):
        self.client.force_login(self.user)
        self.manager = Client()
        self.manager.force_login(self.admin)
        self.dashboard = reverse("study:administration", query={"tab": "content"})

    def publish(self, enabled, parts=("ee", "eo", "eo3")):
        for part in parts:
            result = self.manager.post(self.dashboard, {
                "action": "sujets-2026", "part": part, "publish": "1" if enabled else "0",
            })
            self.assertRedirects(result, self.dashboard, fetch_redirect_response=False)

    def test_only_the_designated_admin_can_publish_the_set(self):
        self.assertNotContains(self.manager.get(reverse("study:administration")), "104 sujets 2026")
        self.assertContains(self.manager.get(reverse("study:administration"), {"tab": "tests"}), "104 sujets 2026")
        self.assertContains(self.manager.get(self.dashboard), "33 sujets 2026")
        self.assertContains(self.manager.get(self.dashboard), "8 sujets 2026")
        data = {"action": "sujets-2026", "part": "ee", "publish": "1"}
        self.assertEqual(self.client.post(self.dashboard, data).status_code, 403)
        self.client.force_login(get_user_model().objects.create_superuser(username="other-admin"))
        self.assertEqual(self.client.post(self.dashboard, data).status_code, 403)
        self.assertEqual(self.manager.post(self.dashboard, {**data, "publish": ["1", "0"]}).status_code, 400)
        for part in ([], "ce", ["eo", "ee"]):
            self.assertEqual(self.manager.post(self.dashboard, {**data, "part": part}).status_code, 400)
        self.assertFalse(Prompt.objects.filter(pk__in=[self.oral.pk, self.debate.pk], is_active=True).exists())

    def test_only_the_selected_expression_bank_is_published_across_imports(self):
        def check(ee, eo, eo3=False):
            self.assertEqual(WritingSujet.objects.get(pk=self.writing.pk).is_active, ee)
            for prompt, enabled in ((self.debate, ee), (self.oral, eo), (self.opinion, eo3)):
                prompt.refresh_from_db()
                self.assertEqual((prompt.is_active, prompt.response.is_active), (enabled, enabled))
            self.assertEqual(Card.objects.active().filter(user=self.user, response=self.oral.response).exists(), eo)
            self.assertEqual(Card.objects.active().filter(user=self.user, response=self.opinion.response).exists(), eo3)

        self.publish(True, ("ee",))
        check(True, False)
        call_command("import_content", stdout=StringIO())
        check(True, False)
        self.publish(True, ("eo",))
        self.publish(False, ("ee",))
        check(False, True)
        call_command("import_content", stdout=StringIO())
        check(False, True)
        self.publish(True, ("eo3",))
        self.publish(False, ("eo",))
        call_command("import_content", stdout=StringIO())
        check(False, False, True)

    def test_opinions_follow_the_same_themes_in_practice_and_simulation(self):
        browse = reverse("study:task_browse", args=["eo", "tache-3"])
        picker = reverse("study:eo3_topic_picker")
        detail = prompt_detail_url(self.opinion)
        live = reverse("study:eo_tache_three_live", args=[self.opinion.pk])
        search = reverse("study:search", query={"q": self.opinion.text, "scope": "subjects"})
        for enabled in (None, True, False):
            if enabled is not None:
                self.publish(enabled, ("eo3",))
            directory = self.client.get(browse)
            practice = [
                (theme["slug"], family["slug"], row["prompt"].text)
                for theme in directory.context["subject_themes"]
                for family in theme["families"] for row in family["subjects"]
            ]
            simulation = self.client.get(picker)
            self.assertEqual(len(practice), 139 if enabled else 131)
            self.assertEqual(practice, [
                (row["theme"], row["family"], row["title"])
                for row in simulation.context["page"] if not row["training"]
            ])
            if enabled:
                self.assertIn(("immigration", "projets-de-vie-etranger", self.opinion.text), practice)
                self.assertContains(self.client.get(search), detail)
                self.assertEqual(self.client.get(live).status_code, 200)
                for key in sujets_2026.opinions():
                    prompt = Prompt.objects.get(content_key=key)
                    page = self.client.get(prompt_detail_url(prompt))
                    self.assertContains(page, "Série 2026")
                    self.assertTrue(page.context["eo3_language"]["ready"])
                    self.assertEqual(page.context["eo3_language"]["available"], 15)
            else:
                self.assertNotContains(self.client.get(search), detail)
                for url in (detail, live):
                    self.assertEqual(self.client.get(url).status_code, 404)

    def test_publication_changes_themed_study_and_simulation_without_a_restart(self):
        tasks = [
            ("eo", "tache-2", "eo2_topic_picker", 104),
            ("ee", "tache-2", "ee2_subject_picker", 15),
            ("ee", "tache-3", "ee3_subject_picker", 18),
        ]

        def totals():
            results = []
            for part, task, picker, _ in tasks:
                directory = self.client.get(reverse("study:task_browse", args=[part, task]))
                study = directory.context["subject_count" if part == "eo" else "distinct_count"]
                simulation = self.client.get(reverse(f"study:{picker}")).context["total"]
                results.append((study, simulation))
            return results

        before = totals()
        self.assertEqual([count for count, _ in before], [164, 70, 78])
        self.publish(True)
        self.assertEqual(totals(), [
            (study + added, simulation + added)
            for (study, simulation), (_, _, _, added) in zip(before, tasks)
        ])
        for task, expected in (("tache-2", 153), ("tache-3", 156)):
            overview = self.client.get(reverse("study:task_detail", args=["ee", task]))
            self.assertEqual(overview.context["subject_summary"]["progress"].total, expected)
        self.assertEqual(
            dict(Prompt.objects.filter(content_key__startswith="tache2:2026:", is_active=True)
                 .values_list("content_key", "theme__slug")),
            {key: f"tache-2-{theme}" for key, theme in sujets_2026.oral().themes.items()},
        )
        self.assertEqual(
            dict(Prompt.objects.filter(content_key__startswith="ee-tache3:2026:", is_active=True)
                 .values_list("content_key", "theme__slug")),
            {key: f"ee-tache-3-{theme}" for key, theme in sujets_2026.debates()[1].items()},
        )
        self.assertEqual(
            dict(WritingSujet.objects.filter(task=self.writing.task, slug__startswith="2026-", is_active=True)
                 .values_list("slug", "category")),
            {s.slug: s.category for s in registry.ee_writing_sources_by_slug(2).values() if s.year == 2026},
        )
        self.publish(False)
        self.assertEqual(totals(), before)

    def test_hidden_links_and_search_then_complete_learning_material(self):
        oral = prompt_detail_url(self.oral)
        debate = prompt_detail_url(self.debate)
        writing = reverse("study:writing_sujet_detail", args=["ee", "tache-2", self.writing.pk])
        urls = [
            oral, debate, writing,
            reverse("study:task_subject_batch", args=["eo", "tache-2", "2026", 1]),
            reverse("study:eo_tache_two_live", args=["2026", 1, 1]),
            reverse("study:ee2_simulation", query={"sujet_id": self.writing.pk}),
            reverse("study:ee3_simulation", query={"sujet_id": self.debate.pk}),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
        query = {"q": self.debate.text, "scope": "subjects"}
        self.assertNotContains(self.client.get(reverse("study:search"), query), debate)
        self.publish(True)
        self.assertContains(self.client.get(reverse("study:search"), query), debate)
        page = self.client.get(oral)
        self.assertEqual(len(page.context["subject_hints"]), 8)
        dialogue = sujets_2026.oral().dialogues[self.oral.content_key]
        self.assertContains(page, escape(dialogue.questions[0].question))
        self.assertNotContains(page, escape(dialogue.questions[0].answer))
        self.assertTrue(self.writing.has_model_response)
        self.assertContains(self.client.get(writing), "Série 2026")
        self.assertContains(self.client.get(debate), "Série 2026")
        for url in urls[3:6]:
            self.assertEqual(self.client.get(url).status_code, 200)
        source = registry.ee_tache_three_sources_by_key()[self.debate.content_key][1]
        self.assertEqual(self.client.get(urls[-1]).context["documents"], (source.document1, source.document2))
        self.publish(False)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_theme_downloads_include_only_published_subjects(self):
        examples = [
            ("eo", "tache-2", self.oral.theme.slug, prompt_detail_url(self.oral)),
            ("eo", "tache-3", "immigration", prompt_detail_url(self.opinion)),
            ("ee", "tache-2", self.writing.category,
             reverse("study:writing_sujet_detail", args=["ee", "tache-2", self.writing.pk])),
            ("ee", "tache-3", self.debate.theme.slug, prompt_detail_url(self.debate)),
        ]
        for enabled in (True, False):
            self.publish(enabled)
            for part, task, theme, url in examples:
                with self.subTest(enabled=enabled, part=part, task=task):
                    download = self.client.get(reverse("study:offline_theme", args=[part, task, theme]))
                    items = {item["url"]: item for item in download.json()["items"]}
                    self.assertEqual(url in items, enabled)
                    if enabled and (part, task) == ("eo", "tache-2"):
                        hint = sujets_2026.oral().hints[self.oral.content_key][0]
                        self.assertIn(escape(hint.english), items[url]["html"])

    def test_reimport_and_republication_keep_deck_and_private_progress(self):
        self.publish(True)
        card = Card.objects.active().get(user=self.user, response=self.oral.response)
        opinion_card = Card.objects.active().get(user=self.user, response=self.opinion.response)
        card.subject_completed_at = timezone.now()
        card.state = CardState.REVIEW
        card.due = timezone.now()
        card.interval_days = 7
        card.save(update_fields=["subject_completed_at", "state", "due", "interval_days"])
        draft = PersonalWritingResponse.objects.create(user=self.user, sujet=self.writing, body="Mon récit.")
        completion = WrittenResponseCompletion.objects.create(user=self.user, response=self.debate.response)
        call_command("import_content", stdout=StringIO())
        self.assertTrue(Card.objects.active().filter(pk=card.pk).exists())
        self.assertTrue(WritingSujet.objects.filter(pk=self.writing.pk, is_active=True).exists())
        self.assertTrue(Prompt.objects.filter(pk=self.debate.pk, is_active=True).exists())
        self.publish(False)
        call_command("import_content", stdout=StringIO())
        self.assertFalse(Card.objects.active().filter(pk=card.pk).exists())
        self.assertFalse(Card.objects.active().filter(pk=opinion_card.pk).exists())
        self.assertFalse(WritingSujet.objects.get(pk=self.writing.pk).is_active)
        self.assertFalse(Prompt.objects.get(pk=self.debate.pk).is_active)
        self.publish(True)
        restored = Card.objects.active().get(pk=card.pk)
        self.assertTrue(Card.objects.active().filter(pk=opinion_card.pk).exists())
        self.assertEqual(restored.subject_completed_at, card.subject_completed_at)
        self.assertEqual((restored.state, restored.due, restored.interval_days), (card.state, card.due, 7))
        self.assertEqual(PersonalWritingResponse.objects.get(pk=draft.pk).body, draft.body)
        self.assertTrue(WrittenResponseCompletion.objects.filter(pk=completion.pk).exists())
