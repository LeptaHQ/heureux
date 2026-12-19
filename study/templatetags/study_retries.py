from django import template
from django.urls import reverse
from study.expression.subject_retries import subject_retry_ids, subject_retry_key

register = template.Library()


@register.inclusion_tag("study/expression/partials/subject_retry_form.html", takes_context=True)
def listening_retry(context, test):
    return {
        "retry_url": reverse("study:comprehension_oral_retry", args=[test.slug]),
        "key": subject_retry_key("listening-test", test.pk),
        "marked": test.marked_for_retry,
        "marked_title": "Retirer des tests à refaire",
        "unmarked_title": "Garder dans les tests à refaire",
        "next": context["request"].get_full_path(),
        "subject_label": test.title,
        "csrf_token": context.get("csrf_token"),
    }


@register.inclusion_tag("study/expression/partials/subject_retry_form.html", takes_context=True)
def subject_retry(context, *, response_id=None, sujet_id=None, training=False, formulation=None, label=""):
    request = context.get("request")
    task = context.get("task")
    if request is None or not request.user.is_authenticated or task is None:
        return {}
    if response_id:
        target_type, target_id = "response", response_id
    elif sujet_id:
        target_type, target_id = "writing-sujet", sujet_id
    elif training:
        target_type, target_id = "training", task.pk
    elif formulation is not None:
        target_type, target_id = "formulation", formulation.content_key
    else:
        return {}

    retry_url = (
        reverse("study:formulation_retry", args=[task.slug, formulation.slug])
        if target_type == "formulation"
        else reverse("study:subject_retry", args=[task.part.slug, task.slug, target_type, target_id])
    )
    target_label = "formulations" if target_type == "formulation" else "sujets"
    return {
        "target_type": target_type,
        "target_id": target_id,
        "retry_url": retry_url,
        "key": subject_retry_key(target_type, target_id),
        "marked": target_id in subject_retry_ids(request, task, target_type),
        "marked_title": f"Retirer des {target_label} à refaire",
        "unmarked_title": f"Garder dans les {target_label} à refaire",
        "next": request.get_full_path(),
        "subject_label": label,
        "part": task.part,
        "task": task,
        "csrf_token": context.get("csrf_token"),
    }
