from study.models import SubjectRetry

TARGET_FIELDS = {
    "response": "response_id",
    "writing-sujet": "sujet_id",
    "training": "training_task_id",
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
        request._subject_retries[key] = set(
            SubjectRetry.objects.filter(user=request.user, **{_TASK_LOOKUPS[target_type]: task})
            .order_by().values_list(TARGET_FIELDS[target_type], flat=True)
        )
    return request._subject_retries[key]
