"""Shared identity and checks for daily storage observations and their charges."""

from decimal import Decimal, InvalidOperation
from itertools import groupby
from operator import attrgetter

from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch

from allapp.baseinfo.models import Owner

from .enums import (
    STORAGE_METRICS,
    AccrualStatus,
    CalcMethod,
    ChargeType,
    PeriodStatus,
    PricingStatus,
)
from .models import BillingAccrual, BillingPeriod

STORAGE_METHODS = (*STORAGE_METRICS, CalcMethod.PER_DAY_ONHAND_BASE)
STORAGE_KEY = ("owner_id", "warehouse_id", "service_date", "calc_method")


class BillingCorrectionBlocked(ValueError):
    """An existing settlement must be explicitly reopened before a change."""


class StorageCorrectionBlocked(BillingCorrectionBlocked):
    """Storage corrections retain their own API error code."""


def lock_billing_periods(
    owner_id, warehouse_id, start_date, end_date, *, lock_owner_if_missing=False
):
    """Serialize daily pricing with close and invoice, including range operations."""
    periods = BillingPeriod.objects.filter(
        owner_id=owner_id,
        warehouse_id=warehouse_id,
        start_date__lte=end_date,
        end_date__gte=start_date,
    )
    periods = periods.order_by("pk").only("label", "status")
    if transaction.get_connection().in_atomic_block:
        periods = periods.select_for_update()
        if lock_owner_if_missing and not periods:
            # Before the first period exists, serialize first charges and the
            # FK insert creating the period. Re-read after waiting for the owner.
            Owner.objects.select_for_update().filter(pk=owner_id).only("pk").first()
            periods = periods.all()
    return list(periods)


def lock_open_billing_periods(
    owner_id,
    warehouse_id,
    start_date,
    end_date,
    *,
    conflict=BillingCorrectionBlocked,
    lock_owner_if_missing=True,
):
    for period in lock_billing_periods(
        owner_id, warehouse_id, start_date, end_date, lock_owner_if_missing=lock_owner_if_missing
    ):
        if period.status != PeriodStatus.OPEN:
            raise conflict(f"账期 {period.label} 已关账或开票，请先按财务流程撤销关账或红冲。")


def lock_open_storage_periods(owner_id, warehouse_id, start_date, end_date):
    """Lock the same periods for storage observations and their corrections."""
    lock_open_billing_periods(
        owner_id, warehouse_id, start_date, end_date, conflict=StorageCorrectionBlocked
    )


def effective_accruals(queryset):
    """Exclude voids and the detached originals neutralized by invoice reversal."""
    reversal = BillingAccrual.objects.filter(
        reversal_of_id=OuterRef("pk"),
        is_reversal=True,
        status=AccrualStatus.VOID,
        amount=-OuterRef("amount"),
        tax_amount=-OuterRef("tax_amount"),
    )
    return (
        queryset.filter(is_reversal=False)
        .exclude(status=AccrualStatus.VOID)
        .exclude(Exists(reversal), status=AccrualStatus.INVOICED, period__isnull=True)
    )


def storage_issues(event_scope):
    """Check one observation per billing dimension independently of bill header totals."""
    events = (
        event_scope.filter(charge_type=ChargeType.STORAGE, calc_method__in=STORAGE_METHODS)
        .select_related("metric")
        .prefetch_related(
            Prefetch(
                "billingaccrual_set",
                queryset=effective_accruals(BillingAccrual.objects.all()).order_by("pk"),
                to_attr="current_charges",
            )
        )
        .order_by(*STORAGE_KEY, "pk")
    )
    for key, group in groupby(events.iterator(chunk_size=500), attrgetter(*STORAGE_KEY)):
        observations = list(group)
        current = [e for e in observations if e.pricing_status != PricingStatus.SUPERSEDED]
        charges = [a for e in observations for a in e.current_charges]
        problems = set()
        if len(current) > 1:
            problems.add("multiple_current_events")
        if not current:
            problems.add("current_event_missing")
        if len(charges) > 1:
            problems.add("multiple_active_accruals")
        for event in observations:
            if event.pricing_status != PricingStatus.ACCRUED and event.current_charges:
                problems.add("unexpected_active_accrual")
            if event.pricing_status == PricingStatus.SUPERSEDED:
                continue
            if event.pricing_status == PricingStatus.ACCRUED and not event.current_charges:
                problems.add("active_accrual_missing")
            if event.calc_method in STORAGE_METRICS:
                metric = event.metric
                if not metric:
                    problems.add("storage_metric_missing")
                elif (
                    metric.owner_id != event.owner_id
                    or metric.warehouse_id != event.warehouse_id
                    or metric.service_date != event.service_date
                    or metric.metric_type != STORAGE_METRICS[event.calc_method]
                ):
                    problems.add("storage_metric_scope_mismatch")
                elif metric.value != event.quantity:
                    problems.add("metric_quantity_mismatch")
            for charge in event.current_charges:
                if (
                    charge.owner_id != event.owner_id
                    or charge.warehouse_id != event.warehouse_id
                    or charge.service_date != event.service_date
                    or charge.charge_type != ChargeType.STORAGE
                ):
                    problems.add("storage_accrual_scope_mismatch")
                if charge.quantity != event.quantity:
                    problems.add("accrual_quantity_mismatch")
                # Compare the original daily price. Period caps/bundles can
                # legitimately change the amount and the effective unit price.
                evidence = event.pricing_detail.get("final_amount")
                if evidence is not None:
                    original = charge.pre_adjustment_amount
                    if original is None:
                        original = charge.amount
                    try:
                        if Decimal(str(evidence)) != original:
                            problems.add("accrual_amount_mismatch")
                    except InvalidOperation:
                        problems.add("invalid_daily_price")
        if problems:
            # Avoid exposing another tenant's data even on a malformed legacy link.
            owner_id, warehouse_id, _, _ = key
            visible_charges = [
                a for a in charges if a.owner_id == owner_id and a.warehouse_id == warehouse_id
            ]
            metrics = {
                e.metric_id: str(e.metric.value)
                for e in current
                if e.metric_id
                and e.metric.owner_id == owner_id
                and e.metric.warehouse_id == warehouse_id
            }
            yield {
                **dict(zip(STORAGE_KEY, key)),
                "event_ids": [e.pk for e in current],
                "accrual_ids": [a.pk for a in visible_charges],
                "metric_ids": list(metrics),
                "metric_values": list(metrics.values()),
                "event_quantities": [str(e.quantity) for e in current],
                "accrual_quantities": [str(a.quantity) for a in visible_charges],
                "accrual_amounts": [f"{a.currency} {a.amount}" for a in visible_charges],
                "problems": ",".join(sorted(problems)),
            }
