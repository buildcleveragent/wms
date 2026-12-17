"""Non-configurable billing integrity gates and safe event repricing."""

import datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from allapp.billing.daily_storage import (
    STORAGE_METHODS,
    BillingCorrectionBlocked,
    effective_accruals,
    lock_open_billing_periods,
    storage_issues,
)
from allapp.billing.enums import (
    DAILY_CONTRACT_METRICS,
    AccrualStatus,
    ChargeType,
    PricingStatus,
    SourceQuality,
)
from allapp.billing.models import (
    BillingAccrual,
    BillingEvent,
    BillingMetricDaily,
    BillingPeriod,
    BillingServiceContract,
)
from allapp.billing.order_pricing import ORDER_METHODS, iter_pricing_checks
from allapp.inventory.daily_close_advisory import inventory_close_warnings
from allapp.tasking.models import WmsTask

from ._common import (
    DailyPricingUsage,
    _acc_fp,
    _billable_quantity,
    _compute_daily_fee_with_rule,
    _finalize_daily_price,
    _next_charge_fingerprint,
    _q,
    _select_rule,
)


class BillingCloseBlocked(ValueError):
    def __init__(self, readiness):
        self.readiness = readiness
        details = [item["detail"] for item in readiness.get("blockers", []) if item.get("detail")]
        super().__init__(" ".join(details) or "账期未通过关账或开票检查。")


def _blocker(code, queryset, fields, detail, *, sample_offset=0, sample_limit=10):
    count = queryset.count()
    if not count:
        return None
    return {
        "code": code,
        "count": count,
        "detail": detail,
        "samples": list(
            queryset.order_by("id").values(*fields)[sample_offset : sample_offset + sample_limit]
        ),
    }


def order_pricing_blocker(event_scope, *, sample_offset=0, sample_limit=10):
    """Require a recalculation for ambiguous charges left by earlier pricing runs."""
    events = event_scope.filter(calc_method__in=ORDER_METHODS).order_by("pk")
    count = 0
    samples = []
    for event, problems in iter_pricing_checks(events):
        if not problems:
            continue
        if sample_offset <= count < sample_offset + sample_limit:
            samples.append(
                {
                    "id": event.pk,
                    "service_date": event.service_date,
                    "calc_method": event.calc_method,
                    "problems": problems,
                }
            )
        count += 1
    if count:
        return {
            "code": "BILLING_ORDER_PRICING_INCONSISTENT",
            "count": count,
            "detail": "订单处理费重复或与计价结果不一致，请核对后重新计提。",
            "samples": samples,
        }


def build_close_readiness(
    *,
    owner_id,
    warehouse_id,
    start_date,
    end_date,
    for_invoice=False,
    sample_offset=0,
    sample_limit=10,
):
    from functools import partial

    blocker = partial(_blocker, sample_offset=sample_offset, sample_limit=sample_limit)
    event_scope = BillingEvent.objects.filter(
        owner_id=owner_id,
        warehouse_id=warehouse_id,
        service_date__range=(start_date, end_date),
    )
    accrual_scope = BillingAccrual.objects.filter(
        owner_id=owner_id,
        warehouse_id=warehouse_id,
        service_date__range=(start_date, end_date),
    )
    metric_scope = BillingMetricDaily.objects.filter(
        owner_id=owner_id,
        warehouse_id=warehouse_id,
        service_date__range=(start_date, end_date),
    )
    blockers = [
        order_pricing_blocker(event_scope, sample_offset=sample_offset, sample_limit=sample_limit),
        blocker(
            "BILLING_EVENT_PRICING_INCOMPLETE",
            event_scope.filter(pricing_status__in=[PricingStatus.PENDING, PricingStatus.UNPRICED]),
            (
                "id",
                "service_date",
                "charge_type",
                "calc_method",
                "pricing_status",
                "pricing_reason",
            ),
            "存在待处理或未定价计费事件。",
        ),
        blocker(
            "BILLING_EVENT_ACCRUAL_MISSING",
            event_scope.filter(pricing_status=PricingStatus.ACCRUED).exclude(
                billingaccrual__status__in=[
                    AccrualStatus.OPEN,
                    AccrualStatus.LOCKED,
                    AccrualStatus.INVOICED,
                ]
            ),
            ("id", "service_date", "charge_type", "calc_method"),
            "已计费事件没有有效非 VOID 应计。",
        ),
        blocker(
            "BILLING_NO_CHARGE_EVIDENCE_MISSING",
            event_scope.filter(pricing_status=PricingStatus.NO_CHARGE).filter(
                Q(pricing_rule__isnull=True) | Q(pricing_reason="") | Q(pricing_detail={})
            ),
            ("id", "service_date", "charge_type", "calc_method"),
            "零费用事件缺少规则、原因或计价明细。",
        ),
        blocker(
            "APPROXIMATE_BILLING_DATA",
            accrual_scope.filter(source_quality=SourceQuality.APPROXIMATE).exclude(
                status=AccrualStatus.VOID
            ),
            ("id", "service_date", "charge_type", "source_note"),
            "存在近似来源应计，必须先使用可信快照重建。",
        ),
        blocker(
            "APPROXIMATE_BILLING_METRIC",
            metric_scope.filter(source_quality=SourceQuality.APPROXIMATE),
            ("id", "service_date", "metric_type", "source"),
            "存在近似来源计费指标。",
        ),
        blocker(
            "LOCKED_ACCRUAL_WITHOUT_PERIOD",
            accrual_scope.filter(status=AccrualStatus.LOCKED, period__isnull=True),
            ("id", "owner_id", "warehouse_id", "service_date"),
            "存在历史遗留的无账期 LOCKED 应计。",
        ),
    ]
    issues = list(storage_issues(event_scope))
    if issues:
        blockers.append(
            {
                "code": "BILLING_STORAGE_INCONSISTENT",
                "count": len(issues),
                "detail": "仓储日费用重复或与指标不一致，请核对后重新计提。",
                "samples": issues[sample_offset : sample_offset + sample_limit],
            }
        )
    contracts = BillingServiceContract.objects.filter(
        owner_id=owner_id,
        warehouse_id=warehouse_id,
        is_active=True,
        effective_from__lte=end_date,
    ).filter(Q(effective_to__isnull=True) | Q(effective_to__gte=start_date))
    missing_task_samples = []
    missing_task_count = 0
    for contract in contracts.filter(source_type="TASK").order_by("id"):
        task_scope = WmsTask.objects.filter(
            owner_id=owner_id,
            warehouse_id=warehouse_id,
            task_type=contract.charge_type,
            posting_status=WmsTask.PostingStatus.POSTED,
            posted_at__date__range=(
                max(start_date, contract.effective_from),
                min(end_date, contract.effective_to or end_date),
            ),
        ).exclude(
            billingevent__charge_type=contract.charge_type,
            billingevent__calc_method=contract.calc_method,
        )
        prior_count = missing_task_count
        missing_task_count += task_scope.count()
        if missing_task_count > sample_offset and len(missing_task_samples) < sample_limit:
            offset = max(0, sample_offset - prior_count)
            missing_task_samples.extend(
                list(
                    task_scope.order_by("id").values("id", "task_no", "task_type", "posted_at")[
                        offset : offset + sample_limit - len(missing_task_samples)
                    ]
                )
            )
    if missing_task_count:
        blockers.append(
            {
                "code": "BILLING_CONTRACT_EVENT_MISSING",
                "count": missing_task_count,
                "detail": "服务合同要求计费的已过账任务缺少计费事件。",
                "samples": missing_task_samples,
            }
        )
    missing_metric_count = 0
    missing_metric_samples = []
    for contract in contracts.filter(source_type="DAILY_METRIC").order_by("id"):
        metric_type = DAILY_CONTRACT_METRICS.get(contract.calc_method)
        if not metric_type:
            continue
        range_start = max(start_date, contract.effective_from)
        range_end = min(end_date, contract.effective_to or end_date)
        metric_rows = BillingMetricDaily.objects.filter(
            owner_id=owner_id,
            warehouse_id=warehouse_id,
            metric_type=metric_type,
            service_date__range=(range_start, range_end),
        )
        existing_dates = set(metric_rows.values_list("service_date", flat=True))
        cursor = range_start
        while cursor <= range_end:
            if cursor not in existing_dates:
                missing_metric_count += 1
                if (
                    missing_metric_count > sample_offset
                    and len(missing_metric_samples) < sample_limit
                ):
                    missing_metric_samples.append(
                        {"service_date": cursor, "metric_type": metric_type}
                    )
            cursor += datetime.timedelta(days=1)
        matching_events = event_scope.filter(
            charge_type=contract.charge_type,
            calc_method=contract.calc_method,
            metric_id__isnull=False,
        ).exclude(pricing_status=PricingStatus.SUPERSEDED)
        no_event = metric_rows.exclude(pk__in=matching_events.values("metric_id"))
        prior_count = missing_metric_count
        missing_metric_count += no_event.count()
        if missing_metric_count > sample_offset and len(missing_metric_samples) < sample_limit:
            offset = max(0, sample_offset - prior_count)
            missing_metric_samples.extend(
                list(
                    no_event.order_by("id").values("id", "service_date", "metric_type")[
                        offset : offset + sample_limit - len(missing_metric_samples)
                    ]
                )
            )
    if missing_metric_count:
        blockers.append(
            {
                "code": "BILLING_CONTRACT_METRIC_EVENT_MISSING",
                "count": missing_metric_count,
                "detail": "服务合同要求的日指标或对应计费事件缺失。",
                "samples": missing_metric_samples,
            }
        )
    period = BillingPeriod.objects.filter(
        owner_id=owner_id,
        warehouse_id=warehouse_id,
        start_date=start_date,
        end_date=end_date,
    ).first()
    if period:
        blockers.append(
            blocker(
                "BILLING_ACCRUAL_CURRENCY_MISMATCH",
                period.currency_conflicts(),
                ("id", "service_date", "charge_type", "currency", "amount"),
                f"有效应计费用的币种与账期币种 {period.currency} 不一致。",
            )
        )
    if for_invoice:
        blockers.append(
            blocker(
                "OPEN_ACCRUAL_IN_PERIOD_RANGE",
                accrual_scope.filter(status=AccrualStatus.OPEN, period__isnull=True),
                ("id", "service_date", "charge_type", "amount"),
                "开票范围内仍有未锁定 OPEN 应计。",
            )
        )
        if period and period.closed_at:
            blockers.append(
                blocker(
                    "LATE_ARRIVING_BILLING_EVENT",
                    event_scope.filter(created_at__gt=period.closed_at),
                    ("id", "service_date", "charge_type", "created_at"),
                    "账期关闭后出现服务日期落在账期内的计费事件。",
                )
            )
    blockers = [item for item in blockers if item]
    return {
        "ready": not blockers,
        "inventory_close_warnings": inventory_close_warnings(
            owner_id, warehouse_id, start_date, end_date
        ),
        "blocker_count": sum(item["count"] for item in blockers),
        "blockers": blockers,
        "by_code": {item["code"]: item["count"] for item in blockers},
    }


def ensure_close_readiness(**kwargs):
    readiness = build_close_readiness(**kwargs)
    if not readiness["ready"]:
        raise BillingCloseBlocked(readiness)
    return readiness


@transaction.atomic
def reprice_unpriced_events(
    *, owner_id, warehouse_id, date_from, date_to, dry_run=True, by_user=None
):
    scope = BillingEvent.objects.filter(
        owner_id=owner_id,
        warehouse_id=warehouse_id,
        service_date__range=(date_from, date_to),
    )
    pending = scope.filter(pricing_status__in=[PricingStatus.UNPRICED, PricingStatus.PENDING])
    # An old unpriced event cannot be priced from a measurement that was
    # replaced, or after the period closed. Only a full daily recalculation
    # may resolve ambiguous observations.
    days = list(pending.order_by("service_date").values_list("service_date", flat=True).distinct())
    blocked_days = set()
    for day in days:
        try:
            lock_open_billing_periods(owner_id, warehouse_id, day, day)
        except BillingCorrectionBlocked:
            blocked_days.add(day)
    events = list(
        pending.filter(service_date__in=days).select_for_update().order_by("service_date", "id")
    )
    work_ids = {
        e.pk for e in events if e.calc_method in ORDER_METHODS or e.posting_journal_id is not None
    }
    already_charged = set(
        effective_accruals(BillingAccrual.objects.select_for_update())
        .filter(event_id__in=work_ids)
        .values_list("event_id", flat=True)
    )
    storage_days = {
        e.service_date
        for e in events
        if e.charge_type == ChargeType.STORAGE and e.calc_method in STORAGE_METHODS
    }
    invalid_storage = {
        (issue["service_date"], issue["calc_method"])
        for issue in storage_issues(scope.filter(service_date__in=list(storage_days)))
    }
    result = {
        "scanned": len(events),
        "repriced": 0,
        "no_charge": 0,
        "still_unpriced": 0,
        "errors": [],
    }
    preview_usage = DailyPricingUsage() if dry_run else None
    for event in events:
        if event.pk in work_ids and (
            event.pk in already_charged or event.service_date in blocked_days
        ):
            code = (
                "ORDER_RECALCULATION_REQUIRED"
                if event.calc_method in ORDER_METHODS
                else "POSTING_RECALCULATION_REQUIRED"
            )
            result["errors"].append({"event": event.id, "code": code})
            continue
        if event.charge_type == ChargeType.STORAGE and (
            event.service_date in blocked_days
            or (event.service_date, event.calc_method) in invalid_storage
        ):
            result["errors"].append({"event": event.id, "code": "STORAGE_RECALCULATION_REQUIRED"})
            continue
        if not event.calc_method:
            result["errors"].append({"event": event.id, "code": "CALC_METHOD_MISSING"})
            continue
        rule = _select_rule(
            event.owner_id,
            event.warehouse_id,
            event.charge_type,
            event.calc_method,
            event.service_date,
        )
        if not rule:
            result["still_unpriced"] += 1
            if not dry_run:
                event.pricing_status = PricingStatus.UNPRICED
                event.pricing_reason = "NO_ACTIVE_RULE"
                event.save(update_fields=["pricing_status", "pricing_reason"])
            continue
        quantity = _billable_quantity(event)
        raw_amount, _ = _compute_daily_fee_with_rule(rule, quantity, event.service_date)
        pricing = _finalize_daily_price(
            rule,
            event.owner_id,
            event.warehouse_id,
            event.service_date,
            quantity,
            raw_amount,
            usage=preview_usage,
        )
        if pricing.final_amount <= 0:
            result["no_charge"] += 1
            if not dry_run:
                event.pricing_status = PricingStatus.NO_CHARGE
                event.pricing_rule = rule
                event.pricing_reason = (
                    pricing.limit_reasons[-1] if pricing.limit_reasons else "ZERO_RATE"
                )
                event.pricing_detail = pricing.as_detail()
                event.priced_at = timezone.now()
                event.save(
                    update_fields=[
                        "pricing_status",
                        "pricing_rule",
                        "pricing_reason",
                        "pricing_detail",
                        "priced_at",
                    ]
                )
            continue
        result["repriced"] += 1
        bundle_key = event.bundle_key or rule.bundle_key or ""
        if dry_run:
            # The write path sees preceding charges in SQL. Account for them
            # explicitly when previewing, without touching the event or ledger.
            preview_usage.include(event, rule.pk, bundle_key, pricing.final_amount)
            continue
        effective_price = pricing.effective_price
        if event.pk in work_ids:
            fingerprint = _next_charge_fingerprint(event)
        else:
            fingerprint = _acc_fp(
                event.owner_id,
                event.warehouse_id,
                rule.id,
                event.charge_type,
                event.service_date,
                quantity,
                effective_price,
                rule.currency,
                event.event_fp,
            )
        accrual, _created = BillingAccrual.objects.get_or_create(
            acc_fingerprint=fingerprint,
            defaults={
                "owner_id": event.owner_id,
                "warehouse_id": event.warehouse_id,
                "charge_type": event.charge_type,
                "rule": rule,
                "service_date": event.service_date,
                "currency": rule.currency,
                "quantity": _q(quantity, "0.0001"),
                "unit_price": effective_price,
                "amount": pricing.final_amount,
                "tax_amount": (
                    _q(pricing.final_amount * (rule.tax_rate or 0), "0.01")
                    if rule.taxable
                    else Decimal("0.00")
                ),
                "status": AccrualStatus.OPEN,
                "event": event,
                "created_by": by_user,
                "bundle_key": bundle_key,
                "source_quality": (
                    event.metric.source_quality if event.metric_id else SourceQuality.VERIFIED
                ),
                "source_note": (
                    f"Inherited from metric {event.metric_id}"
                    if event.metric_id and event.metric.source_quality == SourceQuality.APPROXIMATE
                    else ""
                ),
            },
        )
        if accrual.status == AccrualStatus.VOID:
            result["repriced"] -= 1
            result["errors"].append({"event": event.id, "code": "VOID_ACCRUAL_REQUIRES_REPAIR"})
            continue
        event.pricing_status = PricingStatus.ACCRUED
        event.pricing_rule = rule
        event.pricing_reason = "PRICED"
        event.pricing_detail = pricing.as_detail()
        event.priced_at = timezone.now()
        event.save(
            update_fields=[
                "pricing_status",
                "pricing_rule",
                "pricing_reason",
                "pricing_detail",
                "priced_at",
            ]
        )
    return result
