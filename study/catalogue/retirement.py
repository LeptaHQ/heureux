"""Eligibility for the remaining oral and comprehension review decks."""

from django.db.models import Exists, OuterRef, Q

from study.models import CardType, ComprehensionQuestion, Phrase, PhraseTier, Prompt, Response, Theme


def written_response_ids():
    return Response.objects.filter(theme__task__part__slug="ee").order_by().values("pk")


def is_retired_vocabulary_task(part, task, *, theme_only=False):
    return part == "ee" or (
        part == "eo" and (task == "tache-3" or (theme_only and task == "tache-2"))
    )


def retired_task_filter(prefix, *, theme_only=False):
    return Q(**{f"{prefix}part__slug": "ee"}) | Q(**{
        f"{prefix}part__slug": "eo",
        f"{prefix}slug__in": ("tache-2", "tache-3") if theme_only else ("tache-3",),
    })


def _theme_deck(scope):
    return scope.get("kind") == "theme_vocab" or scope.get("content") == "theme_vocabulary"


def retired_vocabulary():
    # Uncorrelated membership sets let PostgreSQL hash the source relationships
    # once, rather than revisiting them for every card/prompt occurrence.
    sources = Phrase.source_prompts.through.objects.all()
    prompts = sources.filter(
        prompt__is_active=True, prompt__theme__is_active=True,
        prompt__theme__task__is_active=True, prompt__theme__task__part__is_active=True,
    )
    # EO2 still owns subject-specific vocabulary. Classify each link by its
    # own phrase tier, not by other phrases attached to the same prompt.
    retired = retired_task_filter("prompt__theme__task__") | Q(
        phrase__tier=PhraseTier.THEME,
        prompt__theme__task__part__slug="eo", prompt__theme__task__slug="tache-2",
    )
    direct_retired = retired_task_filter("vocabulary_theme__task__") | Q(
        tier=PhraseTier.THEME,
        vocabulary_theme__task__part__slug="eo", vocabulary_theme__task__slug="tache-2",
    )
    questions = ComprehensionQuestion.objects.filter(
        vocabulary__isnull=False, test__is_active=True,
    )
    return Phrase.objects.filter(
        Q(pk__in=sources.filter(retired).order_by().values("phrase_id"))
        | direct_retired,
    ).exclude(
        Q(pk__in=prompts.exclude(retired).order_by().values("phrase_id"))
        | Q(pk__in=questions.order_by().values("vocabulary"))
        | (
            Q(vocabulary_theme__is_active=True, vocabulary_theme__task__is_active=True)
            & ~direct_retired
        ),
    ).order_by().values("pk")


def active_phrases(queryset=None):
    queryset = Phrase.objects.all() if queryset is None else queryset
    # Test retirement only for candidate rows, not the entire phrase catalogue.
    return queryset.filter(~Exists(
        retired_vocabulary().filter(pk=OuterRef("pk")),
    ))


def _retired_scope_sources(scope):
    task_filter = retired_task_filter("theme__task__", theme_only=_theme_deck(scope))
    if scope.get("part"):
        task_filter &= Q(theme__task__part__slug=scope["part"])
    if scope.get("task"):
        task_filter &= Q(theme__task__slug=scope["task"])
    if scope.get("response"):
        yield Response.objects.filter(
            Q(pk=scope["response"]) | Q(historical_sources__pk=scope["response"]),
            task_filter,
        )
    if scope.get("prompt"):
        yield Prompt.objects.filter(
            task_filter, pk=scope["prompt"],
        )
    if scope.get("theme"):
        theme_task_filter = retired_task_filter("task__", theme_only=_theme_deck(scope))
        if scope.get("part"):
            theme_task_filter &= Q(task__part__slug=scope["part"])
        if scope.get("task"):
            theme_task_filter &= Q(task__slug=scope["task"])
        yield Theme.objects.filter(
            theme_task_filter, slug=scope["theme"],
        )


def exclude_retired_vocabulary_in_scope(cards, scope):
    """Shared phrases stay active elsewhere, but not in a retired task scope."""
    if is_retired_vocabulary_task(scope.get("part"), scope.get("task"), theme_only=_theme_deck(scope)):
        return cards.filter(card_type=CardType.SPINE)
    if scope.get("task") == "tache-2" and scope.get("part") == "eo":
        cards = cards.exclude(phrase__tier=PhraseTier.THEME)
    if scope.get("part") == "eo" and not scope.get("task"):
        active_sources = Prompt.objects.filter(
            phrases=OuterRef("phrase_id"),
            is_active=True,
            theme__is_active=True,
            theme__task__is_active=True,
            theme__task__part__is_active=True,
            theme__task__part__slug=scope["part"],
        ).exclude(retired_task_filter("theme__task__"))
        active_direct = Theme.objects.filter(
            direct_vocabulary_phrases=OuterRef("phrase_id"),
            is_active=True,
            task__is_active=True,
            task__part__is_active=True,
            task__part__slug=scope["part"],
        ).exclude(retired_task_filter("task__"))
        cards = cards.filter(
            Q(card_type=CardType.SPINE)
            | Exists(active_sources)
            | Exists(active_direct)
        )
    for sources in _retired_scope_sources(scope):
        # Resolve inferred task ownership in the card query, not extra queries.
        cards = cards.filter(Q(card_type=CardType.SPINE) | ~Exists(sources))
    return cards


def _scope_has_retired_vocabulary(scope):
    part, task = scope.get("part"), scope.get("task")
    if part and task:
        return is_retired_vocabulary_task(part, task, theme_only=_theme_deck(scope))
    if scope.get("theme") and not scope.get("response") and not scope.get("prompt"):
        owners = Theme.objects.filter(slug=scope["theme"])
        if part:
            owners = owners.filter(task__part__slug=part)
        if task:
            owners = owners.filter(task__slug=task)
        if owners.exclude(retired_task_filter("task__", theme_only=_theme_deck(scope))).exists():
            return False
    return any(sources.exists() for sources in _retired_scope_sources(scope))


def is_retired_vocabulary_scope(scope):
    """Return whether a scope targets removed task vocabulary."""
    vocabulary = (
        scope.get("kind") in {"vocab", "phrase", "theme_vocab"}
        or scope.get("content") in {"vocabulary", "theme_vocabulary"}
        or bool(scope.get("category"))
    )
    if not vocabulary or scope.get("test"):
        return False
    if _theme_deck(scope) and not any(scope.get(key) for key in ("theme", "response", "prompt")):
        if not scope.get("task") or scope.get("task") == "tache-2":
            return True
    return _scope_has_retired_vocabulary(scope)


def is_written_review_scope(scope):
    """Identify old written decks, including links without a part in the URL."""
    if scope.get("part"):
        return scope["part"] == "ee"
    if scope.get("test"):
        return False
    if scope.get("response") and written_response_ids().filter(pk=scope["response"]).exists():
        return True
    if scope.get("prompt") and Prompt.objects.filter(
        pk=scope["prompt"], theme__task__part__slug="ee",
    ).exists():
        return True
    if scope.get("theme"):
        owners = Theme.objects.filter(slug=scope["theme"])
    elif scope.get("family"):
        owners = Theme.objects.filter(prompts__family__slug=scope["family"])
    else:
        return False
    if scope.get("task"):
        owners = owners.filter(task__slug=scope["task"])
    return set(owners.values_list("task__part__slug", flat=True).order_by().distinct()) == {"ee"}
