"""Consistency of order pricing evidence and effective accruals."""

from decimal import Decimal, InvalidOperation

from django.db.models import Prefetch

from .daily_storage import effective_accruals
from .enums import AccrualStatus, CalcMethod, PricingStatus
from .models import BillingAccrual

ORDER_METHODS = (
    CalcMethod.PER_ORDER,
    CalcMethod.PER_ORDER_LINE,
    CalcMethod.PER_PARCEL,
    CalcMethod.PERCENT_OF_ORDER_AMOUNT,
)
ORDER_TOTAL_METHODS = (CalcMethod.PER_PARCEL, CalcMethod.PERCENT_OF_ORDER_AMOUNT)


def iter_pricing_checks(events):
    """Return effective charges and problems without loading the full period into memory."""
    events = events.prefetch_related(
        Prefetch(
            "billingaccrual_set",
            queryset=effective_accruals(BillingAccrual.objects.all()).order_by("pk"),
            to_attr="current_charges",
        )
    )
    totals = set()
    daily_by_scope = {}
    for event in events.iterator(chunk_size=500):
        problems = _order_pricing_problems(event)
        if (
            event.calc_method in ORDER_TOTAL_METHODS
            and event.pricing_status != PricingStatus.SUPERSEDED
        ):
            # Older recalculations used distinct fingerprints for differently
            # sized observations of the same task or day.
            prefix = event.event_fp.rpartition("|")[0]
            if prefix.endswith(f"|{event.charge_type}|{event.calc_method}|{event.service_date}"):
                key = (event.owner_id, event.warehouse_id, prefix)
                if key in totals:
                    problems.append("multiple_current_order_totals")
                totals.add(key)
                scope = (event.owner_id, event.warehouse_id, event.service_date, event.calc_method)
                daily = prefix.startswith(f"{event.owner_id}:{event.warehouse_id}|-|-|")
                if daily_by_scope.setdefault(scope, daily) != daily:
                    problems.append("mixed_task_and_day_totals")
        yield event, problems


def _order_pricing_problems(event):
    """Compare the final daily price before any legitimate period adjustments."""
    charges = event.current_charges
    if event.calc_method not in ORDER_METHODS:
        return []
    if event.pricing_status != PricingStatus.ACCRUED:
        return ["unexpected_active_accrual"] if charges else []
    if len(charges) != 1:
        return ["multiple_active_accruals" if charges else "active_accrual_missing"]
    charge = charges[0]
    problems = []
    if (
        charge.owner_id != event.owner_id
        or charge.warehouse_id != event.warehouse_id
        or charge.charge_type != event.charge_type
        or charge.service_date != event.service_date
    ):
        problems.append("accrual_scope_mismatch")
    if charge.quantity != event.quantity:
        problems.append("accrual_quantity_mismatch")
    if event.pricing_rule_id != charge.rule_id:
        problems.append("accrual_rule_mismatch")
    if not isinstance(event.pricing_detail, dict):
        return [*problems, "invalid_daily_price"]
    evidence = event.pricing_detail.get("final_amount")
    if evidence is not None:
        daily_amount = charge.pre_adjustment_amount
        if charge.status == AccrualStatus.OPEN or daily_amount is None:
            daily_amount = charge.amount
        try:
            if Decimal(str(evidence)) != daily_amount:
                problems.append("accrual_amount_mismatch")
        except InvalidOperation:
            problems.append("invalid_daily_price")
    return problems
