"""Operator-only packing and dispatch after the pick has issued stock."""

import hashlib
import json
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from allapp.accounts.access import AccessScope
from allapp.accounts.models import UserRoleScope
from allapp.inventory.tracking_input import TrackingInput

from . import services
from .models import TaskAssignment, TaskScanLog, WmsTask, WmsTaskLine
from .pick_inventory import pick_quantity_text

TYPES = (WmsTask.TaskType.PACK, WmsTask.TaskType.DISPATCH)
ACTIVE = (WmsTask.Status.RELEASED, WmsTask.Status.IN_PROGRESS)


def operator_scope(user):
    scope = AccessScope.for_user(user)
    if not scope.is_valid or not (
        scope.is_global
        or (
            UserRoleScope.Role.WAREHOUSE_OPERATOR in scope.roles
            and user.has_perm("tasking.claim_task_as_wh_operator")
        )
    ):
        raise PermissionDenied("需要仓库操作员权限。")
    return scope


def _with_assignments(queryset, user):
    """A legacy line assignment confers whole-task rights only if all lines are covered."""
    active = TaskAssignment.objects.filter(task_id=OuterRef("pk"), finished_at=None)
    mine = active.filter(assignee=user)
    uncovered = (
        WmsTaskLine.objects.filter(task_id=OuterRef("pk"))
        .exclude(status="CANCELLED")
        .exclude(
            pk__in=TaskAssignment.objects.filter(
                task_id=OuterRef("task_id"), assignee=user, finished_at=None, line__isnull=False
            ).values("line_id")
        )
    )
    return queryset.annotate(
        taken=Exists(active),
        is_mine=~Exists(active.exclude(assignee=user))
        & (Exists(mine.filter(line_id=None)) | (Exists(mine) & ~Exists(uncovered))),
    )


def visible_tasks(queryset, user):
    """A warehouse operator sees the free pool, their work and their own completions."""
    scoped = operator_scope(user).filter_queryset(queryset).filter(task_type__in=TYPES)
    return _with_assignments(scoped, user).filter(
        Q(status="RELEASED", taken=False)
        | Q(status__in=ACTIVE, is_mine=True)
        | Q(status="COMPLETED", posted_by=user)
    )


def summary(task):
    return {
        "id": task.pk,
        "task_no": task.task_no,
        "ref_no": task.ref_no,
        "task_type": task.task_type,
        "status": task.status,
        "owner_name": task.owner.name,
        "warehouse_name": task.warehouse.name,
        "is_mine": task.is_mine,
        "can_claim": task.status == "RELEASED" and not task.taken,
    }


def detail(task):
    lines = (
        task.lines.exclude(status="CANCELLED")
        .select_related("product__base_uom", "from_location")
        .order_by("pk")
    )
    return {
        **summary(task),
        "lines": [
            {
                "id": line.pk,
                "product_code": line.product.code,
                "product_name": line.product.name,
                "unit": line.product.base_uom.name or line.product.base_uom.code,
                "location": line.from_location.code if line.from_location_id else "",
                "qty_plan": pick_quantity_text(line.qty_plan),
                "qty_done": pick_quantity_text(line.qty_done),
            }
            for line in lines
        ],
    }


def _locked(task, user, *, claim=False, finish=False):
    """Recheck ownership after acquiring the same task lock used to assign/release."""
    scope = operator_scope(user)
    if task.task_type not in TYPES:
        raise NotFound()
    locked = WmsTask.objects.select_for_update().get(pk=task.pk)
    if locked.task_type != task.task_type or not scope.allows(
        owner_id=locked.owner_id, warehouse_id=locked.warehouse_id
    ):
        raise NotFound()
    if finish and locked.status == "COMPLETED" and locked.posted_by_id == user.pk:
        return locked
    if locked.status not in ACTIVE or locked.posting_status == "POSTED":
        raise ValidationError("该任务已结束，请刷新任务列表。")
    state = _with_assignments(WmsTask.objects, user).values("taken", "is_mine").get(pk=locked.pk)
    if not state["is_mine"]:
        if not claim or state["taken"]:
            raise PermissionDenied("请先领取本人的打包或发运任务。")
        services.claim_task(locked, by_user=user, allowed_wh_ids={locked.warehouse_id})
    return locked


@transaction.atomic
def begin(request, task):
    """Claim and start together, including work assigned by a manager."""
    locked = _locked(task, request.user, claim=True)
    return services.task_start(request=request, task=locked)


class WorkEntry(TrackingInput):
    line_id = serializers.IntegerField(min_value=1, required=False)
    barcode = serializers.CharField(max_length=128, required=False)
    qty = serializers.DecimalField(
        max_digits=19, decimal_places=4, min_value=Decimal("0.0001"), required=False
    )
    location_id = serializers.IntegerField(min_value=1, required=False)
    to_location_id = serializers.IntegerField(min_value=1, required=False)
    lot_no = serializers.CharField(max_length=64, required=False)
    expiry_date = serializers.DateField(required=False)
    serial_no = serializers.CharField(max_length=80, required=False)
    client_seq = serializers.CharField(max_length=100, required=False)

    def validate(self, data):
        if bool(data.get("line_id")) == bool(data.get("barcode")):
            raise ValidationError("请扫描商品条码或选择一行手工录入。")
        if data.get("line_id") and not data.get("client_seq"):
            raise ValidationError("手工录入需要请求标识。")
        if data.get("line_id") and "qty" not in data:
            raise ValidationError("手工录入需要填写本次数量。")
        if data.get("barcode"):
            if any(k in data for k in ("lot_no", "serial_no", "expiry_date", "to_location_id")):
                raise ValidationError("扫码时请以条码中的追溯信息为准。")
            data.setdefault("qty", Decimal("1.000"))
        return data


def _manual_entry(task, user, data, fp, source):
    line = (
        task.lines.select_for_update()
        .filter(pk=data["line_id"])
        .exclude(status__in=[WmsTaskLine.Status.CANCELLED, WmsTaskLine.Status.COMPLETED])
        .first()
    )
    if not line or line.product.owner_id != task.owner_id:
        raise ValidationError("未找到当前任务的有效商品行。")
    for field in ("from_location_id", "to_location_id"):
        supplied = data.get("location_id" if field == "from_location_id" else field)
        if supplied and supplied != getattr(line, field):
            raise ValidationError("录入库位与任务行不一致。")
    qty = data["qty"]
    if line.qty_done + qty > line.qty_plan:
        raise ValidationError(f"行 {line.pk} 超过待完成数量。")
    scan = TaskScanLog.objects.create(
        task=task,
        task_line=line,
        scan_snapshot_rev=line.scan_snapshot_rev,
        owner_id=task.owner_id,
        warehouse_id=task.warehouse_id,
        product_id=line.product_id,
        location_id=line.from_location_id,
        method="MANUAL",
        source=source,
        by_user=user,
        qty_aux=qty,
        qty_base_delta=qty,
        fp=fp,
        lot_no=data.get("lot_no"),
        exp_date=data.get("expiry_date"),
        serial_no=data.get("serial_no"),
    )
    line.qty_done += qty
    line.save(update_fields=["qty_done"])
    return {"line_id": line.pk, "qty_done": line.qty_done, "scan_id": scan.pk, "idempotent": False}


@transaction.atomic
def record(user, task, payload, *, source="PDA"):
    """Apply one barcode or exact line increment, safe to replay after a lost reply."""
    task = _locked(task, user)
    entry = WorkEntry(data=payload)
    entry.is_valid(raise_exception=True)
    data = entry.validated_data
    # Existing barcode clients may omit both the count and request identifier.
    # Preserve replay protection for them. New clients send a UUID per scan.
    token = data.get("client_seq") or [
        data["barcode"],
        pick_quantity_text(data["qty"]),
        data.get("location_id"),
    ]
    key = json.dumps(["outbound", source, task.pk, user.pk, token])
    fp = hashlib.sha256(key.encode()).hexdigest()
    prior = task.scan_logs.select_related("task_line").filter(fp=fp).first()
    if prior:
        if (
            prior.qty_aux != data["qty"]
            or prior.barcode != data.get("barcode")
            or ("line_id" in data and prior.task_line_id != data["line_id"])
            or ("location_id" in data and prior.location_id != data["location_id"])
            or (
                "to_location_id" in data
                and prior.task_line.to_location_id != data["to_location_id"]
            )
            or (
                "line_id" in data
                and (
                    (prior.lot_no or "") != data.get("lot_no", "").upper()
                    or (prior.serial_no or "") != data.get("serial_no", "").upper()
                    or prior.exp_date != data.get("expiry_date")
                )
            )
        ):
            raise ValidationError("同一请求标识不能用于不同的录入内容。")
        return {
            "line_id": prior.task_line_id,
            "qty_done": prior.task_line.qty_done,
            "scan_id": prior.pk,
            "idempotent": True,
        }
    try:
        if "line_id" in data:
            return _manual_entry(task, user, data, fp, source)
        return services.scan_task(
            task_id=task.pk,
            barcode=data["barcode"],
            qty=data["qty"],
            by_user=user,
            location_id=data.get("location_id"),
            work_fp=fp,
        )
    except DjangoValidationError as exc:
        raise ValidationError(exc.messages) from exc


@transaction.atomic
def finish(request, task):
    """Advance the order through the workflow service without issuing inventory again."""
    locked = _locked(task, request.user, finish=True)
    try:
        return services.task_complete(request=request, task=locked)
    except DjangoValidationError as exc:
        raise ValidationError(exc.messages) from exc
