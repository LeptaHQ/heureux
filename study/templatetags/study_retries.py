from django import template
from study.expression.subject_retries import subject_retry_ids, subject_retry_key

register = template.Library()


@register.inclusion_tag("study/expression/partials/subject_retry_form.html", takes_context=True)
def subject_retry(context, *, response_id=None, sujet_id=None, training=False, label=""):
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
    else:
        return {}

    return {
        "target_type": target_type,
        "target_id": target_id,
        "key": subject_retry_key(target_type, target_id),
        "marked": target_id in subject_retry_ids(request, task, target_type),
        "next": request.get_full_path(),
        "subject_label": label,
        "part": task.part,
        "task": task,
        "csrf_token": context.get("csrf_token"),
    }
