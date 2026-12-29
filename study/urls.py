from django.urls import path, register_converter

from . import views
from .navigation.routing import FORMULATION_ROUTE_NAMES
from .views import account, audio, course, eo2_live, eo2_practice, formulations, github_copilot, offline, simulation, writing_simulation


class ExpressionPartConverter:
    regex = "orale|ecrite"
    path_to_slug = {
        "orale": "eo",
        "ecrite": "ee",
    }
    slug_to_path = {
        "eo": "orale",
        "ee": "ecrite",
    }

    def to_python(self, value):
        return self.path_to_slug[value]

    def to_url(self, value):
        path_value = self.slug_to_path.get(value)
        if path_value is None:
            raise ValueError(f"Unsupported expression part: {value}")
        return path_value


class OverviewPartConverter(ExpressionPartConverter):
    """Overview pages exist outside EO Tâche 3 only."""

    regex = r"ecrite|orale(?!/tache-3/)"


register_converter(ExpressionPartConverter, "expression_part")


def _writing_simulation_routes():
    for spec in writing_simulation.SPECS.values():
        names = spec.route_names
        for suffix, view, action in (
            ("", writing_simulation.setup, "setup"),
            ("sujets/", writing_simulation.subject_picker, "picker"),
            ("commencer/", writing_simulation.start, "start"),
            ("supprimer/", writing_simulation.delete, "delete"),
            ("<uuid:attempt_id>/temps/", writing_simulation.update_timer, "timer"),
            ("<uuid:attempt_id>/bilan/", writing_simulation.evaluate, "evaluate"),
            ("<uuid:attempt_id>/", writing_simulation.attempt, "attempt"),
        ):
            yield path(f"simulation/ecrite/{spec.task_slug}/{suffix}", view, {"spec": spec},
                       name=names[action].removeprefix("study:"))
register_converter(OverviewPartConverter, "overview_part")

app_name = "study"


def _formulation_routes():
    for tache, names in FORMULATION_ROUTE_NAMES.items():
        base = f"expression/ecrite/tache-{tache}/formulations/"
        for suffix, view, kind in (
            ("", formulations.formulations, "directory"),
            ("recherche/", formulations.formulation_collection, "search"),
            ("essentiels/", formulations.formulation_collection, "essentials"),
            ("essentiels/<slug:slug>/", formulations.formulation_collection, "function"),
            ("themes/<slug:slug>/", formulations.formulation_collection, "theme"),
            ("langue/<slug:slug>/", formulations.formulation_language_reference, "language"),
            ("langue/<slug:slug>/<slug:item_id>/progression/", formulations.formulation_language_learned, "language_progress"),
            ("fiches/<slug:slug>/", formulations.formulation_entry, "entry"),
            ("progression/<slug:slug>/", formulations.formulation_learned, "progress"),
        ):
            kwargs = {"tache": tache}
            if view is formulations.formulation_collection:
                kwargs["kind"] = kind
            yield path(base + suffix, view, kwargs, name=names[kind].removeprefix("study:"))


def _studio_routes(base, publication, task_slug, name):
    return [
        path(base + subject + suffix, view, {"task_slug": task_slug}, name=name + tail)
        for subject in ("", publication)
        for suffix, view, tail in (
            ("", eo2_live.oral_live, ""),
            ("token/", eo2_live.oral_live_token, "_token"),
            ("save/", eo2_live.oral_live_save, "_save"),
            ("evaluation/", eo2_live.oral_live_evaluation, "_evaluation"),
            ("delete/", eo2_live.oral_live_delete, "_delete"),
        )
    ]


urlpatterns = [
    path(
        "comprehension/orale/tests/<slug:test_slug>/audios/",
        audio.co_audio_playlist, name="co_audio_playlist",
    ),
    path(
        "comprehension/orale/audio/<int:question_id>/<str:fingerprint>/preparer/",
        audio.co_audio_prepare, name="co_audio_prepare",
    ),
    path(
        "comprehension/orale/audio/<int:question_id>/<str:fingerprint>/",
        audio.co_audio, name="co_audio",
    ),
    path(
        "expression/ecrite/tache-2/sujets/<int:sujet_id>/audios-enregistres/",
        audio.ee2_audio_playlist, name="ee2_audio_playlist",
    ),
    path(
        "expression/ecrite/tache-2/audio/<int:sujet_id>/<slug:track>/<str:fingerprint>/preparer/",
        audio.writing_audio_prepare, name="ee2_audio_prepare",
    ),
    path(
        "expression/ecrite/tache-2/audio/<int:sujet_id>/<slug:track>/<str:fingerprint>/",
        audio.writing_recording, name="ee2_audio",
    ),
    path(
        "expression/ecrite/tache-3/sujets/<int:prompt_id>/audios-enregistres/",
        audio.ee3_audio_playlist, name="ee3_audio_playlist",
    ),
    path(
        "expression/ecrite/tache-3/audio/<int:sujet_id>/<slug:track>/<str:fingerprint>/preparer/",
        audio.writing_audio_prepare, {"tache": 3}, name="ee3_audio_prepare",
    ),
    path(
        "expression/ecrite/tache-3/audio/<int:sujet_id>/<slug:track>/<str:fingerprint>/",
        audio.writing_recording, {"tache": 3}, name="ee3_audio",
    ),
    path(
        "expression/orale/tache-3/sujets/<int:prompt_id>/audios-enregistres/",
        audio.eo3_audio_playlist, name="eo3_audio_playlist",
    ),
    path(
        "expression/orale/tache-3/audio/<slug:group>/<str:fingerprint>/preparer/",
        audio.eo3_audio_prepare, name="eo3_audio_prepare",
    ),
    path("audio/francais/resoudre/", audio.french_audio_resolve, name="french_audio_resolve"),
    path("audio/francais/voix/", audio.french_audio_voices, name="french_audio_voices"),
    path("audio/francais/<str:fingerprint>/", audio.french_audio, name="french_audio"),
    path(
        "expression/orale/tache-3/audio/<slug:group>/<str:fingerprint>/",
        audio.eo3_audio,
        name="eo3_audio",
    ),
    # Account
    path("administration/", account.administration, name="administration"),
    path("administration/<int:learner_id>/", account.administration, name="account_access"),
    path("compte/connexion/", views.login_view, name="login"),
    path(
        "compte/recuperation/",
        views.recover_account,
        name="recover_account",
    ),
    path(
        "compte/codes-recuperation/",
        views.recovery_codes_view,
        name="recovery_codes",
    ),
    path("compte/deconnexion/", views.logout_view, name="logout"),
    path("compte/github/connecter/", github_copilot.authorize, name="github_copilot_authorize"),
    path("compte/github/retour/", github_copilot.callback, name="github_copilot_callback"),
    path("compte/github/deconnecter/", github_copilot.disconnect, name="github_copilot_disconnect"),
    path(
        "compte/parametres/",
        views.settings_view,
        name="settings",
    ),
    path(
        "compte/parametres/pin/",
        views.change_pin,
        name="change_pin",
    ),
    path(
        "compte/parametres/codes-recuperation/",
        views.regenerate_recovery_codes,
        name="regenerate_recovery_codes",
    ),
    path(
        "compte/parametres/progression/reinitialiser/",
        views.reset_progress,
        name="reset_progress",
    ),
    path(
        "compte/parametres/exporter/",
        views.export_account,
        name="export_account",
    ),
    path(
        "compte/parametres/supprimer/",
        views.delete_account,
        name="delete_account",
    ),
    # Main areas
    path("", views.dashboard, name="dashboard"),
    path("hors-ligne/", offline.library, name="offline_library"),
    path("hors-ligne/appareil/", offline.authorize_device, name="offline_device"),
    path("hors-ligne/tests/<slug:test_slug>/", offline.comprehension_test, name="offline_test"),
    path(
        "hors-ligne/<expression_part:part_slug>/<slug:task_slug>/<slug:theme_slug>/",
        offline.theme, name="offline_theme",
    ),
    path("apprendre/", views.learn, name="learn"),
    path("apprendre/cours/<slug:lesson_slug>/", views.learn_lesson,
         {"course": True}, name="course_lesson"),
    path("apprendre/cours/<slug:lesson_slug>/progression/", views.learn_lesson_progress,
         {"course": True}, name="course_lesson_progress"),
    path("apprendre/cours/<slug:lesson_slug>/commencer/", views.learn_lesson_start,
         {"course": True}, name="course_lesson_start"),
    path("apprendre/cours/<slug:lesson_slug>/pratique/", course.course_practice, name="course_practice"),
    path("apprendre/cours/<slug:lesson_slug>/production/", course.course_production_create,
         name="course_production_create"),
    path("apprendre/pratique/<uuid:attempt_id>/", course.course_attempt, name="course_attempt"),
    path("apprendre/production/<uuid:production_id>/", course.course_production, name="course_production"),
    path(
        "apprendre/<slug:lesson_slug>/",
        views.learn_lesson,
        name="learn_lesson",
    ),
    path(
        "apprendre/<slug:lesson_slug>/progression/",
        views.learn_lesson_progress,
        name="learn_lesson_progress",
    ),
    path(
        "apprendre/<slug:lesson_slug>/commencer/",
        views.learn_lesson_start,
        name="learn_lesson_start",
    ),
    path("comprehension/", views.comprehension_hub, name="comprehension_hub"),
    path("comprehension/custom/", views.custom_tests_publication, name="custom_tests_publication"),
    path("expression/", views.expression_hub, name="expression"),
    path("simulation/", simulation.hub, name="simulation"),
    path("simulation/<expression_part:part_slug>/", simulation.track, name="simulation_track"),
    path("simulation/ce/", views.comprehension_simulation, {"mode": "ecrite"}, name="reading_simulation"),
    path("simulation/co/", views.comprehension_simulation, {"mode": "orale"}, name="listening_simulation"),
    *_writing_simulation_routes(),
    path("simulation/orale/tache-2/sujets/", eo2_practice.picker, name="eo2_topic_picker"),
    path("simulation/orale/tache-3/sujets/", eo2_live.opinion_picker, name="eo3_topic_picker"),
    path("simulation/orale/tache-2/sujets/<slug:token>/statut/", eo2_practice.set_completion, name="eo2_topic_status"),
    path("simulation/orale/tache-2/sujets/<slug:token>/historique/", eo2_practice.history, name="eo2_topic_history"),
    path("simulation/orale/tache-2/sujets/<int:prompt_id>/repeter/", eo2_practice.legacy_rehearsal, name="eo2_rehearsal"),
    # Compréhension écrite (CE)
    path(
        "comprehension/ecrite/",
        views.comprehension_overview,
        name="comprehension_overview",
    ),
    path(
        "comprehension/ecrite/batches/<int:group_number>/",
        views.comprehension_group_detail,
        name="comprehension_group",
    ),
    path(
        "comprehension/ecrite/vocabulaire/",
        views.phrases,
        {"comprehension_mode": "ecrite"},
        name="comprehension_vocabulary",
    ),
    path(
        "comprehension/ecrite/a-etudier/",
        views.comprehension_study_list,
        {"mode": "ecrite"},
        name="comprehension_study_list",
    ),
    path(
        "comprehension/ecrite/mes-erreurs/",
        views.comprehension_study_list,
        {"mode": "ecrite", "errors": True},
        name="comprehension_error_list",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/vocabulaire/",
        views.phrases,
        {"comprehension_mode": "ecrite"},
        name="comprehension_test_vocabulary",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/vocabulaire/revision/",
        views.review,
        {"comprehension_mode": "ecrite"},
        name="comprehension_vocabulary_review",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/questions/<int:number>/",
        views.comprehension_question_study,
        {"mode": "ecrite"},
        name="comprehension_question_study",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/questions/<int:number>/"
        "a-etudier/",
        views.comprehension_question_study_toggle,
        {"mode": "ecrite"},
        name="comprehension_question_study_toggle",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/quick-review/",
        views.comprehension_quick_review,
        {"mode": "ecrite"},
        name="reading_quick_review",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/a-refaire/",
        views.comprehension_marker,
        {"mode": "ecrite"},
        name="comprehension_retry",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/questions/<int:number>/marqueurs/",
        views.comprehension_marker,
        {"mode": "ecrite"},
        name="comprehension_question_marker",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/seances/supprimer/",
        views.comprehension_session_delete,
        {"mode": "ecrite"},
        name="reading_session_delete",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/progression/",
        views.comprehension_test_completion,
        {"mode": "ecrite"},
        name="comprehension_test_completion",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/commencer/",
        views.comprehension_start,
        {"mode": "ecrite"},
        name="comprehension_start",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/tentatives/<int:attempt_id>/"
        "questions/<int:number>/",
        views.comprehension_question,
        {"mode": "ecrite"},
        name="comprehension_question",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/tentatives/"
        "<int:attempt_id>/resultats/",
        views.comprehension_results,
        {"mode": "ecrite"},
        name="comprehension_results",
    ),
    path(
        "comprehension/ecrite/tests/<slug:test_slug>/",
        views.comprehension_test_detail,
        {"mode": "ecrite"},
        name="comprehension_test",
    ),
    # Compréhension orale (CO)
    path(
        "comprehension/orale/",
        views.comprehension_oral_overview,
        name="comprehension_oral_overview",
    ),
    path(
        "comprehension/orale/batches/<int:group_number>/",
        views.comprehension_oral_group_detail,
        name="comprehension_oral_group",
    ),
    path(
        "comprehension/orale/vocabulaire/",
        views.phrases,
        {"comprehension_mode": "orale"},
        name="comprehension_oral_vocabulary",
    ),
    path(
        "comprehension/orale/a-etudier/",
        views.comprehension_study_list,
        {"mode": "orale"},
        name="comprehension_oral_study_list",
    ),
    path(
        "comprehension/orale/mes-erreurs/",
        views.comprehension_study_list,
        {"mode": "orale", "errors": True},
        name="comprehension_oral_error_list",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/vocabulaire/",
        views.phrases,
        {"comprehension_mode": "orale"},
        name="comprehension_oral_test_vocabulary",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/vocabulaire/revision/",
        views.review,
        {"comprehension_mode": "orale"},
        name="comprehension_oral_vocabulary_review",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/questions/<int:number>/",
        views.comprehension_question_study,
        {"mode": "orale"},
        name="comprehension_oral_question_study",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/questions/<int:number>/"
        "a-etudier/",
        views.comprehension_question_study_toggle,
        {"mode": "orale"},
        name="comprehension_oral_question_study_toggle",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/quick-review/",
        views.comprehension_quick_review,
        {"mode": "orale"},
        name="listening_quick_review",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/a-refaire/",
        views.comprehension_marker,
        {"mode": "orale"},
        name="comprehension_oral_retry",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/questions/<int:number>/marqueurs/",
        views.comprehension_marker,
        {"mode": "orale"},
        name="comprehension_oral_question_marker",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/progression/",
        views.comprehension_test_completion,
        {"mode": "orale"},
        name="comprehension_oral_test_completion",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/seances/supprimer/",
        views.comprehension_session_delete,
        {"mode": "orale"},
        name="listening_session_delete",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/commencer/",
        views.comprehension_start,
        {"mode": "orale"},
        name="comprehension_oral_start",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/tentatives/<int:attempt_id>/"
        "questions/<int:number>/",
        views.comprehension_question,
        {"mode": "orale"},
        name="comprehension_oral_question",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/tentatives/"
        "<int:attempt_id>/resultats/",
        views.comprehension_results,
        {"mode": "orale"},
        name="comprehension_oral_results",
    ),
    path(
        "comprehension/orale/tests/<slug:test_slug>/",
        views.comprehension_test_detail,
        {"mode": "orale"},
        name="comprehension_oral_test",
    ),
    # Global vocabulary
    path("vocabulaire/", views.phrases, name="vocabulary"),
    path(
        "vocabulaire/categories/<slug:category_slug>/",
        views.phrases,
        name="vocabulary_category",
    ),
    # Notes and annotations
    path("notes/", views.notes_overview, name="notes_overview"),
    path("notes/personnelles/", views.custom_notes, name="custom_notes"),
    path(
        "notes/personnelles/etudier/",
        views.annotation_study,
        {"custom_only": True},
        name="custom_annotation_study",
    ),
    path("notes/generales/", views.general_notes, name="general_notes"),
    path(
        "notes/generales/etudier/",
        views.annotation_study,
        {"general_only": True},
        name="general_annotation_study",
    ),
    path(
        "notes/comprehension/<slug:mode>/",
        views.comprehension_notes,
        name="comprehension_notes",
    ),
    path(
        "notes/comprehension/<slug:comprehension>/etudier/",
        views.annotation_study,
        name="comprehension_annotation_study",
    ),
    path("notes/recherche/", views.annotation_search, name="annotation_search"),
    path("notes/etudier/", views.annotation_study, name="annotation_study"),
    path(
        "notes/source/",
        views.annotations_for_source,
        name="annotations_for_source",
    ),
    path("notes/ajouter/", views.annotation_create, name="annotation_create"),
    path(
        "notes/<int:pk>/modifier/",
        views.annotation_update,
        name="annotation_update",
    ),
    path(
        "notes/<int:pk>/epingler/",
        views.annotation_pin_toggle,
        name="annotation_pin_toggle",
    ),
    path(
        "notes/<int:pk>/etudier/",
        views.annotation_study_toggle,
        name="annotation_study_toggle",
    ),
    path(
        "notes/<int:pk>/terminer/",
        views.annotation_complete_toggle,
        name="annotation_complete_toggle",
    ),
    path(
        "notes/<int:pk>/supprimer/",
        views.annotation_delete,
        name="annotation_delete",
    ),
    path(
        "traduire/",
        views.translate_selection,
        name="translate_selection",
    ),
    # Global study tools
    path("recherche/", views.search, name="search"),
    path("progression/", views.stats, name="stats"),
    path("revision/", views.review, name="review"),
    path("revision/suivante/", views.review_next, name="review_next"),
    path("revision/precedente/", views.review_previous, name="review_previous"),
    path("revision/repondre/", views.review_answer, name="review_answer"),
    path("revision/annuler/", views.review_undo, name="review_undo"),
    path("revision/a-revoir/", views.revisit_list, name="revisit_list"),
    # Expression écrite (EE) and expression orale (EO)
    *_formulation_routes(),
    path(
        "expression/<expression_part:part_slug>/",
        views.part_detail,
        name="part_detail",
    ),
    path(
        "expression/<expression_part:part_slug>/progression/",
        views.stats,
        name="part_stats",
    ),
    path(
        "expression/<expression_part:part_slug>/revision/",
        views.review,
        name="part_review",
    ),
    path(
        "expression/<expression_part:part_slug>/revision/a-revoir/",
        views.revisit_list,
        name="part_revisit_list",
    ),
    path(
        "expression/<expression_part:part_slug>/vocabulaire/",
        views.part_vocabulary,
        name="part_vocabulary",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/",
        views.task_detail,
        name="task_detail",
    ),
    path(
        "expression/orale/tache-1/entretien/",
        views.eo_tache_one_interview,
        name="eo_tache_one_interview",
    ),
    path(
        "expression/orale/tache-1/reponse/",
        views.eo_tache_one_response,
        name="eo_tache_one_response",
    ),
    path(
        "expression/orale/tache-2/interaction/",
        views.eo_tache_two_interaction,
        name="eo_tache_two_interaction",
    ),
    *_studio_routes("expression/orale/tache-2/interaction/live/", "<slug:month_slug>/<int:batch_number>/<int:subject_number>/",
                    "tache-2", "eo_tache_two_live"),
    *_studio_routes("expression/orale/tache-3/simulation/", "<int:prompt_id>/", "tache-3", "eo_tache_three_live"),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "memoires/",
        views.task_memories,
        name="task_memories",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "memoires/<int:memory_number>/",
        views.task_memory_detail,
        name="task_memory_detail",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "memoires/<int:memory_number>/progression/",
        views.task_memory_progress,
        name="task_memory_progress",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "memoires/<int:memory_number>/reponse/",
        views.task_question_response,
        name="task_question_response",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/sujets/",
        views.browse,
        name="task_browse",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "sujets/messages/<int:sujet_id>/",
        views.writing_sujet_detail,
        name="writing_sujet_detail",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "sujets/messages/<int:sujet_id>/personnaliser/",
        views.writing_sujet_edit,
        name="writing_sujet_edit",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "sujets/messages/<int:sujet_id>/progression/",
        views.writing_sujet_completion,
        name="writing_sujet_completion",
    ),
    path(
        "expression/ecrite/<slug:task_slug>/"
        "formulations/fiches/<slug:target_id>/a-refaire/",
        views.subject_retry,
        {"part_slug": "ee", "target_type": "formulation"},
        name="formulation_retry",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "sujets/a-refaire/<slug:target_type>/<int:target_id>/",
        views.subject_retry,
        name="subject_retry",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "sujets/progression/<int:response_id>/",
        views.subject_completion,
        name="subject_completion",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "sujets/<slug:month_slug>/batch-<int:batch_number>/",
        views.task_subject_batch,
        name="task_subject_batch",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "sujets/<slug:month_slug>/batch-<int:batch_number>/"
        "<int:subject_number>/",
        views.task_subject_detail,
        name="task_subject_detail",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "sujets/<int:prompt_id>/",
        views.response_detail,
        name="response_detail",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "sujets/<int:prompt_id>/personnaliser/",
        views.edit_response,
        name="edit_response",
    ),
    path(
        "expression/<overview_part:part_slug>/<slug:task_slug>/"
        "themes/<slug:slug>/",
        views.theme_detail,
        name="theme_detail",
    ),
    path(
        "expression/<overview_part:part_slug>/<slug:task_slug>/"
        "familles/<slug:slug>/",
        views.family_detail,
        name="task_family_detail",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/vocabulaire/",
        views.phrases,
        name="task_phrases",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "vocabulaire/themes/<slug:vocabulary_theme_slug>/",
        views.phrases,
        name="task_vocabulary_theme",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "vocabulaire/themes/<slug:vocabulary_theme_slug>/"
        "fiches/<int:phrase_pk>/progression/",
        views.theme_vocabulary_progress,
        name="theme_vocabulary_progress",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "vocabulaire/categories/<slug:category_slug>/",
        views.phrases,
        name="task_vocabulary_category",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/notes/",
        views.task_notes,
        name="task_notes",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/notes/etudier/",
        views.annotation_study,
        name="task_annotation_study",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/recherche/",
        views.search,
        name="task_search",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/progression/",
        views.stats,
        name="task_stats",
    ),
    path(
        "expression/<overview_part:part_slug>/<slug:task_slug>/revision/",
        views.review_hub,
        name="task_review_hub",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/revision/cartes/",
        views.review,
        name="task_review",
    ),
    path(
        "expression/<expression_part:part_slug>/<slug:task_slug>/"
        "revision/a-revoir/",
        views.revisit_list,
        name="task_revisit_list",
    ),
]
