"""Reusable projections for content-heavy catalogue models."""

from django.db import connections
from django.db.models import Case, Func, JSONField, Value, When

from study.catalogue.loader import FIRST_CUSTOM_TEST
from study.models import ComprehensionAttemptStatus, ComprehensionTest, WritingSujet

_RESPONSE_PRESENTATION_FIELDS = (
    "prompt",
    "reformulation",
    "position",
    "position_claire",
    "nuance",
    "conclusion",
    "body",
    "body_html",
    "semantic_rationale",
)


def lean_prompt_rows(queryset, *, with_response=False):
    """Exclude answer payloads that prompt listings and links never render."""
    deferred = ["model_content"]
    if with_response:
        deferred.extend(
            f"response__{field}"
            for field in _RESPONSE_PRESENTATION_FIELDS
        )
    return queryset.defer(*deferred)


def lean_phrase_rows(queryset):
    """Exclude import provenance from learner-facing phrase rows."""
    return queryset.defer("sources_raw")


def custom_comprehension_tests():
    return ComprehensionTest.objects.filter(is_active=True, number__gte=FIRST_CUSTOM_TEST)


def listening_attempt_page(queryset, number=None):
    """Read the requested question and just the navigation keys of its neighbours."""
    if connections[queryset.db].vendor != "postgresql":
        return queryset
    # Pinned notebooks can be reversed or contain only missed questions. Match
    # by number, not array offset. Leave malformed legacy notebooks to the
    # existing locked repair path; never replace the model's full JSON field.
    page = Func(
        "content_snapshot__questions", Value(str(number) if number is not None else ""),
        output_field=JSONField(),
        template="""(
            SELECT jsonb_agg(CASE WHEN item->>'number' = requested THEN item
                ELSE jsonb_build_object('id', item->'id', 'number', item->'number') END)
            FROM (VALUES (%(expressions)s)) AS page(questions, requested),
                jsonb_array_elements(CASE WHEN jsonb_typeof(questions) = 'array' THEN questions END) AS q(item)
            HAVING bool_and(coalesce(jsonb_typeof(item->'choices') = 'array'
                AND item->'choices' <> '[]'::jsonb, false))
        )""",
    )
    if number is None:
        # Only a resumable practice needs the index, not its score or exam rows.
        page = Case(When(
            is_simulation=False,
            status__in=(ComprehensionAttemptStatus.IN_PROGRESS, ComprehensionAttemptStatus.ABANDONED),
            then=page,
        ))
    return queryset.defer("content_snapshot").annotate(question_page=page)


def published_writing_sujets():
    return WritingSujet.objects.filter(is_active=True)
