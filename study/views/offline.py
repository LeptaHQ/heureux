"""Read-only study downloads. Never serialize the signed-in page or prepare audio."""

import json

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.template.loader import get_template
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_GET, require_safe

from study.audio import listening
from study.catalogue import loader, registry
from study.db.querysets import published_writing_sujets
from study.expression.ee import audio as writing_audio
from study.expression.ee.formulations.catalogue import get_ee_formulations
from study.expression.ee.formulations.languages import formulation_language_for
from study.expression.ee.formulations.vocabulary import formulation_vocabulary_for
from study.expression.ee.languages import ee2_model_language
from study.expression.ee.prompts import display_writing_prompt
from study.expression.ee.responses import writing_model_versions
from study.expression.eo.history import preferred_personals
from study.expression.eo.tache_2.dialogues import (
    hint_section_presentation, prompt_note_presentation, published_dialogue, question_presentation,
)
from study.expression.eo.tache_3.audio import (
    narration_source, public_narration_sources, saved_narrations,
)
from study.expression.eo.tache_3.languages import language_presentation
from study.expression.eo.tache_3.prompt_notes import prompt_note_for_response
from study.expression.eo.tache_3.responses import annotation_arguments, reviewed_model
from study.expression.personalization import effective_response
from study.models import (
    ComprehensionMode, ComprehensionTest, PersonalQuestionResponse, PersonalTaskResponse,
    PersonalWritingResponse, Prompt, Task,
)
from study.navigation.routing import prompt_detail_url, subject_representatives

from .comprehension import (
    COMPREHENSION_ROUTE_NAMES, _active_simulations, _prepare_comprehension_test,
    _simulation_deadline, _test_questions,
)
from .dashboard import expression_paths
from .library import _memory_sections


@require_safe
def shell(request):
    # This response goes into a shared cache. Render without a request, user,
    # CSRF token or database content, even when installation happens at sign-in.
    paths = expression_paths((part, part.tasks) for part in loader.load_sections())
    for path in paths:
        path["tasks"] = [{"task": task} for task in path["part"].tasks]
    return HttpResponse(get_template("offline.html").render({
        "offline_shell": True, "active_nav_area": "home", "paths": paths,
        "comprehension": [
            {"url": reverse(COMPREHENSION_ROUTE_NAMES[mode]["overview"]),
             "title": f"Compréhension {label.lower()}", "listening": mode == ComprehensionMode.ORALE}
            for mode, label in ComprehensionMode.choices
        ],
    }))


def _tasks():
    return Task.objects.select_related("part").filter(
        part__slug__in=("eo", "ee"), slug__in=("tache-1", "tache-2", "tache-3"),
        is_active=True, available=True, part__is_active=True, part__available=True,
    )


def _prompts(task):
    return Prompt.objects.filter(
        theme__task=task, theme__is_active=True, is_active=True, response__is_active=True,
    )


def _themes(task):
    if (task.part.slug, task.slug) == loader.EO_TACHE_ONE_TASK:
        return {"entretien": "Entretien dirigé"}
    if task.part.slug == "ee" and task.slug != "tache-3":
        return dict(published_writing_sujets().filter(task=task).order_by("category_label")
                    .values_list("category", "category_label").distinct())
    if task.part.slug == "eo" and task.slug == "tache-3":
        taxonomy = registry.eo_tache_three_taxonomy()
        keys = _prompts(task).values_list("content_key", flat=True)
        active = {taxonomy.by_source[key].theme.slug for key in keys if key in taxonomy.by_source}
        return {theme.slug: theme.label for theme in taxonomy.themes if theme.slug in active}
    return dict(_prompts(task).order_by("theme__order", "theme__display_name")
                .values_list("theme__slug", "theme__display_name").distinct())


def _entry(task, slug, label):
    return {
        "task": task.short_label, "label": label,
        "url": reverse("study:offline_theme", args=[task.part.slug, task.slug, slug]),
        "supportsAudio": (
            (task.part.slug == "ee" and task.slug in ("tache-2", "tache-3") and settings.FRENCH_AUDIO_ENABLED)
            or (task.part.slug == "eo" and task.slug == "tache-3" and settings.EO3_AUDIO_ENABLED)
        ),
    }


def _tests(user):
    now = timezone.now()
    locked = [
        exam.test_id for exam in _active_simulations(user).select_related("test")
        if _simulation_deadline(exam, exam.test.mode) > now
    ]
    return ComprehensionTest.objects.filter(
        is_active=True, is_published=True, questions__is_active=True,
    ).exclude(pk__in=locked).distinct()


def _test_entry(test):
    return {
        "task": f"Compréhension {test.get_mode_display().lower()}", "label": test.title,
        "url": reverse("study:offline_test", args=[test.slug]),
        "testUrl": reverse(COMPREHENSION_ROUTE_NAMES[test.mode]["test"], args=[test.slug]),
        "supportsAudio": test.mode == ComprehensionMode.ORALE and settings.FRENCH_AUDIO_ENABLED,
    }


@login_required
@require_GET
def library(request):
    catalogue = [
        _entry(task, slug, name)
        for task in _tasks() if task.slug in request.access.task_slugs(task.part.slug)
        for slug, name in _themes(task).items()
    ]
    catalogue.extend(_test_entry(test) for test in _tests(request.user).filter(mode__in=request.access.modes))
    return render(request, "study/offline/library.html", {"offline_catalogue": catalogue})


@login_required
@require_GET
def authorize_device(request):
    # Issued only on explicit activation, never embedded in a page that could
    # outlive logout. This per-account input is independent of the account PIN.
    device_input = salted_hmac(
        "study.offline.personal.v1", f"{request.user.pk}:{request.user.date_joined.isoformat()}",
        algorithm="sha256",
    ).hexdigest()
    return JsonResponse({"account": str(request.user.pk), "input": device_input})


def _download(user, entry, items, tracks, **extra):
    return JsonResponse({
        **entry, "account": str(user.pk), "items": items, "tracks": list(tracks), **extra,
    }, json_dumps_params={"ensure_ascii": False, "separators": (",", ":")})


@login_required
@require_GET
def comprehension_test(request, test_slug):
    test = _prepare_comprehension_test(get_object_or_404(_tests(request.user), slug=test_slug, mode__in=request.access.modes))
    entry = _test_entry(test)
    oral = test.mode == ComprehensionMode.ORALE
    questions = list(_test_questions(test))
    if not questions:
        raise Http404
    audio = entry["supportsAudio"] and request.GET.get("audio") == "1"
    players = listening.players(questions) if audio else {}
    template = get_template("study/offline/question.html")
    items, tracks, images, review = [], [], {}, []
    for question in questions:
        choices = list(question.choices.all())
        correct = next((choice for choice in choices if choice.is_correct), None)
        if not correct:
            raise Http404
        notebook = question.listening if oral else question.reading
        if notebook.get("image"):
            images[static(notebook["image"])] = None
        if notebook.get("topic"):
            review.append({"number": question.number, **notebook})
        player = players.get(question.pk, {})
        if player.get("ready"):
            tracks.append(player["url"])
            player["offline_url"] = player["url"]
        items.append({
            "url": reverse(test.study_route, args=[test.slug, question.number]),
            "title": notebook.get("topic") or f"Question {question.number}", "number": question.number,
            "html": template.render({
                "question": question, "choices": choices, "correct_choice": correct, "notebook": notebook,
                "listening": oral, "listening_audio": player if player.get("ready") else None,
            }),
        })
    if review:
        items.append({
            "url": reverse(test.review_route, args=[test.slug]), "title": "Quick review", "review": True,
            "html": get_template("study/comprehension/co/partials/quick_review.html").render({
                "test": test, "questions": review, "clue_label": "Listen for" if oral else "Look for",
            }),
        })
    return _download(request.user, entry, items, tracks, images=list(images), questionCount=len(questions))


def _interview(user, task):
    answer = PersonalTaskResponse.objects.filter(user=user, task=task).first()
    yield {
        "title": "Ma présentation" if answer else "Présentation modèle",
        "url": reverse("study:eo_tache_one_response"),
        "presentation": answer.body if answer else registry.eo_tache_one_model(),
    }
    answers = dict(PersonalQuestionResponse.objects.filter(
        user=user, task=task,
    ).values_list("question_key", "body"))
    for bank in registry.task_memoires(task.part.slug, task.slug):
        for section in _memory_sections(bank, set(), answers):
            yield {"title": section["title"], "interview": section}


def _recordings(sources, *, writing=False, public_sources=None):
    saved = saved_narrations(
        sources, require_journal=writing, public_sources=public_sources, with_timing=True,
    )
    for source, take in saved.items():
        recording = take.recording
        url = writing_audio.recording_url(source, recording.pk) if writing else reverse(
            "study:eo3_audio", args=[source.group.removeprefix("eo/tache-3/"), recording.pk],
        )
        yield source, {
            "ready": True, "offline_url": url, "writing": writing,
            "stale": not take.matches_text,
            "timing": json.dumps(recording.timing, ensure_ascii=False, separators=(",", ":"))
            if take.matches_text and recording.timing else "",
        }


def _writing(user, task, slug, audio):
    number = int(task.slug[-1])
    canonical = loader.ee_writing_canonical_slug_by_slug(number)
    published = published_writing_sujets().filter(task=task)
    sujets = list(published.filter(category=slug).order_by("order", "pk"))
    by_slug = {row.slug: row for row in sujets}
    missing = {canonical.get(row.slug, row.slug) for row in sujets} - by_slug.keys()
    by_slug.update({row.slug: row for row in published.filter(slug__in=missing)})
    ids = [row.pk for row in by_slug.values()]
    personal = {row.sujet_id: row for row in PersonalWritingResponse.objects.filter(
        user=user, sujet_id__in=ids,
    )}
    hints = registry.ee_tache_one_subject_hints() if number == 1 else {}
    pages = []
    tracks = {}
    for sujet in sujets:
        source = by_slug.get(canonical.get(sujet.slug, sujet.slug))
        if source is None:
            raise Http404
        own = personal.get(source.pk)
        cards = writing_model_versions(source)
        answers = {
            row["copy_key"]: {"body": row["content"]["body"], "personal": False}
            for row in cards
        }
        if number == 2 and cards:
            model = answers["model-1"]
            model["language"] = ee2_model_language(source.slug, model["body"])
        if own:
            answers = {"personal": {"body": own.body, "personal": True}, **answers}
        if audio:
            for key, track in writing_audio.response_sources(sujet, source, cards, own, user.pk).items():
                tracks.setdefault(track, []).append(answers[key])
        prompt = display_writing_prompt(sujet.prompt)
        pages.append({
            "title": prompt, "prompt": prompt, "group": source.pk,
            "url": reverse("study:writing_sujet_detail", args=["ee", task.slug, sujet.pk]),
            "writing": True, "answers": list(answers.values()), "hints": hints.get(source.slug),
            "limits": loader.EE_WRITING_PRACTICE_WORD_LIMITS[number],
        })
    if tracks:
        for track, player in _recordings(tracks, writing=True):
            for answer in tracks[track]:
                answer["audio"] = player
    return pages


def _responses(user, task, slug, audio):
    eo3 = task.part.slug == "eo" and task.slug == "tache-3"
    rows = _prompts(task).select_related(
        "theme__task__part", "response__semantic_owner",
    ).prefetch_related("response__arguments").order_by("number", "pk")
    if eo3:
        taxonomy = registry.eo_tache_three_taxonomy()
        keys = [key for key, group in taxonomy.by_source.items() if group.theme.slug == slug]
        rows = rows.filter(content_key__in=keys)
    else:
        rows = rows.filter(theme__slug=slug)
    prompts = list(rows)
    personal = preferred_personals({p.response_id: p.response for p in prompts}.values(), user)
    tracks = {}
    public = {}
    pages = []
    for prompt in prompts:
        response = prompt.response
        own = personal[response.pk]
        value = effective_response(response, user, prompt=prompt, personal=own, model_only=own is None)
        page = {
            "title": prompt.text, "prompt": prompt.text, "url": prompt_detail_url(prompt),
            "group": response.pk, "response_content": value, "arguments": value.arguments,
        }
        if task.part.slug == "ee":
            source = registry.ee_tache_three_sources_by_key().get(prompt.content_key)
            if source is None:
                raise Http404
            page["comparison"] = source[1]
            if audio:
                track = writing_audio.tache_three_source(prompt, value, user.pk)
                tracks.setdefault(track, []).append(page)
        elif eo3:
            model = reviewed_model(response, prompt)
            arguments = annotation_arguments(prompt, value)
            page.update(
                eo3=True, structured_eo3=model is not None, arguments=arguments,
                eo3_language=language_presentation(model, value, arguments),
                eo3_prompt_note=prompt_note_for_response(response, prompt),
                hints=registry.tache_three_subject_plan(response.semantic_group),
                alternate_plan=model and not own and model.alternate_pistes,
                order=taxonomy.by_source[prompt.content_key].order,
            )
            if audio and model:
                default = registry.tache_three_public_models()[model.group]
                public[model.group] = public_narration_sources(default)
                track = narration_source(default, value, user.pk) if own else narration_source(model)
                tracks.setdefault(track, []).append(page)
        else:
            dialogue = published_dialogue(prompt)
            hints = registry.tache_two_subject_hints(include_2026=True).get(prompt.content_key, ())
            page.update(
                tache_two_subject=True, subject_prompt_note=prompt_note_presentation(prompt, value),
                hints=hints, sections=hint_section_presentation(dialogue, hints),
                **question_presentation(prompt, value),
            )
        pages.append(page)
    if tracks:
        for track, player in _recordings(tracks, writing=task.part.slug == "ee", public_sources=public):
            for page in tracks[track]:
                page["audio"] = player
    return pages


def _vocabulary(task, slug):
    if task.part.slug == "ee":
        number = int(task.slug[-1])
        if number != 3:
            return formulation_vocabulary_for(slug, tache=number)
        category = next((item for item in get_ee_formulations().categories
                         if item.kind == "theme" and item.slug == slug.removeprefix("ee-tache-3-")), None)
        return formulation_language_for(category)
    return ()


@login_required
@require_GET
def theme(request, part_slug, task_slug, theme_slug):
    task = get_object_or_404(_tasks(), part__slug=part_slug, slug=task_slug)
    label = _themes(task).get(theme_slug)
    if not label:
        raise Http404
    entry = _entry(task, theme_slug, label)
    audio = entry["supportsAudio"] and request.GET.get("audio") == "1"
    if (part_slug, task_slug) == loader.EO_TACHE_ONE_TASK:
        pages = list(_interview(request.user, task))
    elif part_slug == "ee" and task_slug != "tache-3":
        pages = _writing(request.user, task, theme_slug, audio)
    else:
        pages = _responses(request.user, task, theme_slug, audio)
    if not pages:
        raise Http404
    vocabulary = _vocabulary(task, theme_slug)
    if vocabulary:
        pages.append({"title": "Vocabulaire", "vocabulary": vocabulary})
    first = subject_representatives(pages, key=lambda page: page.get("group", page["title"]))
    template = get_template("study/offline/page.html")
    items = []
    tracks = {}
    for page in sorted(pages, key=lambda item: item.get("order", len(pages))):
        for row in (page, *page.get("answers", ())):
            if row.get("audio"):
                tracks[row["audio"]["offline_url"]] = None
        items.append({
            "url": page.get("url", ""), "title": page["title"],
            "duplicate": "group" in page and first[page["group"]] is not page,
            # No request context: shared partials must not issue speech grants.
            "html": template.render(page),
        })
    return _download(request.user, entry, items, tracks)
