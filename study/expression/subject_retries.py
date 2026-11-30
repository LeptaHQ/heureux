from study.expression.ee.formulations.catalogue import CONTENT_KEY_PREFIXES
from study.models import SubjectRetry

TARGET_FIELDS = {
    "response": "response_id",
    "writing-sujet": "sujet_id",
    "training": "training_task_id",
    "formulation": "formulation_key",
}
_TASK_LOOKUPS = {
    "response": "response__theme__task",
    "writing-sujet": "sujet__task",
    "training": "training_task",
}


def subject_retry_key(target_type, target_id):
    return f"{target_type}:{target_id}"


def subject_retry_ids(request, task, target_type):
    if not hasattr(request, "_subject_retries"):
        request._subject_retries = {}
    key = (request.user.pk, task.pk, target_type)
    if key not in request._subject_retries:
        target = (
            {"formulation_key__startswith": CONTENT_KEY_PREFIXES[int(task.slug[-1])]}
            if target_type == "formulation"
            else {_TASK_LOOKUPS[target_type]: task}
        )
        request._subject_retries[key] = set(
            SubjectRetry.objects.filter(user=request.user, **target)
            .order_by().values_list(TARGET_FIELDS[target_type], flat=True)
        )
    return request._subject_retries[key]
