"""Shared count permissions, task visibility and blind-count response policy."""

from django.db.models import Exists, OuterRef, Q

from allapp.accounts.access import AccessScope
from allapp.tasking.count_options import can_manage_count
from allapp.tasking.models import TaskAssignment, WmsTask

COUNT_WORK_STATUSES = (WmsTask.Status.RELEASED, WmsTask.Status.IN_PROGRESS)
COUNT_PENDING_REVIEW = Q(
    status=WmsTask.Status.COMPLETED, review_status=WmsTask.ReviewStatus.PENDING
)


def visible_count_tasks(user):
    """Return scoped count tasks visible in the current user's queue."""
    tasks = AccessScope.for_user(user).filter_queryset(
        WmsTask.objects.filter(task_type=WmsTask.TaskType.COUNT)
    )
    if can_manage_count(user):
        return tasks
    active = TaskAssignment.objects.filter(task_id=OuterRef("pk"), finished_at__isnull=True)
    return tasks.filter(
        Exists(active.filter(assignee=user)) | (Q(status=WmsTask.Status.RELEASED) & ~Exists(active))
    )


def can_operate_count(user):
    return bool(
        can_manage_count(user)
        or (
            user
            and user.is_authenticated
            and user.is_active
            and user.has_perm("tasking.claim_task_as_wh_operator")
        )
    )


def hide_count_book(task, user, *, context=None):
    """Blind quantities stay private across all endpoints and task states."""
    if task.task_type != "COUNT" or not getattr(
        getattr(task, "counttaskextra", None), "blind", True
    ):
        return False
    # Serializer contexts live for one response; avoid repeating role-scope queries per line.
    if context is None:
        return not can_manage_count(user)
    if "count_can_manage" not in context:
        context["count_can_manage"] = can_manage_count(user)
    return not context["count_can_manage"]


def count_record_response(task, user, **data):
    if hide_count_book(task, user):
        data.pop("qty_diff", None)
    return data
