"""Bring previously settled differences onto the final count task for posting."""

import hashlib

from django.core.exceptions import ValidationError

from allapp.tasking.count_inventory import validate_count_sources
from allapp.tasking.models import CountLineExtra, CountTaskExtra, TaskScanLog, WmsTask, WmsTaskLine


def carry_count_differences(task, current_round, current_lines):
    """Use the most recent physical count of each inventory layer, under the submission locks."""
    seen = {extra.line.src_id for extra in current_lines}
    carried = 0
    while current_round.parent_task_id:
        parent = (
            CountTaskExtra.objects.select_related("task")
            .filter(
                task_id=current_round.parent_task_id,
                task__owner_id=task.owner_id,
                task__warehouse_id=task.warehouse_id,
                task__task_type=WmsTask.TaskType.COUNT,
                task__review_status=WmsTask.ReviewStatus.NEED_RECOUNT,
                round_no=current_round.round_no - 1,
            )
            .first()
        )
        if not parent or (parent.root_task_id or parent.task_id) != current_round.root_task_id:
            raise ValidationError("复盘来源任务与当前盘点轮次不一致。")
        older = CountLineExtra.objects.filter(line__task_id=parent.task_id).select_related("line")
        differences = []
        for extra in older.order_by("line_id"):
            if extra.line.src_id in seen:
                continue
            if extra.qty_diff:
                if abs(extra.qty_diff) > parent.recount_threshold:
                    raise ValidationError("复盘明细缺少上轮超阈值的库存层。")
                differences.append(extra)
            # A later zero difference also supersedes the earlier count.
            seen.add(extra.line.src_id)
        if differences:
            _copy_settled_lines(task, parent, differences)
            carried += len(differences)
        current_round = parent
    return carried


def _copy_settled_lines(task, parent, extras):
    scans = list(
        TaskScanLog.objects.select_for_update()
        .filter(
            task_id=parent.task_id,
            owner_id=task.owner_id,
            warehouse_id=task.warehouse_id,
            task_line_id__in=[extra.line_id for extra in extras],
            status=TaskScanLog.ScanStatus.OK,
            posted_at__isnull=True,
            posting_journal__isnull=True,
            posting_batch__isnull=True,
        )
        .exclude(review_status=TaskScanLog.ReviewStatus.REJECTED)
    )
    validate_count_sources(parent.task, extras=extras, scans=scans)
    by_line = {scan.task_line_id: scan for scan in scans}
    new_lines = []
    for extra in extras:
        old = extra.line
        origin = {"round": parent.round_no, "line_id": old.pk, "scan_id": by_line[old.pk].pk}
        new_lines.append(
            WmsTaskLine(
                task=task,
                product_id=old.product_id,
                from_location_id=old.from_location_id,
                src_model=old.src_model,
                src_id=old.src_id,
                qty_plan=extra.qty_book,
                qty_done=extra.qty_counted,
                status=WmsTaskLine.Status.COMPLETED,
                scan_snapshot_rev=1,
                finished_at=old.finished_at,
                finished_by_id=old.finished_by_id,
                plan_meta={**(old.plan_meta or {}), "count_carried_from": origin},
            )
        )
    WmsTaskLine.objects.bulk_create(new_lines, batch_size=500)
    # MySQL does not populate auto-increment IDs on bulk-inserted objects.
    line_ids = dict(
        task.lines.filter(src_id__in=[line.src_id for line in new_lines]).values_list(
            "src_id", "pk"
        )
    )
    new_extras, new_scans = [], []
    for extra in extras:
        line_id = line_ids[extra.line.src_id]
        scan = by_line[extra.line_id]
        new_extras.append(
            CountLineExtra(
                line_id=line_id,
                qty_book=extra.qty_book,
                qty_counted=extra.qty_counted,
                qty_diff=extra.qty_diff,
                count_status="COUNTED",
                countorder=extra.countorder,
                method=extra.method,
                lot_no=extra.lot_no,
                exp_date=extra.exp_date,
                lpn_no=extra.lpn_no,
            )
        )
        new_scans.append(
            TaskScanLog(
                task=task,
                task_line_id=line_id,
                owner_id=task.owner_id,
                warehouse_id=task.warehouse_id,
                product_id=scan.product_id,
                location_id=scan.location_id,
                qty_base=scan.qty_base,
                method=TaskScanLog.Method.API,
                source="API",
                by_user_id=scan.by_user_id,
                lot_no=scan.lot_no,
                exp_date=scan.exp_date,
                mfg_date=scan.mfg_date,
                container_no=scan.container_no,
                serial_no=scan.serial_no,
                scan_snapshot_rev=1,
                reason_code="COUNT_CARRY",
                remark=f"沿用第 {parent.round_no} 轮记录 {scan.pk}",
                fp=hashlib.sha256(f"COUNT_CARRY:{task.pk}:{scan.pk}".encode()).hexdigest(),
            )
        )
    CountLineExtra.objects.bulk_create(new_extras, batch_size=500)
    TaskScanLog.objects.bulk_create(new_scans, batch_size=500)
