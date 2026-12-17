# allapp/billing/services/accrual.py
"""
费用应计（Accrual）生成模块
============================

"应计"是指：业务事件已经发生、费用已经产生，但尚未开具发票或收款的状态。
每条 BillingAccrual 记录代表"某客户在某日因某规则产生了多少费用"，
之后由对账/开票流程将多条应计汇总到账单（BillingInvoice）。

本模块提供四条应计生成路径
--------------------------
1. accrue_for_posting
   分批收货、上架按已过账库存流水计量，其他任务按已过账扫描日志计量。
   覆盖收货(RECEIVE)、上架(PUTAWAY)、移位(RELOC)、拣货(PICK)、
   复核(REVIEW)、打包(PACK)、装车(LOAD)、派发(DISPATCH)、
   盘点(COUNT) 等操作类型。

2. accrue_storage_for_date
   每日定时任务触发，对当日库存在库量按"每日在库基本单位"计费（存储费）。

3. accrue_metrics_for_date
   读取当日 BillingMetricDaily 中的托盘(PALLET)、立方米(CBM)、
   面积(AREA_M2) 等指标，逐一生成应计。
   AREA_M2 使用月费按当月天数摊销为日费。

4. accrue_order_processing_from_posted
   汇总指定日期区间内已过账扫描日志，从四个维度产生订单处理费：
   - PER_ORDER             每单费
   - PER_ORDER_LINE        每单行费
   - PER_PARCEL            每包裹费
   - PERCENT_OF_ORDER_AMOUNT  订单金额百分比费

公共计算流程（所有路径共享）
-----------------------------
  幂等创建 BillingEvent
    → 规则匹配(_select_rule)
    → 阶梯定价(_compute_fee_with_rule)
    → 最低收费(min_charge)
    → 每日上限/打包(_apply_caps_bundles_day，最终硬上限)
    → 核对当前有效应计，保留相同结果或在开账期替换旧版本

指纹机制（Fingerprint-based Idempotency）
-----------------------------------------
- 分批收货、上架按任务生成事件指纹，普通扫描按 _event_fp() 生成指纹。
- 任务和订单的应计版本按事件和前一条应计编号区分，允许调价后恢复原价。
- 日仓储按货主、仓库、服务日和计量方式维护有效版本，旧事件和应计保留供追溯。
"""

import datetime
import importlib
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Iterable, Optional, Set, Tuple

from django.conf import settings
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from allapp.billing.daily_storage import (
    BillingCorrectionBlocked,
    StorageCorrectionBlocked,
    effective_accruals,
    lock_billing_periods,
    lock_open_billing_periods,
    lock_open_storage_periods,
)
from allapp.billing.enums import (
    STORAGE_METRICS,
    AccrualStatus,
    CalcMethod,
    ChargeType,
    PeriodStatus,
    PricingStatus,
    SourceQuality,
)
from allapp.billing.models import (
    BillingAccrual,
    BillingEvent,
    BillingMetricDaily,
    BillLine,
)
from allapp.billing.order_pricing import ORDER_TOTAL_METHODS

from ._common import (
    DailyPricingUsage,
    _billable_quantity,
    _compute_daily_fee_with_rule,
    _compute_fee_with_rule,
    _event_fp,
    _finalize_daily_price,
    _next_charge_fingerprint,
    _q,
    _select_rule,
    logger,
)

# REVIEW 过账自动触发订单处理费时，开放这三个维度。
# PER_PARCEL 仍保留给批量补算入口，待 resolver 补齐 parcels 后再自动化。
AUTO_REVIEW_ORDER_PROCESSING_METHODS: Set[str] = {
    CalcMethod.PER_ORDER,
    CalcMethod.PER_ORDER_LINE,
    CalcMethod.PERCENT_OF_ORDER_AMOUNT,
}


def _complete_event(
    event, *, status, rule=None, reason="", detail=None, metric=None, bundle_key=""
):
    """Persist the pricing outcome in the same transaction as its accrual."""
    if (
        event.priced_at
        and event.pricing_status == status
        and event.pricing_rule_id == getattr(rule, "pk", None)
        and event.pricing_reason == reason
        and event.pricing_detail == (detail or {})
        and (metric is None or metric.pk == event.metric_id)
        and event.bundle_key == bundle_key
    ):
        return
    event.pricing_status = status
    event.pricing_rule = rule
    event.pricing_reason = reason
    event.pricing_detail = detail or {}
    event.priced_at = timezone.now()
    if metric is not None:
        event.metric = metric
    event.bundle_key = bundle_key
    event.save(
        update_fields=[
            "pricing_status",
            "pricing_rule",
            "pricing_reason",
            "pricing_detail",
            "priced_at",
            "metric",
            "bundle_key",
        ]
    )


def _mark_unpriced(event):
    _complete_event(
        event,
        status=PricingStatus.UNPRICED,
        reason="NO_ACTIVE_RULE",
        detail={"calc_method": event.calc_method, "quantity": str(event.quantity)},
    )


def _mark_priced(event, rule, pricing, *, metric=None, bundle_key=""):
    if pricing.final_amount <= 0:
        reason = pricing.limit_reasons[-1] if pricing.limit_reasons else "ZERO_RATE"
        _complete_event(
            event,
            status=PricingStatus.NO_CHARGE,
            rule=rule,
            reason=reason,
            detail=pricing.as_detail(),
            metric=metric,
            bundle_key=bundle_key,
        )
        return False
    _complete_event(
        event,
        status=PricingStatus.ACCRUED,
        rule=rule,
        reason="PRICED",
        detail=pricing.as_detail(),
        metric=metric,
        bundle_key=bundle_key,
    )
    return True


@dataclass(frozen=True)
class _ChargeInput:
    event: BillingEvent
    quantity: Decimal
    bundle_key: str = ""


def _lock_replaceable_charges(targets):
    """Lock all effective versions before changing any pricing evidence."""
    charges = list(
        effective_accruals(BillingAccrual.objects.select_for_update())
        .filter(event_id__in=targets)
        .order_by("pk")
    )
    by_event = defaultdict(list)
    for charge in charges:
        event = targets[charge.event_id]
        if (
            charge.status != AccrualStatus.OPEN
            or charge.period_id is not None
            or charge.owner_id != event.owner_id
            or charge.warehouse_id != event.warehouse_id
            or charge.service_date != event.service_date
            or charge.charge_type != event.charge_type
        ):
            raise BillingCorrectionBlocked("应计已关联账期、已结算或范围不一致，不能重新计价。")
        by_event[event.pk].append(charge)
    if charges and BillLine.objects.filter(accrual__in=charges).exists():
        raise BillingCorrectionBlocked("应计已有账单明细，不能重新计价。")
    return by_event


def _price_open_events(inputs, by_user):
    """Price locked events in business order, releasing their previous daily usage first."""
    if not inputs:
        return 0
    by_event = _lock_replaceable_charges({item.event.pk: item.event for item in inputs})

    # A changed price on an earlier order can release or consume the later
    # orders' allowance. Only the rows not yet processed are excluded.
    pending = {charge.pk for charges in by_event.values() for charge in charges}
    usage = DailyPricingUsage()
    rules = {}
    created = 0
    for item in inputs:
        event = item.event
        key = (
            event.owner_id,
            event.warehouse_id,
            event.charge_type,
            event.calc_method,
            event.service_date,
        )
        if key not in rules:
            rules[key] = _select_rule(*key)
        previous = by_event[event.pk]
        created += _replace_open_charge(item, rules[key], previous, pending, usage, by_user)
        pending.difference_update(charge.pk for charge in previous)
    return created


def _replace_open_charge(item, rule, previous, pending, usage, by_user):
    """Keep one effective revision per event, including when a rate returns to an old value."""
    event, qty = item.event, item.quantity
    scope = dict(
        owner_id=event.owner_id, warehouse_id=event.warehouse_id, service_date=event.service_date
    )
    if rule:
        raw, _ = _compute_fee_with_rule(rule, qty)
        pricing = _finalize_daily_price(
            rule, **scope, quantity=qty, raw_amount=raw, exclude_ids=pending, usage=usage
        )
        bundle_key = item.bundle_key or rule.bundle_key or ""
        usage.include(event, rule.pk, bundle_key, pricing.final_amount)
        tax = _q(pricing.final_amount * (rule.tax_rate or 0)) if rule.taxable else Decimal("0.00")
        values = dict(
            rule_id=rule.pk,
            currency=rule.currency,
            quantity=_q(qty, "0.01" if event.quantity_uom == "CURRENCY" else "0.0001"),
            unit_price=pricing.effective_price,
            amount=pricing.final_amount,
            tax_amount=tax,
            bundle_key=bundle_key,
        )
        if (
            pricing.final_amount > 0
            and len(previous) == 1
            and all(getattr(previous[0], field) == value for field, value in values.items())
        ):
            _mark_priced(event, rule, pricing, bundle_key=bundle_key)
            return 0

    if previous:
        BillingAccrual.objects.filter(pk__in=[a.pk for a in previous]).update(
            status=AccrualStatus.VOID
        )
    if not rule:
        _mark_unpriced(event)
        return 0
    if not _mark_priced(event, rule, pricing, bundle_key=bundle_key):
        return 0

    BillingAccrual.objects.create(
        **scope,
        **values,
        charge_type=event.charge_type,
        event=event,
        created_by=by_user,
        status=AccrualStatus.OPEN,
        acc_fingerprint=_next_charge_fingerprint(event),
    )
    return 1


# ------------------------ 路径一：过账触发的扫描日志应计 ------------------------ #


def _posting_quantities(task, journal):
    from allapp.tasking.models import TaskScanLog

    from .arrival import posted_arrival_quantity

    quantity = posted_arrival_quantity(task, journal)
    if quantity is not None:
        yield None, quantity, task.posted_at.date()
        return
    logs = (
        TaskScanLog.objects.filter(
            task=task, posting_journal=journal, status="OK", posted_at__isnull=False
        )
        .select_related("task_line", "owner", "warehouse")
        .order_by("posted_at", "pk")
    )
    for log in logs:
        qty = log.qty_base_delta if log.qty_base_delta is not None else log.qty_base
        yield log, abs(Decimal(qty or 0)), log.posted_at.date()


@transaction.atomic
def accrue_for_posting(task, posting_journal, by_user=None) -> Tuple[int, int]:
    """
    根据已过账的作业事实生成费用应计。分批收货、上架以核对后的实际库存流水计量。

    调用时机
    --------
    任务过账（posting）完成后由过账服务调用，通常在仓库操作扫描确认并审核通过后触发。

    参数
    ----
    task            : 当前操作任务对象（Task），携带 task_type 字段决定费用类型。
    posting_journal : 过账凭证对象（PostingJournal），用于关联和过滤扫描日志。
    by_user         : 操作人（User），写入 BillingAccrual.created_by，可为 None。

    task_type → (ChargeType, CalcMethod) 映射表
    --------------------------------------------
    任务类型        收费类型           计算方式
    RECEIVE   →  RECEIVE   ,  PER_QTY_ABSDEL   # 收货：按实际数量（绝对增量）
    PUTAWAY   →  PUTAWAY   ,  PER_QTY_ABSDEL   # 上架：按实际数量
    RELOC     →  RELOC     ,  PER_QTY_ABSDEL   # 移位：按实际数量
    PICK      →  PICK      ,  PER_QTY_ABSDEL   # 拣货：按实际数量
    REVIEW    →  REVIEW    ,  PER_LINE          # 复核：按行数
    PACK      →  PACK      ,  PER_LINE          # 打包：按行数
    LOAD      →  LOAD      ,  PER_TASK          # 装车：按任务次数（固定1次）
    DISPATCH  →  DISPATCH  ,  PER_TASK          # 派发：按任务次数（固定1次）
    COUNT     →  COUNT     ,  PER_LINE          # 盘点：按行数

    完整执行流程
    ------------
    1. 分批入库每项任务计一次，其他作业按过账凭证下成功的 TaskScanLog 计量。
    2. 按 task_type 从 mapping 表确定 (charge_type, calc_method)；
       未知类型直接跳过（continue）。
    3. 计算计费数量：
       - PER_QTY_ABSDEL：取 qty_base_delta 的绝对值（库存绝对变动量）；
       - PER_LINE / PER_TASK：计费数量固定为 Decimal("1")。
    4. 生成事件指纹（ev_fp）并 get_or_create BillingEvent，保证幂等。
    5. 调用 _select_rule 匹配有效计费规则；无规则则跳过。
    6. 调用 _compute_fee_with_rule 按阶梯定价计算金额和单价。
    7. 若设置了 min_charge 且计算金额不足，则补足到最低收费。
    8. 调用 _apply_caps_bundles_day 应用当日总量上限/打包规则。
    9. 计算税额（taxable=True 时：amount × tax_rate）。
    10. 复用未变的应计，原子替换已变更的未结算应计。

    返回
    ----
    (created_events, created_accruals): 本次调用新创建的事件数与应计数。
    """
    # task_type → (ChargeType, CalcMethod) 映射表
    # 决定：①产生哪种费用类型；②按什么口径计算数量（绝对增量/行/任务）
    mapping = {
        "RECEIVE": (ChargeType.RECEIVE, CalcMethod.PER_QTY_ABSDEL),
        "PUTAWAY": (ChargeType.PUTAWAY, CalcMethod.PER_QTY_ABSDEL),
        "RELOC": (ChargeType.RELOC, CalcMethod.PER_QTY_ABSDEL),
        "PICK": (ChargeType.PICK, CalcMethod.PER_QTY_ABSDEL),
        "REVIEW": (ChargeType.REVIEW, CalcMethod.PER_LINE),
        "PACK": (ChargeType.PACK, CalcMethod.PER_LINE),
        "LOAD": (ChargeType.LOAD, CalcMethod.PER_TASK),
        "DISPATCH": (ChargeType.DISPATCH, CalcMethod.PER_TASK),
        "COUNT": (ChargeType.COUNT, CalcMethod.PER_LINE),
    }

    created_events = 0
    inputs = []
    closed_labels = {}
    if task.task_type not in mapping:
        return 0, 0
    ctype, cm = mapping[task.task_type]
    for log, qty_abs, service_date in _posting_quantities(task, posting_journal):
        source = task if log is None else log
        # A batch operation has one immutable task identity, regardless of how
        # many locations or quality rows were needed to carry it out.
        ev_fp = (
            _event_fp(task.id, log.id, ctype, cm, service_date, qty_abs)
            if log is not None
            else f"arrival|{task.id}|{ctype}|{cm}"
        )
        if service_date not in closed_labels:
            periods = lock_billing_periods(
                source.owner_id, source.warehouse_id, service_date, service_date
            )
            closed_labels[service_date] = next(
                (p.label for p in periods if p.status != PeriodStatus.OPEN), None
            )
        event, ev_created = BillingEvent.objects.select_for_update().get_or_create(
            event_fp=ev_fp,
            defaults=dict(
                owner=source.owner,
                warehouse=source.warehouse,
                charge_type=ctype,
                service_date=service_date,
                calc_method=cm,
                task=task,
                task_line=log.task_line if log is not None else None,
                scan_log=log,
                posting_journal=posting_journal,
                quantity=_q(qty_abs, "0.0001"),
                quantity_uom="BASE",
            ),
        )
        if ev_created:
            created_events += 1
        elif log is None:
            # A retry must never use up a daily cap again or reprice settled work.
            if (event.quantity, event.service_date, event.posting_journal_id) != (
                qty_abs,
                service_date,
                posting_journal.pk,
            ):
                raise ValueError("原分批入库计费事件与过账记录不一致。")
            continue

        closed_label = closed_labels[service_date]
        if closed_label:
            if not ev_created:
                continue
            logger.warning(
                "accrue_for_posting: late-posting detected date=%s period=%s task=%s",
                service_date,
                closed_label,
                task.pk,
            )
        inputs.append(_ChargeInput(event, _billable_quantity(event)))

    created_accruals = _price_open_events(inputs, by_user)
    logger.info(
        "accrue_for_posting: task=%s posting_journal=%s events=%d accruals=%d",
        task.id,
        posting_journal.id,
        created_events,
        created_accruals,
    )
    return created_events, created_accruals


# ------------------------ 路径二：每日在库存储费 ------------------------ #


@dataclass(frozen=True)
class _StorageInput:
    method: str
    quantity: Decimal
    quality: str
    metric: BillingMetricDaily | None = None


def _onhand_storage(owner_id, warehouse_id, service_date):
    """Missing historical snapshots are not proof of zero stock."""
    from allapp.inventory.models import InventoryDetail, InventorySnapshotDaily

    from ._metrics import _inventory_rows_source_quality, _pilot_inventory_rows

    scope = dict(owner_id=owner_id, warehouse_id=warehouse_id)
    quality = SourceQuality.VERIFIED
    if service_date >= timezone.now().date():
        total = InventoryDetail.objects.filter(**scope, is_active=True).aggregate(
            total=Sum("onhand_qty")
        )["total"]
    else:
        rows = _pilot_inventory_rows(owner_id, warehouse_id, service_date)
        if rows is not None:
            quality = _inventory_rows_source_quality(rows)
            total = sum(row.onhand_qty for row in rows)
        else:
            snapshots = InventorySnapshotDaily.objects.filter(**scope, snapshot_date=service_date)
            if not snapshots.exists():
                return None
            if snapshots.filter(
                snapshot_source__in=[
                    InventorySnapshotDaily.Source.BOOTSTRAP_DETAIL,
                    InventorySnapshotDaily.Source.TX_ROLLFORWARD_APPROX,
                ]
            ).exists():
                quality = SourceQuality.APPROXIMATE
            total = snapshots.filter(onhand_qty__gt=0).aggregate(total=Sum("onhand_qty"))["total"]
    return _StorageInput(CalcMethod.PER_DAY_ONHAND_BASE, max(Decimal(0), total or 0), quality)


def _same_storage_result(events, charges, observation, rule, pricing, tax):
    """Retries keep their original IDs even when the daily cap is fully consumed."""
    if len(events) != 1:
        return False
    event = events[0]
    if event.quantity != observation.quantity or event.metric_id != getattr(
        observation.metric, "pk", None
    ):
        return False
    if not rule:
        return event.pricing_status == PricingStatus.UNPRICED and not charges
    if event.pricing_rule_id != rule.pk or any(
        event.pricing_detail.get(key) != value for key, value in pricing.as_detail().items()
    ):
        return False
    if pricing.final_amount == 0:
        return event.pricing_status == PricingStatus.NO_CHARGE and not charges
    if len(charges) != 1 or event.pricing_status != PricingStatus.ACCRUED:
        return False
    charge = charges[0]
    return (
        charge.event_id == event.pk
        and charge.rule_id == rule.pk
        and charge.quantity == observation.quantity
        and charge.unit_price == pricing.effective_price
        and charge.amount == pricing.final_amount
        and charge.tax_amount == tax
        and charge.currency == rule.currency
        and charge.bundle_key == (rule.bundle_key or "")
        and charge.source_quality == observation.quality
    )


def _replace_storage_charge(scope, observation, events, charges, exclude_ids, by_user):
    """Write a new revision and retire only open, unbilled predecessors atomically."""
    method, qty = observation.method, observation.quantity
    owner_id, warehouse_id, day = scope["owner_id"], scope["warehouse_id"], scope["service_date"]
    rule = _select_rule(owner_id, warehouse_id, ChargeType.STORAGE, method, day)
    pricing = None
    tax = Decimal("0.00")
    if rule:
        raw, _ = _compute_daily_fee_with_rule(rule, qty, day)
        pricing = _finalize_daily_price(
            rule, owner_id, warehouse_id, day, qty, raw, exclude_ids=exclude_ids
        )
        if rule.taxable:
            tax = _q(pricing.final_amount * (rule.tax_rate or 0))
    if _same_storage_result(events, charges, observation, rule, pricing, tax):
        return 0, 0

    # The revision follows the preceding event ID, not the measured value. In
    # particular 2 -> 3 -> 2 must never resurrect the first, voided charge.
    previous = events[-1].pk if events else 0
    event = BillingEvent.objects.create(
        **scope,
        charge_type=ChargeType.STORAGE,
        calc_method=method,
        metric=observation.metric,
        quantity=_q(qty, "0.0001"),
        quantity_uom="BASE",
        event_fp=f"STORAGE|{owner_id}|{warehouse_id}|{day}|{method}|{previous}",
    )
    if charges:
        BillingAccrual.objects.filter(pk__in=[a.pk for a in charges]).update(
            status=AccrualStatus.VOID
        )
    for old in events:
        old.pricing_detail = {
            **old.pricing_detail,
            "previous_status": old.pricing_status,
            "superseded_by": event.pk,
            "superseded_at": timezone.now().isoformat(),
            "operator_id": getattr(by_user, "pk", None),
        }
        old.pricing_status = PricingStatus.SUPERSEDED
        old.save(update_fields=["pricing_status", "pricing_detail"])

    if not rule:
        _mark_unpriced(event)
        return 1, 0
    bundle_key = rule.bundle_key or ""
    if not qty and charges:
        _complete_event(
            event,
            status=PricingStatus.NO_CHARGE,
            rule=rule,
            reason="CORRECTED_TO_ZERO",
            detail={**pricing.as_detail(), "replaced_accrual_ids": [a.pk for a in charges]},
            bundle_key=bundle_key,
        )
        return 1, 0
    if not _mark_priced(event, rule, pricing, bundle_key=bundle_key):
        return 1, 0

    note = ""
    if observation.quality == SourceQuality.APPROXIMATE:
        note = (
            "Generated from approximate billing metric."
            if observation.metric
            else "Historical inventory snapshot is approximate."
        )
    BillingAccrual.objects.create(
        **scope,
        charge_type=ChargeType.STORAGE,
        rule=rule,
        currency=rule.currency,
        quantity=event.quantity,
        unit_price=pricing.effective_price,
        amount=pricing.final_amount,
        tax_amount=tax,
        status=AccrualStatus.OPEN,
        event=event,
        created_by=by_user,
        bundle_key=bundle_key,
        source_quality=observation.quality,
        source_note=note,
        acc_fingerprint=f"STORAGE|event:{event.pk}",
    )
    return 1, 1


@transaction.atomic
def _accrue_storage_day(owner_id, warehouse_id, service_date, by_user, *, onhand, metric_types):
    """Reprice a day's selected storage dimensions in a deterministic order."""
    lock_open_storage_periods(owner_id, warehouse_id, service_date, service_date)
    scope = dict(owner_id=owner_id, warehouse_id=warehouse_id, service_date=service_date)
    observations = []
    if onhand:
        stock = _onhand_storage(**scope)
        if stock is not None:
            observations.append(stock)
    if metric_types:
        methods = {
            metric_type: method
            for method, metric_type in STORAGE_METRICS.items()
            if metric_type in metric_types
        }
        rows = (
            BillingMetricDaily.objects.select_for_update()
            .filter(**scope, metric_type__in=methods)
            .order_by("pk")
        )
        observations.extend(
            _StorageInput(methods[row.metric_type], row.value, row.source_quality, row)
            for row in rows
        )
    if not observations:
        return 0, 0

    events = list(
        BillingEvent.objects.select_for_update()
        .filter(
            **scope,
            charge_type=ChargeType.STORAGE,
            calc_method__in=[o.method for o in observations],
        )
        .exclude(pricing_status=PricingStatus.SUPERSEDED)
        .order_by("pk")
    )
    charges = list(
        effective_accruals(BillingAccrual.objects.select_for_update())
        .filter(event__in=events)
        .order_by("pk")
    )
    if (
        any(
            a.status != AccrualStatus.OPEN
            or a.period_id
            or a.charge_type != ChargeType.STORAGE
            or any(getattr(a, field) != value for field, value in scope.items())
            for a in charges
        )
        or BillLine.objects.filter(accrual__in=charges).exists()
    ):
        raise StorageCorrectionBlocked("存在已关联账期、已开票或范围异常的仓储应计，不能自动更正。")

    # All rows about to be repriced share the same initial daily budget.
    # Restore unchanged rows to the used amount as we advance through the day.
    pending = {a.pk for a in charges}
    created_events = created_accruals = 0
    for observation in observations:
        prior = [e for e in events if e.calc_method == observation.method]
        if not prior and not observation.metric and not observation.quantity:
            continue
        prior_ids = {e.pk for e in prior}
        replaced = [a for a in charges if a.event_id in prior_ids]
        ev, acc = _replace_storage_charge(scope, observation, prior, replaced, pending, by_user)
        pending.difference_update(a.pk for a in replaced)
        created_events += ev
        created_accruals += acc
    return created_events, created_accruals


def accrue_storage_for_date(
    owner_id, warehouse_id, service_date: datetime.date, by_user=None
) -> Tuple[int, int]:
    """按实时在库量或历史快照计提基本单位仓储费，返回新增事件和应计数。"""
    return _accrue_storage_day(
        owner_id, warehouse_id, service_date, by_user, onhand=True, metric_types=()
    )


def accrue_metrics_for_date(
    owner_id, warehouse_id, service_date: datetime.date, by_user=None, *, metric_types=None
) -> Tuple[int, int]:
    """计提托盘、体积和按月摊日的面积费用。订单金额由订单处理单独计费。"""
    return _accrue_storage_day(
        owner_id,
        warehouse_id,
        service_date,
        by_user,
        onhand=False,
        metric_types=STORAGE_METRICS.values() if metric_types is None else metric_types,
    )


def accrue_daily_storage(owner_id, warehouse_id, service_date, by_user=None):
    """Recalculate on-hand and metric charges together, including shared daily caps."""
    return _accrue_storage_day(
        owner_id,
        warehouse_id,
        service_date,
        by_user,
        onhand=True,
        metric_types=STORAGE_METRICS.values(),
    )


# ------------------------ 路径四：订单处理费（从已过账扫描日志汇总） ------------------------ #


def _load_taskline_order_resolver():
    """
    从 Django settings 动态加载订单解析器函数（可插拔设计）。

    配置方式
    --------
    在 settings.py 中设置：
        BILLING_TASKLINE_ORDER_RESOLVER = "myapp.billing.resolvers:resolve_taskline_to_order"

    解析器函数签名
    --------------
        def resolve_taskline_to_order(task_line) -> dict:
            ...

    解析器返回值字典（所有键均可选）
    ----------------------------------
    {
        "order_ids":      set[int],         # 本任务行关联的订单 ID 集合（用于 PER_ORDER）
        "order_line_ids": set[tuple[int,int]], # (order_id, line_id) 元组集合（用于 PER_ORDER_LINE）
        "parcels":        int,              # 包裹数（用于 PER_PARCEL）
        "order_amount":   Decimal,          # 订单商品金额（用于 PERCENT_OF_ORDER_AMOUNT）
        "bundle_key":     str,              # 打包分组键（可选）
    }

    未配置 BILLING_TASKLINE_ORDER_RESOLVER 时使用内置解析器，
    支持从 task_line.src_model/src_id 和 OrderLineSourceLink 解析订单维度。
    """
    path = getattr(settings, "BILLING_TASKLINE_ORDER_RESOLVER", None)
    if not path:
        from allapp.billing.resolvers import taskline_to_order_mapping

        return taskline_to_order_mapping
    mod, func = path.split(":")
    return getattr(importlib.import_module(mod), func)


def _is_order_processing_amount_source(task) -> bool:
    if task is None:
        return False

    from allapp.tasking.models import WmsTask

    return task.task_type in {
        WmsTask.TaskType.DISPATCH,
        WmsTask.TaskType.REVIEW,
    } or (
        task.task_type == WmsTask.TaskType.PICK
        and task.review_status == WmsTask.ReviewStatus.APPROVED
    )


def _load_order_line_amounts(line_ids: Iterable[int]) -> Dict[int, Decimal]:
    line_ids = sorted(set(line_ids))
    if not line_ids:
        return {}

    from allapp.outbound.models import OutboundOrderLine

    line_amount_by_id: Dict[int, Decimal] = {}
    rows = OutboundOrderLine.objects.filter(id__in=line_ids).only(
        "id", "final_line_amount", "base_qty", "base_price"
    )
    for row in rows:
        final_amt = Decimal(row.final_line_amount or 0)
        if final_amt > 0:
            line_amount_by_id[row.id] = final_amt
        else:
            line_amount_by_id[row.id] = Decimal(row.base_qty or 0) * Decimal(row.base_price or 0)
    return line_amount_by_id


@dataclass(frozen=True)
class _OrderInput:
    method: str
    reference: int | None
    line_id: int | None
    quantity: Decimal
    unit: str


def _order_inputs(logs, *, task_id, allowed_methods):
    """Aggregate posted facts in the same order for automatic and period pricing."""
    resolver = _load_taskline_order_resolver()
    orders = set()
    lines = set()
    parcels = defaultdict(int)
    bundles = {}
    mapped_amounts = defaultdict(Decimal)
    line_ids = defaultdict(set)
    for log in logs.select_related("task", "task_line").order_by("pk"):
        if not log.task_line or resolver is None:
            continue
        mapping = resolver(log.task_line) or {}
        day = log.posted_at.date()
        for order in mapping.get("order_ids", ()):
            orders.add((day, order))
        source = task_id is not None or _is_order_processing_amount_source(log.task)
        for order, line in mapping.get("order_line_ids", ()):
            lines.add((day, order, line))
            if source:
                line_ids[day, log.task_id].add(line)
        if mapping.get("parcels"):
            parcels[day, log.task_id] += int(mapping["parcels"])
        if source and mapping.get("order_amount"):
            mapped_amounts[day, log.task_id] += Decimal(mapping["order_amount"])
        if mapping.get("bundle_key"):
            bundles[day] = mapping["bundle_key"]

    by_day = defaultdict(list)

    def add(day, method, reference, line_id, qty, unit):
        if qty > 0 and (allowed_methods is None or method in allowed_methods):
            by_day[day].append(_OrderInput(method, reference, line_id, Decimal(qty), unit))

    for day, order in sorted(orders):
        add(day, CalcMethod.PER_ORDER, order, None, 1, "ORDER")
    for day, order, line in sorted(lines):
        add(day, CalcMethod.PER_ORDER_LINE, order, line, 1, "ORDER_LINE")
    for (day, task), count in sorted(parcels.items()):
        add(day, CalcMethod.PER_PARCEL, task, None, count, "PARCEL")
    if allowed_methods is None or CalcMethod.PERCENT_OF_ORDER_AMOUNT in allowed_methods:
        amounts = _load_order_line_amounts(line for ids in line_ids.values() for line in ids)
        for key, ids in line_ids.items():
            if key not in mapped_amounts:
                mapped_amounts[key] = sum(amounts.get(line, Decimal(0)) for line in ids)
        for (day, task), amount in sorted(mapped_amounts.items()):
            add(day, CalcMethod.PERCENT_OF_ORDER_AMOUNT, task, None, amount, "CURRENCY")
    return by_day, bundles


def _supersede_order_totals(replacements, by_user):
    """When the subtotal changes, release the earlier amount before calculating caps."""
    if not replacements:
        return
    by_event = _lock_replaceable_charges({old.pk: old for old, _ in replacements})
    charge_ids = [a.pk for charges in by_event.values() for a in charges]
    BillingAccrual.objects.filter(pk__in=charge_ids).update(status=AccrualStatus.VOID)
    for old, current in replacements:
        old.pricing_detail = {
            **old.pricing_detail,
            "previous_status": old.pricing_status,
            "superseded_by": current.pk,
            "superseded_at": timezone.now().isoformat(),
            "operator_id": getattr(by_user, "pk", None),
        }
        old.pricing_status = PricingStatus.SUPERSEDED
        old.save(update_fields=["pricing_status", "pricing_detail"])


def _match_order_totals(scope, items, *, task_id):
    """Keep the original day or task granularity when recalculating subtotals."""
    prefix = f"{scope['owner_id']}:{scope['warehouse_id']}|-|-|"
    # Existing fingerprints end with the measured quantity. A second subtotal
    # for the same task/day is a revision, not another billable operation.
    prior = defaultdict(list)
    daily = set()
    per_task = set()
    methods = {item.method for item in items}.intersection(ORDER_TOTAL_METHODS)
    totals = BillingEvent.objects.select_for_update().filter(**scope, calc_method__in=methods)
    if task_id is not None:
        totals = totals.filter(
            Q(event_fp__startswith=prefix) | Q(event_fp__startswith=f"{task_id}|-|")
        )
    for old in totals.exclude(pricing_status=PricingStatus.SUPERSEDED).order_by("pk"):
        prior[old.event_fp.rsplit("|", 1)[0]].append(old)
        if old.event_fp.startswith(prefix):
            daily.add(old.calc_method)
        else:
            per_task.add(old.calc_method)
    if daily & per_task:
        raise BillingCorrectionBlocked("同日存在按任务和按日汇总的同类应计，请先核对计费范围。")
    if task_id is not None:
        # A single task cannot update a pre-existing whole-day measurement.
        return [i for i in items if i.method not in daily], prior
    if CalcMethod.PER_PARCEL not in per_task:
        daily.add(CalcMethod.PER_PARCEL)
    grouped = []
    handled = set()
    for item in items:
        if item.method not in daily:
            grouped.append(item)
        elif item.method not in handled:
            total = sum(i.quantity for i in items if i.method == item.method)
            grouped.append(_OrderInput(item.method, None, None, total, item.unit))
            handled.add(item.method)
    return grouped, prior


def _accrue_order_day(owner_id, warehouse_id, day, items, bundle_key, by_user, *, task_id):
    """Keep task and batch identities compatible with already posted events."""
    scope = dict(owner_id=owner_id, warehouse_id=warehouse_id, service_date=day)
    items, prior = _match_order_totals(scope, items, task_id=task_id)
    inputs = []
    replacements = []
    created = 0
    for item in items:
        method = item.method
        parcel = method == CalcMethod.PER_PARCEL
        charge_type = ChargeType.PACK if parcel else ChargeType.DISPATCH
        fp = _event_fp(
            item.reference,
            item.line_id,
            charge_type,
            method,
            day,
            item.quantity,
            scope_key=f"{owner_id}:{warehouse_id}" if item.reference is None else None,
        )
        quantity = _q(item.quantity, "0.01" if item.unit == "CURRENCY" else "0.0001")
        event, new = BillingEvent.objects.select_for_update().get_or_create(
            event_fp=fp,
            defaults=dict(
                **scope,
                charge_type=charge_type,
                calc_method=method,
                quantity=quantity,
                quantity_uom=item.unit,
            ),
        )
        if (
            event.owner_id,
            event.warehouse_id,
            event.service_date,
            event.charge_type,
            event.calc_method,
            event.quantity,
        ) != (owner_id, warehouse_id, day, charge_type, method, quantity):
            raise BillingCorrectionBlocked("原订单计费事件与已过账记录不一致，请核对后重算。")
        created += int(new)
        for old in prior.get(fp.rsplit("|", 1)[0], ()):
            if old.pk != event.pk:
                replacements.append((old, event))
        inputs.append(_ChargeInput(event, item.quantity, bundle_key))
    _supersede_order_totals(replacements, by_user)
    return created, _price_open_events(inputs, by_user)


def _accrue_order_logs(owner_id, warehouse_id, logs, by_user, allowed_methods, *, task_id=None):
    by_day, bundles = _order_inputs(logs, task_id=task_id, allowed_methods=allowed_methods)
    created_events = created_accruals = 0
    for day, items in sorted(by_day.items()):
        # Posting transactions can already hold shared FK locks on the owner.
        # With no period, concurrent tasks must not both upgrade those locks.
        # Event uniqueness and the locked pricing rules serialize daily usage.
        lock_open_billing_periods(
            owner_id, warehouse_id, day, day, lock_owner_if_missing=task_id is None
        )
        events, accruals = _accrue_order_day(
            owner_id, warehouse_id, day, items, bundles.get(day, ""), by_user, task_id=task_id
        )
        created_events += events
        created_accruals += accruals
    logger.info(
        "order processing: owner=%s warehouse=%s task=%s events=%d accruals=%d",
        owner_id,
        warehouse_id,
        task_id,
        created_events,
        created_accruals,
    )
    return created_events, created_accruals


@transaction.atomic
def accrue_order_processing_from_posted(
    owner_id,
    warehouse_id,
    start_date,
    end_date,
    by_user=None,
    allowed_methods: Optional[Set[str]] = None,
) -> Tuple[int, int]:
    """Recalculate order processing fees from the posted scans in an open date range."""
    from allapp.tasking.models import TaskScanLog

    logs = TaskScanLog.objects.filter(
        owner_id=owner_id,
        warehouse_id=warehouse_id,
        status="OK",
        posted_at__date__range=(start_date, end_date),
        task__task_type__in=["DISPATCH", "PACK", "REVIEW", "PICK"],
    )
    return _accrue_order_logs(owner_id, warehouse_id, logs, by_user, allowed_methods)


@transaction.atomic
def accrue_order_processing_for_task(
    task,
    posting_journal,
    by_user=None,
    allowed_methods: Optional[Set[str]] = None,
) -> Tuple[int, int]:
    """Price one task using the same event identities and replacement rules as batch pricing."""
    from allapp.tasking.models import TaskScanLog

    logs = TaskScanLog.objects.filter(
        task=task, status="OK", posted_at__isnull=False, posting_journal=posting_journal
    )
    return _accrue_order_logs(
        task.owner_id, task.warehouse_id, logs, by_user, allowed_methods, task_id=task.pk
    )
