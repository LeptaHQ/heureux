"""Usage of saved study features, without loading learners' work."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from django.db.models import Count, Max, Value
from django.db.models.functions import TruncDate
from django.utils import timezone

from study import models
from study.catalogue.retirement import written_response_ids


AREAS = (
    ("learning", "Apprendre"),
    ("comprehension", "Compréhension"),
    ("expression", "Expression"),
    ("simulation", "Simulations"),
    ("vocabulary", "Révisions"),
    ("notes", "Notes et surlignages"),
)


@dataclass
class LearnerUsage:
    total: int = 0
    days: set[date] = field(default_factory=set)
    latest: datetime | None = None


def _daily_records(admin_id, learner_id, start, end):
    completed_tests = models.ComprehensionAttempt.objects.filter(
        status=models.ComprehensionAttemptStatus.COMPLETED,
    )
    oral_subjects = models.Card.objects.filter(card_type=models.CardType.SPINE).exclude(
        response_id__in=written_response_ids(),
    )
    sources = (
        ("learning", models.LearningLessonProgress.objects, "completed_at"),
        ("learning", models.CourseAttempt.objects.filter(status="completed"), "submitted_at"),
        ("learning", models.CourseProduction.objects, "created_at"),
        ("comprehension", completed_tests.filter(is_simulation=False), "completed_at"),
        ("expression", oral_subjects, "subject_completed_at"),
        ("expression", models.WrittenResponseCompletion.objects, "completed_at"),
        ("expression", models.WritingSujetCompletion.objects, "completed_at"),
        ("expression", models.WritingSujetAdoptedActivity.objects, "latest_at"),
        ("expression", models.PersonalResponse.objects, "updated_at"),
        ("expression", models.PersonalWritingResponse.objects, "updated_at"),
        ("expression", models.PersonalQuestionResponse.objects, "updated_at"),
        ("expression", models.PersonalTaskResponse.objects, "updated_at"),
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
        ("notes", models.Annotation.objects, "created_at"),
    )
    groups = []
    for area, source, timestamp in sources:
        rows = source.filter(**{f"{timestamp}__range": (start, end)})
        if learner_id is not None:
            rows = rows.filter(user_id=learner_id)
        else:
            rows = rows.filter(user_id__isnull=False).exclude(user_id=admin_id)
        groups.append(
            rows.order_by().values("user_id", area=Value(area), day=TruncDate(timestamp))
            .annotate(total=Count("*"), latest=Max(timestamp))
        )
    # Aggregate before combining sources: joining several histories multiplies counts.
    return groups[0].union(*groups[1:], all=True)


def study_usage(admin_id, days, *, learner_id=None):
    now = timezone.now()
    today = timezone.localdate(now)
    first = today - timedelta(days=days - 1)
    start = timezone.make_aware(datetime.combine(first, time.min))
    daily = {first + timedelta(days=i): 0 for i in range(days)}
    users = defaultdict(LearnerUsage)
    totals = Counter()
    for row in _daily_records(admin_id, learner_id, start, now).iterator():
        user = users[row["user_id"]]
        day = row["day"]
        if learner_id is not None:
            daily[day] += row["total"]
        elif day not in user.days:
            daily[day] += 1
        user.days.add(day)
        user.total += row["total"]
        if user.latest is None or row["latest"] > user.latest:
            user.latest = row["latest"]
        totals[row["area"]] += row["total"]

    return {
        "users": users,
        "total": sum(totals.values()),
        "today": daily[today],
        "daily": daily,
        "peak": max(daily.values()) or 1,
        "areas": [(key, label, totals[key]) for key, label in AREAS],
        "top_area": max(totals.values(), default=1),
    }
