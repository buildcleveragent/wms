"""Recover count posting times only from agreeing, dated posting evidence."""

import logging

from django.db import migrations
from django.db.models import Max, Min


def _time_ranges(rows, task_field):
    grouped = (
        rows.filter(posted_at__isnull=False)
        .order_by()
        .values(task_field, "owner_id", "warehouse_id")
        .annotate(first=Min("posted_at"), last=Max("posted_at"))
    )
    return {
        (task, owner, warehouse): (first, last)
        for task, owner, warehouse, first, last in grouped.values_list(
            task_field, "owner_id", "warehouse_id", "first", "last"
        )
    }


def backfill_count_posted_at(apps, schema_editor):
    db = schema_editor.connection.alias
    tasks = (
        apps.get_model("tasking", "WmsTask")
        .objects.using(db)
        .filter(
            task_type="COUNT", posting_status="POSTED", posted_at__isnull=True, is_deleted=False
        )
    )
    scans = (
        apps.get_model("tasking", "TaskScanLog")
        .objects.using(db)
        .filter(status="OK")
        .exclude(review_status="REJECTED")
    )
    ledger = (
        apps.get_model("inventory", "InventoryTransaction")
        .objects.using(db)
        .filter(
            src_model__in=("WmsTask", "tasking.WmsTask"),
            tx_type__in=("ADJ_GAIN", "ADJ_LOSS"),
            is_deleted=False,
        )
    )
    cursor = 0
    unresolved = 0
    while batch := list(
        tasks.filter(pk__gt=cursor).only("id", "owner_id", "warehouse_id").order_by("pk")[:500]
    ):
        cursor = batch[-1].pk
        ids = [task.pk for task in batch]
        scan_times = _time_ranges(scans.filter(task_id__in=ids), "task_id")
        ledger_times = _time_ranges(ledger.filter(src_id__in=ids), "src_id")
        recovered = []
        for task in batch:
            key = (task.pk, task.owner_id, task.warehouse_id)
            times = set(scan_times.get(key, ()) + ledger_times.get(key, ()))
            if len(times) == 1:
                task.posted_at = times.pop()
                recovered.append(task)
            else:
                unresolved += 1
        tasks.bulk_update(recovered, ["posted_at"])
    if unresolved:
        logging.getLogger(__name__).warning(
            "盘点过账时间回填：%d 个任务缺少可靠时间或凭据冲突，保留空值。", unresolved
        )


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("tasking", "0010_count_quantity_capacity")]
    operations = [migrations.RunPython(backfill_count_posted_at, migrations.RunPython.noop)]
