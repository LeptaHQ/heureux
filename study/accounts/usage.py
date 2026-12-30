"""Daily usage and completed work, without loading learners' answers or page URLs."""

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from itertools import chain

from django.db import DatabaseError, connection
from django.db.models import Count, F, Max, Value
from django.db.models.functions import TruncDate
from django.utils import timezone

from study import models
from study.accounts.access import is_simulation_route
from study.accounts.permissions import is_account_admin
from study.catalogue.retirement import written_response_ids


logger = logging.getLogger(__name__)
AREAS = (
    ("learning", "Apprendre"),
    ("comprehension", "Compréhension"),
    ("expression", "Expression"),
    ("simulation", "Simulations"),
    ("vocabulary", "Révisions"),
    ("notes", "Notes"),
    ("general", "Navigation"),
)
PAGE_AREAS = {
    "": "general", "recherche": "general", "progression": "general",
    "apprendre": "learning", "comprehension": "comprehension", "expression": "expression",
    "notes": "notes", "revision": "vocabulary", "vocabulaire": "vocabulary",
}


def record_page_view(request, response):
    headers = request.headers
    if (
        request.method != "GET" or response.status_code != 200
        or not response.get("Content-Type", "").startswith("text/html")
        or not request.resolver_match or request.resolver_match.namespace != "study"
        or is_account_admin(request.user) or headers.get("X-Requested-With")
        or "prefetch" in headers.get("Sec-Purpose", "") or "prefetch" in headers.get("Purpose", "")
    ):
        return
    destination = headers.get("Sec-Fetch-Dest")
    if destination is None:
        if "text/html" not in headers.get("Accept", ""):
            return
    elif destination != "document":
        return
    if getattr(request, "is_simulation", False) or is_simulation_route(request.resolver_match, request.path_info):
        area = "simulation"
    else:
        area = PAGE_AREAS.get(request.path_info.strip("/").partition("/")[0])
        if not area:
            return
    now = timezone.now()
    # SQLite and PostgreSQL both support this atomic increment, including simultaneous first visits.
    table = models.StudyPageUsage._meta.db_table
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"""
                INSERT INTO {table} (user_id, day, area, views, last_seen_at)
                VALUES (%s, %s, %s, 1, %s)
                ON CONFLICT (user_id, day, area) DO UPDATE SET
                    views = {table}.views + 1,
                    last_seen_at = CASE WHEN excluded.last_seen_at > {table}.last_seen_at
                                        THEN excluded.last_seen_at ELSE {table}.last_seen_at END
            """, [request.user.pk, timezone.localdate(now), area, connection.ops.adapt_datetimefield_value(now)])
    except DatabaseError:
        logger.exception("Could not record study page usage")


@dataclass
class LearnerUsage:
    completed: int = 0
    views: int = 0
    days: set[date] = field(default_factory=set)
    latest: datetime | None = None


def _daily_records(admin_id, learner_id, start, end):
    tests = models.ComprehensionAttempt.objects
    completed_tests = tests.filter(status=models.ComprehensionAttemptStatus.COMPLETED)
    answers = models.ComprehensionAnswer.objects.annotate(user_id=F("attempt__user_id"))
    oral_subjects = models.Card.objects.filter(card_type=models.CardType.SPINE).exclude(
        response_id__in=written_response_ids(),
    )
    completed = (
        ("learning", models.LearningLessonProgress.objects, "completed_at"),
        ("learning", models.CourseAttempt.objects.filter(status="completed"), "submitted_at"),
        ("learning", models.CourseProduction.objects, "created_at"),
        ("comprehension", completed_tests.filter(is_simulation=False), "completed_at"),
        ("expression", oral_subjects, "subject_completed_at"),
        ("expression", models.WrittenResponseCompletion.objects, "completed_at"),
        ("expression", models.WritingSujetCompletion.objects, "completed_at"),
        ("expression", models.MemoryQuestionProgress.objects, "completed_at"),
        ("simulation", completed_tests.filter(is_simulation=True), "completed_at"),
        ("simulation", models.WritingSimulationAttempt.objects.filter(
            status=models.WritingSimulationAttemptStatus.SUBMITTED,
        ), "submitted_at"),
        # EO2 keeps an attempt even after its linked transcript expires.
        ("simulation", models.EO2PracticeAttempt.objects, "created_at"),
        ("simulation", models.LiveSimulation.objects.filter(eo2practiceattempt__isnull=True), "created_at"),
        ("vocabulary", models.ReviewLog.objects, "reviewed_at"),
        ("vocabulary", models.ThemeVocabularyProgress.objects, "completed_at"),
        ("notes", models.Annotation.objects, "completed_at"),
    )
    # These timestamps establish presence, not additional completions or page views.
    activity = (
        ("learning", models.LearningLessonProgress.objects, "started_at"),
        ("learning", models.CourseAttempt.objects, "started_at"),
        ("learning", models.CourseProduction.objects, "self_reviewed_at"),
        ("comprehension", tests.filter(is_simulation=False), "started_at"),
        ("comprehension", answers.filter(attempt__is_simulation=False), "submitted_at"),
        ("comprehension", models.ComprehensionTestCompletion.objects, "completed_at"),
        ("comprehension", models.ComprehensionQuestionStudy.objects, "created_at"),
        ("comprehension", models.SubjectRetry.objects.filter(comprehension_test__isnull=False), "created_at"),
        ("expression", models.SubjectRetry.objects.filter(comprehension_test__isnull=True), "created_at"),
        ("expression", models.WritingSujetAdoptedActivity.objects, "latest_at"),
        ("expression", models.PersonalResponse.objects, "updated_at"),
        ("expression", models.PersonalWritingResponse.objects, "updated_at"),
        ("expression", models.PersonalQuestionResponse.objects, "updated_at"),
        ("expression", models.PersonalTaskResponse.objects, "updated_at"),
        ("simulation", tests.filter(is_simulation=True), "started_at"),
        ("simulation", answers.filter(attempt__is_simulation=True), "submitted_at"),
        ("simulation", models.WritingSimulationAttempt.objects, "started_at"),
        ("simulation", models.WritingSimulationAttempt.objects, "last_saved_at"),
        ("vocabulary", models.Card.objects, "started_at"),
        ("notes", models.Annotation.objects, "created_at"),
        ("notes", models.Annotation.objects, "updated_at"),
    )

    def owned(rows):
        if learner_id is not None:
            return rows.filter(user_id=learner_id)
        return rows.filter(user_id__isnull=False).exclude(user_id=admin_id)

    def grouped(area, source, timestamp, count):
        rows = owned(source.filter(**{f"{timestamp}__range": (start, end)}))
        return (
            rows.order_by().values("user_id", area=Value(area), day=TruncDate(timestamp))
            .annotate(completed=count, latest=Max(timestamp))
        )

    # Aggregate before combining sources: joining several histories multiplies counts.
    groups = [grouped(*source, Count("*")) for source in completed]
    groups.extend(grouped(*source, Value(0)) for source in activity)
    visits = owned(models.StudyPageUsage.objects.filter(
        day__range=(start.date(), timezone.localdate(end)),
    )).values("user_id", "area", "day", "views", latest=F("last_seen_at"))
    return chain(groups[0].union(*groups[1:], all=True).iterator(), visits.iterator())


def study_usage(admin_id, days, *, learner_id=None):
    now = timezone.now()
    today = timezone.localdate(now)
    first = today - timedelta(days=days - 1)
    start = timezone.make_aware(datetime.combine(first, time.min))
    daily = {first + timedelta(days=i): 0 for i in range(days)}
    users = defaultdict(LearnerUsage)
    views = Counter()
    completed = Counter()
    active = defaultdict(set)
    for row in _daily_records(admin_id, learner_id, start, now):
        user_id = row["user_id"]
        user = users[user_id]
        day = row["day"]
        area = row["area"]
        if learner_id is not None:
            if day not in active[area]:
                daily[day] += 1
            active[area].add(day)
        else:
            if day not in user.days:
                daily[day] += 1
            active[area].add(user_id)
        user.days.add(day)
        if "views" in row:
            user.views += row["views"]
            views[area] += row["views"]
        else:
            user.completed += row["completed"]
            completed[area] += row["completed"]
        if user.latest is None or row["latest"] > user.latest:
            user.latest = row["latest"]

    return {
        "users": users,
        "views": sum(views.values()),
        "completed": sum(completed.values()),
        "today": daily[today],
        "daily": daily,
        "peak": max(daily.values()) or 1,
        "areas": [
            {"key": key, "label": label, "active": len(active[key]), "views": views[key], "completed": completed[key]}
            for key, label in AREAS
        ],
        "top_area": max(map(len, active.values()), default=0) or 1,
    }
