"""Data models for the EO T3 French oral-exam flashcards app.

Two layers:

* Content — imported from the markdown/TSV answer bank and treated as the
  source of truth: Theme, Family, Response (a unique argued answer), its
  Arguments, the Prompts that map onto it, and reusable Phrases.
* Study — one reviewable ``Card`` per user and studyable item, carrying isolated
  SM-2 spaced-repetition state, plus a ``ReviewLog`` for every grade.
"""

from __future__ import annotations

import uuid

from django.conf import settings as django_settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone


class ExamPart(models.Model):
    """A top-level expression component, such as oral or written work."""

    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=64, unique=True)
    short_name = models.CharField(max_length=32)
    icon = models.CharField(max_length=32, default="file-text")
    color = models.CharField(max_length=7, default="#6366f1")
    order = models.PositiveIntegerField(default=0)
    available = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["order", "name"]

    def __str__(self) -> str:
        return self.name


class Task(models.Model):
    """A task within an exam part, e.g. Tâche 2 or Tâche 3."""

    slug = models.SlugField(max_length=64)
    part = models.ForeignKey(
        ExamPart, on_delete=models.CASCADE, related_name="tasks"
    )
    name = models.CharField(max_length=64)
    subtitle = models.CharField(max_length=160, blank=True)
    icon = models.CharField(max_length=32, default="target")
    color = models.CharField(max_length=7, default="#6366f1")
    order = models.PositiveIntegerField(default=0)
    available = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["part__order", "order", "name"]
        unique_together = ("part", "slug")

    def __str__(self) -> str:
        return f"{self.part.short_name} · {self.name}"

    @property
    def short_label(self) -> str:
        """Compact task name used as the section of page titles: "EO Tâche 2"."""
        return f"{self.part.short_name} {self.name}"

    @property
    def supports_memoires(self) -> bool:
        """True when this task exposes a user-facing Mémoires section."""
        from study.catalogue import loader as content_loader

        task_key = (self.part.slug, self.slug)
        return (
            task_key in content_loader.MEMOIRE_TASKS
            and task_key
            not in {
                content_loader.EO_TACHE_ONE_TASK,
                content_loader.QUESTION_BANK_TASK,
            }
        )


class Theme(models.Model):
    """A French exam theme, e.g. Culture or Santé."""

    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=64, unique=True)
    display_name = models.CharField(max_length=64)
    order = models.PositiveIntegerField(default=0)
    color = models.CharField(max_length=7, default="#6366f1")
    icon = models.CharField(max_length=32, default="book-open")
    is_active = models.BooleanField(default=True, db_index=True)
    task = models.ForeignKey(
        Task,
        on_delete=models.SET_NULL,
        related_name="themes",
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["order", "name"]

    def __str__(self) -> str:
        return self.display_name


class Family(models.Model):
    """A topic family grouping related prompts (17 total)."""

    slug = models.SlugField(unique=True, max_length=120)
    name = models.CharField(max_length=200, unique=True)
    content_key = models.CharField(max_length=120, unique=True)
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["order", "name"]
        verbose_name_plural = "families"

    def __str__(self) -> str:
        return self.name


class Response(models.Model):
    """A study identity; audited oral groups retain every original model on Prompt."""

    content_key = models.CharField(max_length=120, unique=True)
    body_hash = models.CharField(max_length=64, db_index=True)
    theme = models.ForeignKey(
        Theme, on_delete=models.CASCADE, related_name="responses"
    )
    family = models.ForeignKey(
        Family, on_delete=models.CASCADE, related_name="responses"
    )
    prompt = models.TextField(help_text="Canonical prompt text.")
    reformulation = models.TextField(blank=True)
    position = models.TextField(blank=True)
    position_claire = models.TextField(blank=True)
    nuance = models.TextField(blank=True)
    conclusion = models.TextField(blank=True)
    body = models.TextField()
    body_html = models.TextField()
    semantic_group = models.CharField(max_length=160, blank=True, default="", db_default="", db_index=True)
    semantic_rationale = models.TextField(blank=True, default="", db_default="")
    semantic_state_revision = models.CharField(max_length=64, blank=True, default="", db_default="")
    semantic_owner = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True,
        related_name="historical_sources",
    )
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["theme__order", "id"]

    def __str__(self) -> str:
        return f"{self.theme.display_name}: {self.prompt[:60]}"

    @property
    def canonical_prompt(self) -> "Prompt | None":
        return self.prompts.filter(
            is_active=True,
            is_canonical=True,
        ).first()

    @property
    def has_aliases(self) -> bool:
        return self.prompts.filter(is_active=True).count() > 1


class WrittenResponseCompletion(models.Model):
    """Explicit completion of a written sujet backed by a Response."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="written_response_completions",
        null=True,
    )
    response = models.ForeignKey(
        Response, on_delete=models.CASCADE, related_name="written_completions",
    )
    completed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "response"], name="unique_written_response_completion",
            ),
            models.UniqueConstraint(
                fields=["response"], condition=Q(user__isnull=True),
                name="unique_unclaimed_written_completion",
            ),
        ]


class EO3Narration(models.Model):
    """A timed subject recording, pinned to its text, voice, and any owner."""

    fingerprint = models.CharField(max_length=64, primary_key=True)
    group = models.CharField(max_length=160)
    voice_id = models.CharField(max_length=128)
    model_id = models.CharField(max_length=128)
    audio = models.BinaryField()
    # Per-paragraph [word, start_ms, end_ms] triples for read-along highlighting.
    timing = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(default=timezone.now)


class FrenchNarration(models.Model):
    """A bounded preparation request and its immutable, versioned recording."""

    fingerprint = models.CharField(max_length=64, primary_key=True)
    owner = models.ForeignKey(
        django_settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.CASCADE, related_name="private_narrations",
    )
    requested_by = models.ForeignKey(
        django_settings.AUTH_USER_MODEL, null=True,
        on_delete=models.SET_NULL, related_name="narration_requests",
    )
    text = models.TextField()
    voice_id = models.CharField(max_length=128)
    model_id = models.CharField(max_length=128)
    status = models.CharField(max_length=12, default="pending")
    lease_until = models.DateTimeField(null=True, blank=True)
    target_group = models.CharField(max_length=160, blank=True, default="")
    audio = models.BinaryField(default=bytes)
    created_at = models.DateTimeField(default=timezone.now)


@receiver(pre_delete, sender=FrenchNarration)
def delete_private_eo3_recording(sender, instance, **kwargs):
    if instance.owner_id is not None and instance.target_group:
        EO3Narration.objects.filter(
            pk=instance.fingerprint, group=instance.target_group,
        ).delete()


class FrenchNarrationBudget(models.Model):
    """Lifetime reservations, including failures which may have been billed."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    reserved_characters = models.PositiveBigIntegerField(default=0)
    sample_claimed = models.BooleanField(default=False)


class Argument(models.Model):
    """One of the three developed arguments of a Response."""

    response = models.ForeignKey(
        Response, on_delete=models.CASCADE, related_name="arguments"
    )
    order = models.PositiveSmallIntegerField()
    idea = models.TextField()
    developpement = models.TextField(blank=True)
    exemple = models.TextField(blank=True)
    consequence = models.TextField(blank=True)

    class Meta:
        ordering = ["order"]
        unique_together = ("response", "order")

    def __str__(self) -> str:
        return f"Arg {self.order}: {self.idea[:50]}"


class PersonalResponse(models.Model):
    """The learner's current response; the shared exam prompt never changes."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="personal_responses",
    )
    response = models.ForeignKey(
        Response,
        on_delete=models.CASCADE,
        related_name="personal_versions",
    )
    reformulation = models.TextField(blank=True)
    position = models.TextField(blank=True)
    position_claire = models.TextField(blank=True)
    arguments = models.JSONField(default=list)
    nuance = models.TextField(blank=True)
    conclusion = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True, db_default=True)
    source_prompt = models.ForeignKey(
        "Prompt", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="personal_response_sources",
    )

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "response"],
                name="unique_user_personal_response",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "updated_at"]),
        ]


class WritingSujet(models.Model):
    """An EE1/2 publication. Only the canonical subject carries a model."""

    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="writing_sujets"
    )
    category = models.SlugField(max_length=64)
    category_label = models.CharField(max_length=80)
    slug = models.SlugField(max_length=80)
    order = models.PositiveIntegerField(default=0)
    prompt = models.TextField()
    versions = models.JSONField(default=list)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["task", "slug"],
                name="unique_writing_sujet_slug_per_task",
            ),
        ]
        indexes = [
            models.Index(fields=["task", "category", "order"]),
        ]

    def __str__(self) -> str:
        return f"{self.category}: {self.prompt[:60]}"

    @property
    def model_versions(self) -> list:
        """Keep the source metadata used by saved narration fingerprints."""
        return [
            version
            for version in (self.versions or [])[:1]
            if isinstance(version, dict) and (version.get("body") or "").strip()
        ]

    @property
    def has_model_response(self) -> bool:
        return bool(self.model_versions)


class PersonalWritingResponse(models.Model):
    """A learner-owned answer to a WritingSujet; the shared sujet never changes."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="personal_writing_responses",
    )
    sujet = models.ForeignKey(
        WritingSujet,
        on_delete=models.CASCADE,
        related_name="personal_versions",
    )
    body = models.TextField()
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "sujet"],
                name="unique_user_writing_response",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "updated_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.user_id} · {self.sujet_id}"


class WritingSujetCompletion(models.Model):
    """A learner's explicit completion marker for an EE writing sujet."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="writing_sujet_completions",
    )
    sujet = models.ForeignKey(
        WritingSujet,
        on_delete=models.CASCADE,
        related_name="explicit_completions",
    )
    completed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["completed_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "sujet"],
                name="unique_writing_sujet_completion",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user} · {self.sujet} · completed"


class WritingSujetAdoptedActivity(models.Model):
    """Activity dates retained from one writing response adopted as a shared model."""

    user = models.ForeignKey(django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    sujet = models.ForeignKey(WritingSujet, on_delete=models.CASCADE)
    started_at = models.DateTimeField()
    latest_at = models.DateTimeField()


class WrittenSubjectReset(models.Model):
    """A learner's progress cutoff, independent of their saved work."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="written_subject_resets",
    )
    sujet = models.ForeignKey(
        WritingSujet, on_delete=models.CASCADE, null=True, blank=True,
    )
    response = models.ForeignKey(
        Response, on_delete=models.CASCADE, null=True, blank=True,
    )
    reset_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.CheckConstraint(
                name="written_subject_reset_has_one_target",
                condition=(
                    Q(sujet__isnull=False, response__isnull=True)
                    | Q(sujet__isnull=True, response__isnull=False)
                ),
            ),
            models.UniqueConstraint(
                fields=["user", "sujet"], name="unique_user_writing_sujet_reset",
            ),
            models.UniqueConstraint(
                fields=["user", "response"], name="unique_user_written_response_reset",
            ),
        ]


class GitHubCopilotConnection(models.Model):
    user = models.OneToOneField(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="github_copilot_connection",
    )
    github_user_id = models.PositiveBigIntegerField()
    encrypted_tokens = models.BinaryField()
    access_expires_at = models.DateTimeField()
    refresh_expires_at = models.DateTimeField()


class WritingSimulationAttemptStatus(models.TextChoices):
    ACTIVE = "active", "En cours"
    SUBMITTED = "submitted", "Remise"
    EXPIRED = "expired", "Temps écoulé"
    ABANDONED = "abandoned", "Abandonnée"


class WritingSimulationEvaluationStatus(models.TextChoices):
    NOT_REQUESTED = "not_requested", "Non demandé"
    PROCESSING = "processing", "En préparation"
    READY = "ready", "Disponible"
    UNAVAILABLE = "unavailable", "Indisponible"


class WritingSimulationAttempt(models.Model):
    """A private writing attempt with a frozen subject and immutable submission."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="writing_simulation_attempts",
    )
    task = models.ForeignKey(
        Task,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="writing_simulation_attempts",
    )
    sujet = models.ForeignKey(
        WritingSujet,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="simulation_attempts",
    )
    prompt = models.ForeignKey(
        "Prompt", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="writing_simulation_attempts",
    )
    snapshot = models.JSONField(default=dict)
    title = models.TextField(blank=True, default="", db_default="")
    body = models.TextField(blank=True)
    position_body = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=10,
        choices=WritingSimulationAttemptStatus.choices,
        default=WritingSimulationAttemptStatus.ACTIVE,
    )
    started_at = models.DateTimeField(default=timezone.now)
    deadline_at = models.DateTimeField()
    last_saved_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    word_count = models.PositiveSmallIntegerField(null=True, blank=True)
    evaluation_status = models.CharField(
        max_length=16,
        choices=WritingSimulationEvaluationStatus.choices,
        default=WritingSimulationEvaluationStatus.NOT_REQUESTED,
    )
    evaluation = models.JSONField(default=dict)
    proposal_edits = models.JSONField(default=dict, db_default={})
    evaluation_error = models.TextField(blank=True)
    evaluation_queued_at = models.DateTimeField(null=True, blank=True)
    evaluation_copilot_link_id = models.PositiveBigIntegerField(null=True)
    evaluation_started_at = models.DateTimeField(null=True, blank=True)
    evaluation_lease_until = models.DateTimeField(null=True, blank=True)
    evaluated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at", "-id"]
        indexes = [
            models.Index(
                fields=["user", "task", "-started_at"],
                name="writing_sim_user_task_started",
            ),
            models.Index(
                fields=["user", "status", "-started_at"],
                name="writing_sim_status_started",
            ),
            models.Index(
                fields=["evaluation_queued_at"],
                condition=Q(evaluation_queued_at__isnull=False),
                name="writing_eval_pending_jobs",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            immutable = ("user_id", "task_id", "sujet_id", "prompt_id", "snapshot", "started_at")
            if any(
                getattr(self, field) != getattr(original, field)
                for field in immutable
            ):
                raise ValidationError(
                    "Simulation attempt content and selection are immutable."
                )
            if original.status != WritingSimulationAttemptStatus.ACTIVE:
                immutable_after_final = (
                    "title",
                    "body",
                    "position_body",
                    "status",
                    "last_saved_at",
                    "submitted_at",
                    "word_count",
                    "deadline_at",
                )
                if any(
                    getattr(self, field) != getattr(original, field)
                    for field in immutable_after_final
                ):
                    raise ValidationError("Submitted simulation results are immutable.")
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.user_id} · EE · {self.status}"


class SubjectRetry(models.Model):
    """A private À refaire marker for subjects, formulations and simulation."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="subject_retries",
    )
    response = models.ForeignKey(
        Response, on_delete=models.CASCADE, null=True, blank=True,
        related_name="retry_markers",
    )
    sujet = models.ForeignKey(
        WritingSujet, on_delete=models.CASCADE, null=True, blank=True,
        related_name="retry_markers",
    )
    training_task = models.ForeignKey(
        Task, on_delete=models.CASCADE, null=True, blank=True,
        related_name="training_retry_markers",
    )
    formulation_key = models.CharField(max_length=120, null=True, blank=True)
    comprehension_test = models.ForeignKey(
        "ComprehensionTest", on_delete=models.CASCADE, null=True, blank=True,
        related_name="retry_markers",
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.CheckConstraint(
                name="subject_retry_has_one_target",
                condition=(
                    Q(comprehension_test__isnull=True) & (
                        Q(response__isnull=False, sujet__isnull=True, training_task__isnull=True, formulation_key__isnull=True)
                        | Q(response__isnull=True, sujet__isnull=False, training_task__isnull=True, formulation_key__isnull=True)
                        | Q(response__isnull=True, sujet__isnull=True, training_task__isnull=False, formulation_key__isnull=True)
                        | (
                            Q(response__isnull=True, sujet__isnull=True, training_task__isnull=True, formulation_key__isnull=False)
                            & ~Q(formulation_key="")
                        )
                    )
                    | Q(
                        comprehension_test__isnull=False, response__isnull=True, sujet__isnull=True,
                        training_task__isnull=True, formulation_key__isnull=True,
                    )
                ),
            ),
            models.UniqueConstraint(
                fields=["user", "response"], name="unique_user_response_retry",
            ),
            models.UniqueConstraint(
                fields=["user", "sujet"], name="unique_user_writing_retry",
            ),
            models.UniqueConstraint(
                fields=["user", "training_task"], name="unique_user_training_retry",
            ),
            models.UniqueConstraint(
                fields=["user", "formulation_key"], name="unique_user_formulation_retry",
            ),
            models.UniqueConstraint(
                fields=["user", "comprehension_test"], name="unique_user_comprehension_retry",
            ),
        ]


class Prompt(models.Model):
    """A prompt as numbered inside a theme; maps onto exactly one Response."""

    response = models.ForeignKey(
        Response, on_delete=models.CASCADE, related_name="prompts"
    )
    content_key = models.CharField(max_length=120, unique=True)
    theme = models.ForeignKey(
        Theme, on_delete=models.CASCADE, related_name="prompts"
    )
    family = models.ForeignKey(
        Family, on_delete=models.CASCADE, related_name="prompts"
    )
    number = models.PositiveIntegerField()
    text = models.TextField()
    is_canonical = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True, db_index=True)
    model_content = models.JSONField(default=dict, db_default={}, blank=True)

    class Meta:
        ordering = ["theme__order", "number"]
        unique_together = ("theme", "number")

    def __str__(self) -> str:
        return f"{self.theme.display_name} P{self.number}"

    @property
    def label(self) -> str:
        return f"{self.theme.display_name} P{self.number}"


class PhraseCategory(models.Model):
    """A grouping of reusable expressions, e.g. « Nuancer et comparer »."""

    slug = models.SlugField(unique=True, max_length=120)
    name = models.CharField(max_length=120, unique=True)
    content_key = models.CharField(max_length=120, unique=True)
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["order", "name"]
        verbose_name_plural = "phrase categories"

    def __str__(self) -> str:
        return self.name


class PhraseTier(models.TextChoices):
    SHARED = "shared", "Shared catalog"
    RESPONSE = "response", "Response vocabulary"
    SUBJECT = "subject", "Subject vocabulary"
    THEME = "theme", "Theme vocabulary"
    COMPREHENSION = "comprehension", "Comprehension vocabulary"


class Phrase(models.Model):
    """A reusable French chunk with an English cue and a grounded example."""

    phrase_id = models.CharField(max_length=16, unique=True)
    tier = models.CharField(
        max_length=16,
        choices=PhraseTier.choices,
        default=PhraseTier.RESPONSE,
        db_index=True,
    )
    category = models.ForeignKey(
        PhraseCategory, on_delete=models.CASCADE, related_name="phrases"
    )
    english_cue = models.CharField(max_length=200)
    expression = models.CharField(max_length=300)
    anchor = models.CharField(max_length=300)
    example = models.TextField()
    note = models.TextField(blank=True)
    sources_raw = models.TextField(blank=True)
    source_prompts = models.ManyToManyField(
        Prompt, related_name="phrases", blank=True
    )
    vocabulary_theme = models.ForeignKey(
        Theme,
        on_delete=models.CASCADE,
        related_name="direct_vocabulary_phrases",
        null=True,
        blank=True,
    )
    source_questions = models.ManyToManyField(
        "ComprehensionQuestion",
        related_name="vocabulary",
        blank=True,
    )
    order = models.PositiveIntegerField(default=0)
    lot_order = models.PositiveIntegerField(default=0, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["order", "phrase_id"]

    def __str__(self) -> str:
        return f"{self.phrase_id}: {self.expression[:50]}"

    @property
    def cloze_example(self) -> str:
        """The example with the anchor blanked out for production drills."""
        lowered = self.example.lower()
        needle = self.anchor.lower()
        index = lowered.find(needle)
        if index < 0:
            return self.example
        return (
            self.example[:index]
            + "……"
            + self.example[index + len(self.anchor):]
        )

    @property
    def example_html(self) -> str:
        """The example with the anchor wrapped in <mark> for display."""
        import html
        import re

        escaped = html.escape(self.example)
        if not self.anchor:
            return escaped
        match = re.search(
            re.escape(html.escape(self.anchor)), escaped, flags=re.IGNORECASE
        )
        if not match:
            return escaped
        start, end = match.span()
        return f"{escaped[:start]}<mark>{escaped[start:end]}</mark>{escaped[end:]}"


class ContentImportState(models.Model):
    """Fingerprint of the bundled content most recently imported."""

    key = models.CharField(max_length=32, primary_key=True)
    fingerprint = models.CharField(max_length=64)
    imported_at = models.DateTimeField(auto_now=True)


PERSONAL_QUESTION_RESPONSE_MAX_LENGTH = 10_000


class PersonalQuestionResponse(models.Model):
    """A learner-owned response to a reusable expression question."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="personal_question_responses",
    )
    task = models.ForeignKey(
        Task,
        on_delete=models.CASCADE,
        related_name="personal_question_responses",
    )
    question_key = models.CharField(max_length=120)
    body = models.TextField(max_length=PERSONAL_QUESTION_RESPONSE_MAX_LENGTH)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "task", "question_key"],
                name="unique_user_task_question_response",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "task", "updated_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.user_id} · {self.task_id} · {self.question_key}"


PERSONAL_TASK_RESPONSE_MAX_LENGTH = 10_000


class PersonalTaskResponse(models.Model):
    """A learner-owned response to a whole expression task."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="personal_task_responses",
    )
    task = models.ForeignKey(
        Task,
        on_delete=models.CASCADE,
        related_name="personal_task_responses",
    )
    body = models.TextField(max_length=PERSONAL_TASK_RESPONSE_MAX_LENGTH)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "task"],
                name="unique_user_task_response",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user_id} · {self.task_id}"


class MemoryQuestionProgress(models.Model):
    """A reusable expression question marked as learned by one learner."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="memory_question_progress",
    )
    memory_number = models.PositiveSmallIntegerField()
    question_key = models.CharField(max_length=96)
    completed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["memory_number", "completed_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "memory_number", "question_key"],
                name="unique_memory_question_progress",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.user} · Mémoire {self.memory_number} · "
            f"{self.question_key}"
        )


class ThemeVocabularyProgress(models.Model):
    """A theme-vocabulary phrase explicitly marked as learned."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="theme_vocabulary_progress",
    )
    phrase = models.ForeignKey(
        Phrase,
        on_delete=models.CASCADE,
        related_name="explicit_learning_progress",
    )
    completed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["completed_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "phrase"],
                name="unique_theme_vocabulary_progress",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user} · {self.phrase.phrase_id} · learned"


class LearningLessonProgress(models.Model):
    """A learner's progress through one source-controlled Learn lesson."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="learning_lesson_progress",
    )
    lesson_id = models.CharField(max_length=80)
    started_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ["started_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "lesson_id"],
                name="unique_user_learning_lesson_progress",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "completed_at"],
                name="study_learn_user_id_ed46af_idx",
            ),
        ]

    def __str__(self) -> str:
        status = "completed" if self.completed_at else "started"
        return f"{self.user} · {self.lesson_id} · {status}"


class CourseAttempt(models.Model):
    """Frozen selected item keys and first submitted results, not proficiency."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="course_attempts",
    )
    lesson_id = models.CharField(max_length=80)
    content_version = models.CharField(max_length=64)
    mode = models.CharField(
        max_length=8, choices=[(value, value) for value in ("practice", "check", "review")]
    )
    status = models.CharField(
        max_length=9, default="active",
        choices=[(value, value) for value in ("active", "completed", "abandoned")],
    )
    snapshot = models.JSONField()
    events = models.JSONField(default=list)
    results = models.JSONField(default=dict)
    independent = models.BooleanField(default=False)
    criterion_met = models.BooleanField(default=False)
    started_at = models.DateTimeField(default=timezone.now)
    submitted_at = models.DateTimeField(null=True, blank=True)
    review_of = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="reviews"
    )

    class Meta:
        ordering = ["-started_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "lesson_id", "mode"],
                condition=Q(status="active"), name="unique_active_course_attempt",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "lesson_id"], name="course_user_lesson_idx"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            frozen = (
                "user_id", "lesson_id", "content_version", "mode", "snapshot",
                "independent", "started_at", "review_of_id",
            )
            if any(getattr(self, field) != getattr(original, field) for field in frozen):
                raise ValidationError("Course attempt content and selection are immutable.")
            if original.status != "active":
                if any(getattr(self, field) != getattr(original, field) for field in (
                    "status", "events", "results", "criterion_met", "submitted_at",
                )):
                    raise ValidationError("Submitted course results are immutable.")
            if self.events[:len(original.events)] != original.events:
                raise ValidationError("Course events are append-only.")
        super().save(*args, **kwargs)


class CourseExposureIndex(models.Model):
    """Presence certifies that every allocated item in an attempt was indexed."""

    attempt = models.OneToOneField(
        CourseAttempt, primary_key=True, on_delete=models.CASCADE,
        related_name="exposure_index",
    )


class CourseItemExposure(models.Model):
    """Derived allocation identities, never answers or scored progress."""

    attempt = models.ForeignKey(
        CourseAttempt, on_delete=models.CASCADE, related_name="item_exposures",
    )
    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="course_item_exposures",
    )
    lesson_id = models.CharField(max_length=80)
    item_id = models.CharField(max_length=80)
    exposure_key = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "item_id"], name="unique_course_item_exposure",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "exposure_key"], name="course_exposure_user_key"),
            models.Index(
                fields=["user", "lesson_id", "item_id"], name="course_exposure_user_item",
            ),
        ]


class CourseProduction(models.Model):
    """An unscored learner response and the original task used for self-review."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="course_productions",
    )
    lesson_id = models.CharField(max_length=80)
    content_version = models.CharField(max_length=64)
    task_snapshot = models.JSONField()
    body = models.TextField()
    created_at = models.DateTimeField(default=timezone.now)
    self_reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["user", "lesson_id"], name="production_user_lesson_idx"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            if any(getattr(self, field) != getattr(original, field) for field in (
                "user_id", "lesson_id", "content_version", "task_snapshot", "body", "created_at",
            )):
                raise ValidationError("Production responses are immutable; submit a new response.")
        super().save(*args, **kwargs)


class LiveSimulation(models.Model):
    """A transcribed oral practice session, kept so its debrief and report can be reopened."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="live_simulations",
    )
    subject_key = models.CharField(max_length=120, blank=True)
    snapshot = models.JSONField(default=dict)
    rows = models.JSONField()
    elapsed_ms = models.PositiveIntegerField(default=0)
    report = models.JSONField(null=True, blank=True)
    provider_reports = models.JSONField(default=dict, blank=True)
    evaluation_claims = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["user", "subject_key", "-created_at"], name="live_simulation_user_subject"),
        ]


class OralEvaluationJob(models.Model):
    simulation = models.ForeignKey(LiveSimulation, on_delete=models.CASCADE, related_name="evaluation_jobs")
    provider = models.CharField(max_length=16)
    copilot_link_id = models.PositiveBigIntegerField(null=True)
    refresh_version = models.PositiveIntegerField(null=True)
    queued_at = models.DateTimeField(default=timezone.now)
    lease_id = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    executions = models.PositiveSmallIntegerField(default=0)
    error_status = models.PositiveSmallIntegerField(default=0)
    error = models.CharField(max_length=500, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["simulation", "provider"], name="oral_eval_one_job_per_provider"),
        ]
        indexes = [
            models.Index(fields=["queued_at"], condition=Q(error_status=0), name="oral_eval_pending_jobs"),
        ]


class EO2TopicStatus(models.Model):
    """Simulation completion, independent of ordinary subject study progress."""

    user = models.ForeignKey(django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    subject_key = models.CharField(max_length=120, blank=True)
    done = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "subject_key"], name="eo2_one_topic_status"),
        ]


class EO2PracticeAttempt(models.Model):
    """A completed practice turn sequence, without a second copy of the transcript."""

    user = models.ForeignKey(django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    subject_key = models.CharField(max_length=120, blank=True)
    attempt = models.UUIDField()
    vocal = models.BooleanField(default=False)
    live_simulation = models.OneToOneField(LiveSimulation, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "attempt"], name="eo2_one_practice_attempt"),
        ]
        indexes = [models.Index(fields=["user", "subject_key", "-created_at"], name="eo2_practice_by_topic")]


class ComprehensionMode(models.TextChoices):
    ECRITE = "ecrite", "Écrite"
    ORALE = "orale", "Orale"


class ComprehensionTest(models.Model):
    """A persisted written- or oral-comprehension practice test."""

    slug = models.SlugField(unique=True, max_length=64)
    mode = models.CharField(
        max_length=8,
        choices=ComprehensionMode.choices,
        default=ComprehensionMode.ECRITE,
    )
    number = models.PositiveSmallIntegerField()
    title = models.CharField(max_length=80)
    description = models.CharField(max_length=240, blank=True)
    expected_question_count = models.PositiveSmallIntegerField(default=36)
    order = models.PositiveSmallIntegerField(default=0)
    is_published = models.BooleanField(default=False, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["mode", "order", "number"]
        constraints = [
            models.UniqueConstraint(
                fields=["mode", "number"],
                condition=Q(mode="ecrite") | Q(is_active=True),
                name="unique_comprehension_mode_test_number",
            ),
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def question_count(self) -> int:
        return self.questions.filter(is_active=True).count()


class ComprehensionTestCompletion(models.Model):
    """A learner's explicit completion marker for a comprehension test."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comprehension_test_completions",
    )
    test = models.ForeignKey(
        ComprehensionTest,
        on_delete=models.CASCADE,
        related_name="explicit_completions",
    )
    completed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["completed_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "test"],
                name="unique_comprehension_test_completion",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user} · {self.test} · completed"


class ComprehensionQuestion(models.Model):
    """One bilingual multiple-choice item within a comprehension test."""

    test = models.ForeignKey(
        ComprehensionTest,
        on_delete=models.CASCADE,
        related_name="questions",
    )
    content_key = models.CharField(max_length=120, unique=True)
    number = models.PositiveSmallIntegerField()
    passage_fr = models.TextField()
    passage_en = models.TextField(blank=True)
    prompt_fr = models.TextField()
    prompt_en = models.TextField(blank=True)
    correct_explanation = models.TextField(blank=True)
    listening = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)

    @property
    def reading(self):
        # Notebook extras share the original JSON column; CE has no audio script.
        return self.listening.get("reading", {})

    class Meta:
        ordering = ["test__order", "number"]
        constraints = [
            models.UniqueConstraint(
                fields=["test", "number"],
                name="unique_comprehension_test_question",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.test.title} · Q{self.number}"


class ComprehensionQuestionOverride(models.Model):
    """A question that differs from its test's completion or opts out of its bookmark."""

    class Kind(models.TextChoices):
        COMPLETED = "completed", "Terminé"
        RETRY = "retry", "À refaire"

    user = models.ForeignKey(django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    question = models.ForeignKey(ComprehensionQuestion, on_delete=models.CASCADE)
    kind = models.CharField(max_length=10, choices=Kind.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "question", "kind"], name="unique_comprehension_question_override",
            ),
        ]


class ComprehensionChoice(models.Model):
    """A possible response and its post-answer rationale."""

    question = models.ForeignKey(
        ComprehensionQuestion,
        on_delete=models.CASCADE,
        related_name="choices",
    )
    letter = models.CharField(max_length=1)
    text_fr = models.TextField()
    text_en = models.TextField(blank=True)
    rationale = models.TextField(blank=True)
    is_correct = models.BooleanField(default=False, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["letter"]
        constraints = [
            models.UniqueConstraint(
                fields=["question", "letter"],
                name="unique_comprehension_question_choice",
            ),
            models.CheckConstraint(
                condition=Q(letter__in=["A", "B", "C", "D"]),
                name="valid_comprehension_choice_letter",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.question} · {self.letter}"


class ComprehensionAttemptStatus(models.TextChoices):
    IN_PROGRESS = "in_progress", "En cours"
    COMPLETED = "completed", "Terminé"
    ABANDONED = "abandoned", "Abandonné"


class ComprehensionAttempt(models.Model):
    """A learner-owned run through a comprehension test."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comprehension_attempts",
    )
    test = models.ForeignKey(
        ComprehensionTest,
        on_delete=models.PROTECT,
        related_name="attempts",
    )
    status = models.CharField(
        max_length=16,
        choices=ComprehensionAttemptStatus.choices,
        default=ComprehensionAttemptStatus.IN_PROGRESS,
        db_index=True,
    )
    current_question = models.PositiveSmallIntegerField(default=1)
    counts_for_progress = models.BooleanField(default=True, db_default=True)
    is_simulation = models.BooleanField(default=False, db_default=False)
    audio_played = models.BooleanField(default=False, db_default=False)
    score = models.PositiveSmallIntegerField(null=True, blank=True)
    total_questions = models.PositiveSmallIntegerField(default=0)
    content_snapshot = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "test", "is_simulation"],
                condition=Q(status=ComprehensionAttemptStatus.IN_PROGRESS),
                name="unique_active_comprehension_attempt",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "test", "status"]),
        ]

    def __str__(self) -> str:
        return f"{self.user} · {self.test} · {self.get_status_display()}"

    @property
    def answered_count(self) -> int:
        return self.answers.count()

    @property
    def percentage(self) -> int:
        if self.score is None or not self.total_questions:
            return 0
        return round((self.score / self.total_questions) * 100)


class ComprehensionAnswer(models.Model):
    """A submitted answer, revisable only during a reading simulation."""

    attempt = models.ForeignKey(
        ComprehensionAttempt,
        on_delete=models.CASCADE,
        related_name="answers",
    )
    question = models.ForeignKey(
        ComprehensionQuestion,
        on_delete=models.PROTECT,
        related_name="submitted_answers",
    )
    selected_choice = models.ForeignKey(
        ComprehensionChoice,
        on_delete=models.PROTECT,
        related_name="submitted_answers",
        null=True,
        blank=True,
    )
    is_correct = models.BooleanField()
    question_snapshot = models.JSONField(default=dict, blank=True)
    submitted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["question__number"]
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "question"],
                name="unique_comprehension_attempt_answer",
            ),
            models.CheckConstraint(
                condition=Q(selected_choice__isnull=False) | Q(is_correct=False),
                name="comprehension_reveal_no_credit",
            ),
        ]

    def clean(self):
        super().clean()
        if self.question_id and self.attempt_id:
            if self.question.test_id != self.attempt.test_id:
                raise ValidationError("The question does not belong to this test.")
        if self.question_id and self.selected_choice_id:
            if self.selected_choice.question_id != self.question_id:
                raise ValidationError("The choice does not belong to this question.")

    @property
    def selected_letter(self) -> str:
        return self.selected_choice.letter if self.selected_choice_id else ""

    def __str__(self) -> str:
        return f"{self.attempt} · Q{self.question.number}: {self.selected_letter or 'Réponse consultée'}"


class ComprehensionQuestionStudy(models.Model):
    """One bookmark per learner and question, independent of attempts and completion."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comprehension_question_studies",
        # The unique constraint below already indexes ``user`` first, so the
        # default single-column foreign key index would be redundant.
        db_index=False,
    )
    question = models.ForeignKey(
        ComprehensionQuestion,
        on_delete=models.CASCADE,
        related_name="study_markers",
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["question__test__order", "question__number", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "question"],
                name="unique_comprehension_question_study",
            ),
        ]
        verbose_name_plural = "comprehension question studies"

    def __str__(self) -> str:
        return f"{self.user} · {self.question} · à étudier"


class AnnotationKind(models.TextChoices):
    NOTE = "note", "Note"
    HIGHLIGHT = "highlight", "Highlight"


class Annotation(models.Model):
    """A private note or persistent page highlight owned by one learner."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="study_annotations",
    )
    task = models.ForeignKey(
        Task,
        on_delete=models.SET_NULL,
        related_name="annotations",
        null=True,
        blank=True,
    )
    kind = models.CharField(max_length=12, choices=AnnotationKind.choices)
    title = models.CharField(max_length=160, blank=True)
    body = models.TextField(blank=True)
    quote = models.TextField(blank=True)
    source_path = models.CharField(max_length=500, blank=True)
    source_key = models.CharField(max_length=200, blank=True)
    source_title = models.CharField(max_length=300, blank=True)
    start_offset = models.PositiveIntegerField(null=True, blank=True)
    end_offset = models.PositiveIntegerField(null=True, blank=True)
    prefix = models.CharField(max_length=160, blank=True)
    suffix = models.CharField(max_length=160, blank=True)
    response_anchor = models.JSONField(default=dict, db_default={}, blank=True, editable=False)
    hidden_on_source = models.BooleanField(default=False, db_default=False, editable=False)
    study_later = models.BooleanField(default=False, db_index=True)
    is_pinned = models.BooleanField(default=False, db_default=False)
    completed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    source_prompt = models.ForeignKey(
        Prompt, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="source_annotations",
    )

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "user",
                    "source_path",
                    "source_key",
                    "start_offset",
                    "end_offset",
                ],
                condition=Q(kind=AnnotationKind.HIGHLIGHT, hidden_on_source=False),
                name="unique_user_source_highlight",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "task", "kind", "updated_at"]),
            models.Index(fields=["user", "source_path", "kind"]),
            models.Index(
                fields=["user", "kind", "-created_at", "-id"],
                name="annotation_user_kind_created",
            ),
            models.Index(
                fields=["user", "task", "kind", "-created_at", "-id"],
                name="annotation_scope_created",
            ),
        ]

    def clean(self):
        super().clean()
        if self.kind == AnnotationKind.NOTE:
            if not self.body.strip() and not self.quote.strip():
                raise ValidationError("A note must contain text or a selected excerpt.")
            return
        if self.kind == AnnotationKind.HIGHLIGHT:
            if (
                not self.quote
                or self.start_offset is None
                or self.end_offset is None
                or self.end_offset <= self.start_offset
            ):
                raise ValidationError(
                    "A highlight requires selected text and valid page offsets."
                )

    def __str__(self) -> str:
        text = self.title or self.body or self.quote
        return f"{self.get_kind_display()}: {text[:60]}"

    @property
    def completed(self) -> bool:
        return self.completed_at is not None


# --------------------------------------------------------------------------
# Study layer: spaced repetition
# --------------------------------------------------------------------------


class CardType(models.TextChoices):
    SPINE = "spine", "Response spine"
    PHRASE_PRODUCTION = "phrase_prod", "Phrase — production"
    PHRASE_RECOGNITION = "phrase_recog", "Phrase — recognition"


class CardState(models.TextChoices):
    NEW = "new", "New"
    LEARNING = "learning", "Learning"
    REVIEW = "review", "Review"
    RELEARNING = "relearning", "Relearning"


class Rating(models.IntegerChoices):
    AGAIN = 1, "Again"
    HARD = 2, "Hard"
    GOOD = 3, "Good"
    EASY = 4, "Easy"


class CardQuerySet(models.QuerySet):
    def current_content(self):
        from study.catalogue.retirement import retired_vocabulary, written_response_ids

        return self.filter(
            Q(response__is_active=True) | Q(phrase__is_active=True)
        ).exclude(
            response_id__in=written_response_ids(),
        ).filter(~models.Exists(
            retired_vocabulary().filter(pk=models.OuterRef("phrase_id")),
        ))

    def active(self):
        return self.current_content().filter(suspended=False)

    def due_reviews(self, now=None):
        now = now or timezone.now()
        return self.active().filter(
            state__in=[
                CardState.LEARNING,
                CardState.REVIEW,
                CardState.RELEARNING,
            ],
            due__lte=now,
        )

    def new_cards(self):
        return self.active().filter(state=CardState.NEW)


class Card(models.Model):
    """A reviewable item with its own SM-2 scheduling state."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="study_cards",
        null=True,
        blank=True,
    )
    card_type = models.CharField(max_length=16, choices=CardType.choices)
    response = models.ForeignKey(
        Response,
        on_delete=models.CASCADE,
        related_name="cards",
        null=True,
        blank=True,
    )
    phrase = models.ForeignKey(
        Phrase,
        on_delete=models.CASCADE,
        related_name="cards",
        null=True,
        blank=True,
    )

    state = models.CharField(
        max_length=12, choices=CardState.choices, default=CardState.NEW
    )
    due = models.DateTimeField(null=True, blank=True, db_index=True)
    interval_days = models.FloatField(default=0.0)
    ease = models.FloatField(default=2.5)
    reps = models.PositiveIntegerField(default=0)
    lapses = models.PositiveIntegerField(default=0)
    learning_step = models.PositiveSmallIntegerField(default=0)
    last_reviewed = models.DateTimeField(null=True, blank=True)
    last_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    projection_review_boundary = models.PositiveBigIntegerField(default=0, db_default=0)
    needs_revisit = models.BooleanField(default=False, db_index=True)
    revisit_added_at = models.DateTimeField(null=True, blank=True)
    suspended = models.BooleanField(default=False)
    started_at = models.DateTimeField(null=True, blank=True, db_index=True)
    response_practice_started_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
    )
    subject_completed_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
    )
    subject_status_reset_at = models.DateTimeField(null=True, blank=True)
    # When a reset sujet became active again; earlier activity no longer counts as its start.
    subject_started_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    objects = CardQuerySet.as_manager()

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                name="card_has_exactly_one_target",
                check=(
                    Q(response__isnull=False, phrase__isnull=True)
                    | Q(response__isnull=True, phrase__isnull=False)
                ),
            ),
            models.UniqueConstraint(
                fields=["user", "card_type", "response"],
                name="unique_user_response_card",
            ),
            models.UniqueConstraint(
                fields=["user", "card_type", "phrase"],
                name="unique_user_phrase_card",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "state", "due"]),
            models.Index(fields=["state", "due"]),
            models.Index(fields=["card_type"]),
        ]

    def __str__(self) -> str:
        return f"{self.get_card_type_display()} #{self.pk}"

    @property
    def theme(self) -> Theme | None:
        if self.response_id:
            return self.response.theme
        return None

    @property
    def is_new(self) -> bool:
        return self.state == CardState.NEW

    @property
    def is_due(self) -> bool:
        if self.state == CardState.NEW:
            return False
        return self.due is not None and self.due <= timezone.now()

    @property
    def has_started(self) -> bool:
        return self.started_at is not None or self.state != CardState.NEW

    @property
    def progress_status(self) -> str:
        if self.state == CardState.REVIEW and self.interval_days >= 21:
            return "done"
        if self.has_started:
            return "active"
        return "new"

    @property
    def progress_label(self) -> str:
        return {
            "done": "Maîtrisée",
            "active": "En cours",
            "new": "À commencer",
        }[self.progress_status]


class OralStateSnapshot(models.Model):
    """Append-only recovery material; live source rows and review logs also survive."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        null=True, blank=True, related_name="oral_state_snapshots",
    )
    response = models.ForeignKey(
        Response, on_delete=models.PROTECT, related_name="state_snapshots",
    )
    kind = models.CharField(max_length=24)
    source_id = models.PositiveBigIntegerField()
    digest = models.CharField(max_length=64)
    payload = models.JSONField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["kind", "source_id", "digest"],
                name="unique_oral_state_snapshot",
            ),
        ]


class ReviewSession(models.Model):
    """Per-user pointer to the unfinished card and its deck scope."""

    user = models.OneToOneField(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="review_session",
        null=True,
        blank=True,
    )
    current_card = models.ForeignKey(
        Card,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    previous_card = models.ForeignKey(
        Card,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    previous_review = models.ForeignKey(
        "ReviewLog",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    scope = models.JSONField(default=dict, blank=True)
    revisit_seen_card_ids = models.JSONField(default=list, blank=True)
    presentation_token = models.CharField(max_length=64, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls, user=None) -> "ReviewSession":
        if user is not None and getattr(user, "is_authenticated", False):
            obj, _ = cls.objects.get_or_create(user=user)
            return obj
        obj = cls.objects.filter(user__isnull=True).order_by("pk").first()
        return obj or cls.objects.create()


class ReviewLog(models.Model):
    """One recorded grade, enabling retention and workload statistics."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="study_review_logs",
        null=True,
        blank=True,
    )
    card = models.ForeignKey(
        Card, on_delete=models.CASCADE, related_name="reviews"
    )
    reviewed_at = models.DateTimeField(default=timezone.now, db_index=True)
    rating = models.PositiveSmallIntegerField(choices=Rating.choices)
    state_before = models.CharField(max_length=12, choices=CardState.choices)
    state_after = models.CharField(max_length=12, choices=CardState.choices)
    interval_before = models.FloatField(default=0.0)
    interval_after = models.FloatField(default=0.0)
    ease_before = models.FloatField(default=2.5)
    ease_after = models.FloatField(default=2.5)
    elapsed_ms = models.PositiveIntegerField(default=0)
    card_before = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-reviewed_at"]

    def __str__(self) -> str:
        return f"{self.card_id} · {self.get_rating_display()}"


class StudyPageUsage(models.Model):
    """Daily page counts by area, without URLs, searches or page content."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="study_page_usage",
    )
    day = models.DateField(db_index=True)
    area = models.CharField(max_length=16)
    views = models.PositiveIntegerField(default=1)
    last_seen_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "day", "area"], name="unique_daily_study_area"),
        ]


class AccountAccess(models.Model):
    """Independent practice and exam grants; accounts without a row have full access."""

    TASKS = {"ee": (1, 2, 3), "eo": (1, 2, 3)}
    SIMULATION_TASKS = {"ee": (1, 2, 3), "eo": (2, 3)}

    user = models.OneToOneField(
        django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="feature_access",
    )
    learn = models.BooleanField(default=True)
    comprehension = models.BooleanField(default=True)
    expression = models.BooleanField(default=True)
    ce = models.BooleanField(default=True)
    co = models.BooleanField(default=True)
    ee = models.BooleanField(default=True)
    eo = models.BooleanField(default=True)
    ee1 = models.BooleanField(default=True)
    ee2 = models.BooleanField(default=True)
    ee3 = models.BooleanField(default=True)
    eo1 = models.BooleanField(default=True)
    eo2 = models.BooleanField(default=True)
    eo3 = models.BooleanField(default=True)
    sim_comprehension = models.BooleanField(default=True)
    sim_expression = models.BooleanField(default=True)
    sim_ce = models.BooleanField(default=True)
    sim_co = models.BooleanField(default=True)
    sim_ee = models.BooleanField(default=True)
    sim_eo = models.BooleanField(default=True)
    sim_ee1 = models.BooleanField(default=True)
    sim_ee2 = models.BooleanField(default=True)
    sim_ee3 = models.BooleanField(default=True)
    sim_eo2 = models.BooleanField(default=True)
    sim_eo3 = models.BooleanField(default=True)

    def task_slugs(self, part, *, simulation=False):
        if not (self.sim_expression if simulation else self.expression):
            return []
        numbers = self.SIMULATION_TASKS if simulation else self.TASKS
        key = f"sim_{part}" if simulation else part
        if part not in numbers or not getattr(self, key):
            return []
        return [f"tache-{n}" for n in numbers[part] if getattr(self, f"{key}{n}")]

    def can_practice(self, task):
        return not self.restricted_practice or (task is not None and task.slug in self.task_slugs(task.part.slug))

    @property
    def restricted_practice(self):
        return len(self.modes) != len(ComprehensionMode.values) or any(
            len(self.task_slugs(part)) != len(numbers) for part, numbers in self.TASKS.items()
        )

    @property
    def parts(self):
        return [part for part in self.TASKS if self.task_slugs(part)]

    @property
    def simulation_tasks(self):
        return {part: self.task_slugs(part, simulation=True) for part in self.SIMULATION_TASKS}

    @property
    def simulation_parts(self):
        return [part for part, tasks in self.simulation_tasks.items() if tasks]

    @property
    def modes(self):
        if not self.comprehension:
            return []
        return [mode for mode, enabled in (
            (ComprehensionMode.ECRITE, self.ce), (ComprehensionMode.ORALE, self.co),
        ) if enabled]

    @property
    def simulation_modes(self):
        if not self.sim_comprehension:
            return []
        return [mode for mode, enabled in (
            (ComprehensionMode.ECRITE, self.sim_ce), (ComprehensionMode.ORALE, self.sim_co),
        ) if enabled]

    @property
    def simulations(self):
        return bool(self.simulation_modes or self.simulation_parts)


class Settings(models.Model):
    """Legacy per-user study record retained for learner ownership migration."""

    user = models.OneToOneField(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="study_settings",
        null=True,
        blank=True,
    )
    new_cards_per_day = models.PositiveIntegerField(default=15)
    max_reviews_per_day = models.PositiveIntegerField(default=200)
    provisioned_content_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        default="",
    )

    class Meta:
        verbose_name_plural = "settings"

    def __str__(self) -> str:
        return "Study settings"

    @classmethod
    def load(cls, user=None) -> "Settings":
        if user is not None and getattr(user, "is_authenticated", False):
            obj, _ = cls.objects.get_or_create(user=user)
            return obj
        obj = cls.objects.filter(user__isnull=True).order_by("pk").first()
        return obj or cls.objects.create()


class LoginThrottle(models.Model):
    """Database-backed rate-limit counter without storing raw identifiers."""

    key_hash = models.CharField(max_length=64, primary_key=True)
    failures = models.PositiveSmallIntegerField(default=0)
    window_started_at = models.DateTimeField(default=timezone.now)
    locked_until = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)


class AccountRecoveryCode(models.Model):
    """A one-time, high-entropy account recovery code stored as a keyed digest."""

    user = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recovery_codes",
    )
    token_digest = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=timezone.now)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["user", "used_at"]),
        ]
