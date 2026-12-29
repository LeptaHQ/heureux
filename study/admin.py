from django.contrib import admin
from django.contrib.admin.actions import delete_selected
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin
from django.db import transaction
from django.urls import reverse
from django.utils.html import format_html

from .accounts.permissions import is_account_admin
from .accounts.services import delete_learner_accounts
from .forms import LearnerCreationForm
from .models import (
    Annotation,
    Argument,
    Card,
    ComprehensionAnswer,
    ComprehensionAttempt,
    ComprehensionChoice,
    ComprehensionQuestion,
    ComprehensionQuestionStudy,
    ComprehensionTest,
    ComprehensionTestCompletion,
    Family,
    LearningLessonProgress,
    LoginThrottle,
    Phrase,
    PhraseCategory,
    Prompt,
    Response,
    ReviewLog,
    ReviewSession,
    Settings,
    Theme,
    ThemeVocabularyProgress,
    WritingSujetCompletion,
)


User = get_user_model()
admin.site.unregister(User)


@admin.register(User)
class AccountAdmin(UserAdmin):
    add_form = LearnerCreationForm
    add_fieldsets = ((None, {"fields": ("username", "pin", "pin_confirm")}),)
    fieldsets = ((None, {"fields": ("username", "is_active")}),)
    list_display = ("username", "is_active", "access_link", "last_login", "date_joined")
    list_filter = ("is_active",)
    search_fields = ("username",)
    actions = ("delete_selected",)

    @admin.display(description="Parcours")
    def access_link(self, obj):
        if not is_account_admin(obj):
            return format_html('<a href="{}">Gérer les accès</a>', reverse("study:account_access", args=[obj.pk]))

    def get_readonly_fields(self, request, obj=None):
        return ("username",) if obj else ()

    def has_add_permission(self, request):
        return is_account_admin(request.user) and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return is_account_admin(request.user) and obj != request.user and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return is_account_admin(request.user) and obj != request.user and super().has_delete_permission(request, obj)

    def action_checkbox(self, obj):
        return "Admin" if is_account_admin(obj) else super().action_checkbox(obj)

    @admin.action(permissions=["delete"], description="Supprimer les comptes sélectionnés")
    @transaction.atomic
    def delete_selected(self, request, queryset):
        # Django's "select across pages" includes rows without a checkbox.
        return delete_selected(self, request, queryset.exclude(pk=request.user.pk))

    def get_deleted_objects(self, objs, request):
        # Don't enumerate thousands of private cards and notes on the confirmation page.
        accounts = [f"@{user.username} et ses données personnelles" for user in objs]
        return accounts, {self.opts.verbose_name_plural: len(accounts)}, set(), []

    def delete_model(self, request, obj):
        delete_learner_accounts(User.objects.filter(pk=obj.pk))

    def delete_queryset(self, request, queryset):
        delete_learner_accounts(queryset)


class ArgumentInline(admin.TabularInline):
    model = Argument
    extra = 0


class PromptInline(admin.TabularInline):
    model = Prompt
    extra = 0
    fields = ("theme", "number", "is_canonical", "text")


class ComprehensionQuestionInline(admin.TabularInline):
    model = ComprehensionQuestion
    extra = 0
    fields = ("number", "prompt_fr", "is_active")
    show_change_link = True


class ComprehensionChoiceInline(admin.TabularInline):
    model = ComprehensionChoice
    extra = 0


@admin.register(ComprehensionTest)
class ComprehensionTestAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "mode",
        "number",
        "is_published",
        "is_active",
        "expected_question_count",
    )
    list_filter = ("mode", "is_published", "is_active")
    inlines = [ComprehensionQuestionInline]


@admin.register(ComprehensionTestCompletion)
class ComprehensionTestCompletionAdmin(admin.ModelAdmin):
    list_display = ("user", "test", "completed_at")
    list_filter = ("test__mode", "test")
    readonly_fields = ("completed_at",)


@admin.register(ComprehensionQuestionStudy)
class ComprehensionQuestionStudyAdmin(admin.ModelAdmin):
    list_display = ("user", "question", "created_at")
    list_filter = ("question__test__mode", "question__test")
    readonly_fields = ("created_at",)


@admin.register(WritingSujetCompletion)
class WritingSujetCompletionAdmin(admin.ModelAdmin):
    list_display = ("user", "sujet", "completed_at")
    list_filter = ("sujet__task", "sujet__category")
    readonly_fields = ("completed_at",)


@admin.register(ThemeVocabularyProgress)
class ThemeVocabularyProgressAdmin(admin.ModelAdmin):
    list_display = ("user", "phrase", "completed_at")
    list_filter = ("phrase__category",)
    readonly_fields = ("completed_at",)


@admin.register(LearningLessonProgress)
class LearningLessonProgressAdmin(admin.ModelAdmin):
    list_display = ("user", "lesson_id", "started_at", "completed_at")
    list_filter = ("completed_at",)
    search_fields = ("user__username", "lesson_id")
    readonly_fields = ("started_at",)


@admin.register(ComprehensionQuestion)
class ComprehensionQuestionAdmin(admin.ModelAdmin):
    list_display = ("test", "number", "prompt_fr", "is_active")
    list_filter = ("test", "is_active")
    search_fields = ("passage_fr", "prompt_fr")
    inlines = [ComprehensionChoiceInline]


@admin.register(ComprehensionAttempt)
class ComprehensionAttemptAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "test",
        "status",
        "score",
        "total_questions",
        "started_at",
        "completed_at",
    )
    list_filter = ("test", "status")
    readonly_fields = ("started_at", "updated_at", "completed_at")


@admin.register(ComprehensionAnswer)
class ComprehensionAnswerAdmin(admin.ModelAdmin):
    list_display = (
        "attempt",
        "question",
        "selected_choice",
        "is_correct",
        "submitted_at",
    )
    list_filter = ("is_correct", "question__test")


@admin.register(Theme)
class ThemeAdmin(admin.ModelAdmin):
    list_display = ("display_name", "name", "order", "icon", "color")
    ordering = ("order",)


@admin.register(Family)
class FamilyAdmin(admin.ModelAdmin):
    list_display = ("name", "order")
    ordering = ("order",)


@admin.register(Response)
class ResponseAdmin(admin.ModelAdmin):
    list_display = ("id", "theme", "family", "short_prompt")
    list_filter = ("theme", "family")
    search_fields = ("prompt", "body")
    inlines = [ArgumentInline, PromptInline]

    @admin.display(description="Prompt")
    def short_prompt(self, obj):
        return obj.prompt[:80]


@admin.register(Prompt)
class PromptAdmin(admin.ModelAdmin):
    list_display = ("label", "theme", "number", "is_canonical")
    list_filter = ("theme", "is_canonical")
    search_fields = ("text",)


@admin.register(PhraseCategory)
class PhraseCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "order")
    ordering = ("order",)


@admin.register(Phrase)
class PhraseAdmin(admin.ModelAdmin):
    list_display = ("phrase_id", "tier", "category", "expression")
    list_filter = ("tier", "category")
    search_fields = ("expression", "english_cue", "example")


@admin.register(Card)
class CardAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "card_type",
        "state",
        "started_at",
        "response_practice_started_at",
        "subject_completed_at",
        "due",
        "interval_days",
        "ease",
        "reps",
        "lapses",
        "suspended",
    )
    list_filter = ("user", "card_type", "state", "suspended")


@admin.register(ReviewLog)
class ReviewLogAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "card",
        "reviewed_at",
        "rating",
        "state_before",
        "state_after",
    )
    list_filter = ("user", "rating", "state_after")
    date_hierarchy = "reviewed_at"


@admin.register(Settings)
class SettingsAdmin(admin.ModelAdmin):
    list_display = ("user", "new_cards_per_day", "max_reviews_per_day")


admin.site.register(ReviewSession)
admin.site.register(LoginThrottle)
admin.site.register(Annotation)
