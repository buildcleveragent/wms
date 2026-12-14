"""Daily storage is a replaceable observation, never an additive transaction."""

import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from io import StringIO
from threading import Barrier, Event
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.db.models import Sum
from django.utils import timezone
from rest_framework.test import APIClient

from allapp.accounts.models import UserRoleScope
from allapp.baseinfo.models import Owner, OwnerWarehouseBinding
from allapp.billing.daily_storage import StorageCorrectionBlocked
from allapp.billing.enums import (
    AccrualStatus,
    BillStatus,
    BundleScope,
    BundleType,
    CalcMethod,
    CapMode,
    ChargeType,
    MetricType,
    PeriodStatus,
    PricingStatus,
)
from allapp.billing.models import (
    Bill,
    BillingAccrual,
    BillingEvent,
    BillingMetricDaily,
    BillingPeriod,
    BillingRule,
    BillingServiceContract,
    BillLine,
)
from allapp.billing.services import (
    accrue_metrics_for_date,
    accrue_storage_for_date,
    generate_invoice_for_period,
    generate_metrics_for_date,
    lock_period,
    reprice_unpriced_events,
    run_scheduled_metric_generation_for_date,
    unlock_period,
)
from allapp.billing.services.integrity import BillingCloseBlocked, build_close_readiness
from allapp.billing.services.ledger import financial_ledger_accruals
from allapp.core.data_accuracy import reconcile_billing_accuracy
from allapp.inventory.models import InventoryDetail
from allapp.locations.models import Location, Subwarehouse, Warehouse
from allapp.products.models import Product, ProductUom


@pytest.fixture
def period(db):
    owner = Owner.objects.create(name="Storage client", code="STORAGE")
    warehouse = Warehouse.objects.create(name="Storage warehouse", code="STORAGE")
    OwnerWarehouseBinding.objects.create(owner=owner, warehouse=warehouse)
    day = timezone.now().date()
    return BillingPeriod.objects.create(
        owner=owner, warehouse=warehouse, label="storage", start_date=day, end_date=day
    )


@pytest.fixture
def api(period):
    user = get_user_model().objects.create_user(username="storage-operator")
    user.user_permissions.add(*Permission.objects.filter(content_type__app_label="billing"))
    UserRoleScope.objects.create(
        user=user, role=UserRoleScope.Role.OWNER_MANAGER, owner=period.owner
    )
    client = APIClient()
    client.force_authenticate(user)
    return client


@pytest.fixture
def scope(period):
    return dict(
        owner_id=period.owner_id, warehouse_id=period.warehouse_id, service_date=period.start_date
    )


@pytest.fixture
def metric(scope):
    return BillingMetricDaily.objects.create(
        **scope, metric_type=MetricType.CBM, value=D(2), source="manual"
    )


@pytest.fixture
def rule(period):
    return BillingRule.objects.create(
        owner=period.owner,
        warehouse=period.warehouse,
        charge_type=ChargeType.STORAGE,
        calc_method=CalcMethod.PER_CBM_DAY,
        unit_price=D(2),
    )


def period_range(period):
    return dict(
        owner_id=period.owner_id,
        warehouse_id=period.warehouse_id,
        start_date=period.start_date,
        end_date=period.end_date,
    )


def storage_check(period):
    result = reconcile_billing_accuracy(period_id=period.pk)
    return next(c for c in result["checks"] if c["name"] == "billing_daily_storage_consistency")


def test_currency_change_cannot_strand_open_charges(api, period, scope, metric, rule):
    url = f"/api/billing/periods/{period.pk}/"
    accrue_metrics_for_date(**scope)
    response = api.patch(url, {"currency": "USD"}, format="json")
    assert response.status_code == 400
    assert "币种" in str(response.data)
    period.refresh_from_db()
    assert period.currency == "CNY"
    assert BillingAccrual.objects.get(status=AccrualStatus.OPEN).currency == "CNY"

    metric.value = 0
    metric.save()
    accrue_metrics_for_date(**scope)
    assert not BillingAccrual.objects.exclude(status=AccrualStatus.VOID).exists()
    assert api.patch(url, {"currency": "USD"}, format="json").status_code == 200


@pytest.mark.parametrize("currency", ["USD", "cny"])
def test_mismatched_period_cannot_lock_even_without_optional_gate(
    api, period, scope, metric, rule, settings, currency
):
    settings.BILLING_RECONCILIATION_GATE_LOCK_ENABLED = False
    url = f"/api/billing/periods/{period.pk}/"
    period.currency = currency
    period.save()
    accrue_metrics_for_date(**scope)
    charge = BillingAccrual.objects.get(status=AccrualStatus.OPEN)
    readiness = build_close_readiness(**period_range(period))
    assert not readiness["ready"]
    code = "BILLING_ACCRUAL_CURRENCY_MISMATCH"
    assert readiness["by_code"][code] == 1
    blocker = next(b for b in readiness["blockers"] if b["code"] == code)
    assert blocker["samples"][0]["id"] == charge.pk
    assert blocker["samples"][0]["currency"] == "CNY"
    assert api.post(url + "preview-lock/").status_code == 400
    with pytest.raises(BillingCloseBlocked, match="币种"):
        lock_period(**period_range(period), label=period.label)
    response = api.post(url + "lock/")
    assert response.status_code == 409
    assert response.data["readiness"]["by_code"][code] == 1
    period.refresh_from_db()
    charge.refresh_from_db()
    assert (period.status, charge.status, charge.period_id) == (
        PeriodStatus.OPEN,
        AccrualStatus.OPEN,
        None,
    )
    assert not Bill.objects.exists()
    assert api.patch(url, {"currency": "CNY"}, format="json").status_code == 200
    assert api.post(url + "lock/").status_code == 200


def test_stale_mixed_currency_blocker_is_visible_before_invoice(
    period, scope, metric, rule, settings
):
    settings.BILLING_RECONCILIATION_GATE_INVOICE_ENABLED = False
    accrue_metrics_for_date(**scope)
    closed = lock_period(**period_range(period), label=period.label)
    BillingAccrual.objects.filter(period=closed, status=AccrualStatus.LOCKED).update(currency="USD")
    readiness = build_close_readiness(**period_range(closed), for_invoice=True)
    assert readiness["by_code"]["BILLING_ACCRUAL_CURRENCY_MISMATCH"] == 1
    with pytest.raises(BillingCloseBlocked, match="币种"):
        generate_invoice_for_period(closed, invoice_no="MISMATCH", due_date=closed.end_date)
    assert not Bill.objects.exists()


def test_currency_checked_again_on_actual_locked_rows(period, scope, metric, rule, settings):
    from allapp.billing.services.integrity import ensure_close_readiness

    settings.BILLING_RECONCILIATION_GATE_LOCK_ENABLED = False
    accrue_metrics_for_date(**scope)

    def change_after_check(**kwargs):
        result = ensure_close_readiness(**kwargs)
        BillingAccrual.objects.filter(status=AccrualStatus.OPEN).update(currency="USD")
        return result

    with (
        patch(
            "allapp.billing.services.period.ensure_close_readiness", side_effect=change_after_check
        ),
        pytest.raises(ValidationError, match="币种"),
    ):
        lock_period(**period_range(period), label=period.label)
    period.refresh_from_db()
    assert period.status == PeriodStatus.OPEN
    charge = BillingAccrual.objects.get()
    assert (charge.status, charge.period_id, charge.currency) == (AccrualStatus.OPEN, None, "CNY")


@pytest.mark.parametrize("values", [(2, 3), (3, 2), (3, 0), (2, 3, 2), (2, 2), (2, 0, 3)])
def test_metric_edits_replace_charge_through_invoice(api, period, metric, rule, values):
    BillingServiceContract.objects.create(
        owner=period.owner,
        warehouse=period.warehouse,
        charge_type=ChargeType.STORAGE,
        calc_method=rule.calc_method,
        source_type="DAILY_METRIC",
        effective_from=period.start_date,
    )
    url = f"/api/billing/periods/{period.pk}/"
    for value in values:
        response = api.patch(f"/api/billing/metrics/{metric.pk}/", {"value": value}, format="json")
        assert response.status_code == 200
        assert api.post(url + "accrue-storage/").status_code == 200
    repeated = api.post(url + "accrue-storage/")
    assert repeated.status_code == 200
    assert repeated.data["events_created"] == repeated.data["accruals_created"] == 0
    assert api.post(url + "lock/").status_code == 200
    response = api.post(
        url + "invoice/",
        {"invoice_no": "CORRECT", "due_date": period.end_date.isoformat()},
        format="json",
    )
    assert response.status_code == 201
    bill = Bill.objects.get(period=period)
    expected = D(values[-1]) * 2
    assert bill.total == expected
    assert list(bill.lines.values_list("quantity", "amount")) == (
        [(D(values[-1]), expected)] if expected else []
    )
    assert reconcile_billing_accuracy(period_id=period.pk)["ok"]
    current = (
        BillingEvent.objects.filter(metric=metric)
        .exclude(pricing_status=PricingStatus.SUPERSEDED)
        .get()
    )
    assert current.quantity == values[-1]
    assert current.pricing_status == (
        PricingStatus.ACCRUED if expected else PricingStatus.NO_CHARGE
    )
    history = BillingAccrual.objects.filter(status=AccrualStatus.VOID).order_by("id")
    assert list(history.values_list("amount", flat=True)) == [
        D(previous) * 2 for previous, new in zip(values, values[1:]) if previous and previous != new
    ]
    assert not history.filter(is_reversal=True).exists()


@pytest.mark.parametrize("duplicate", [False, True])
def test_legacy_or_unrecalculated_storage_blocks_close_even_without_optional_gate(
    api, scope, period, metric, rule, settings, duplicate
):
    settings.BILLING_RECONCILIATION_GATE_LOCK_ENABLED = False
    accrue_metrics_for_date(**scope)
    metric.value = D(3)
    metric.save()
    if duplicate:
        event = BillingEvent.objects.create(
            **scope,
            metric=metric,
            charge_type=ChargeType.STORAGE,
            calc_method=rule.calc_method,
            quantity=D(3),
            event_fp="legacy-v2",
        )
        BillingAccrual.objects.create(
            **scope,
            event=event,
            rule=rule,
            charge_type=ChargeType.STORAGE,
            quantity=D(3),
            unit_price=D(2),
            amount=D(6),
            acc_fingerprint="legacy-v2",
        )
    readiness = build_close_readiness(**period_range(period))
    assert readiness["by_code"]["BILLING_STORAGE_INCONSISTENT"] == 1
    issue = storage_check(period)
    assert issue["issue_count"] == 1
    assert "metric_quantity_mismatch" in issue["samples"][0]["problems"]
    if duplicate:
        assert "multiple_active_accruals" in issue["samples"][0]["problems"]
    response = api.post(f"/api/billing/periods/{period.pk}/lock/")
    assert response.status_code == 409
    assert response.data["code"] == "BILLING_CLOSE_BLOCKED"
    assert response.data["readiness"]["by_code"]["BILLING_STORAGE_INCONSISTENT"] == 1
    period.refresh_from_db()
    assert period.status == PeriodStatus.OPEN
    accrue_metrics_for_date(**scope)
    assert BillingAccrual.objects.get(status=AccrualStatus.OPEN).amount == D(6)
    assert storage_check(period)["ok"]


def test_daily_cap_does_not_count_replaced_amount_or_retries(scope, metric, rule):
    rule.cap_mode = CapMode.PER_DAY
    rule.cap_amount = D(5)
    rule.taxable = True
    rule.tax_rate = D("0.06")
    rule.save()
    for quantity, amount in [(2, 4), (3, 5), (1, 2), (3, 5)]:
        metric.value = D(quantity)
        metric.save()
        accrue_metrics_for_date(**scope)
        current = BillingAccrual.objects.get(status=AccrualStatus.OPEN)
        assert current.amount == D(amount)
        assert current.tax_amount == D(amount) * D("0.06")
        assert accrue_metrics_for_date(**scope) == (0, 0)
        assert BillingAccrual.objects.get(status=AccrualStatus.OPEN) == current


def test_settled_metrics_are_protected_and_reversal_does_not_use_daily_cap(
    api, period, metric, rule, scope
):
    rule.cap_mode = CapMode.PER_DAY
    rule.cap_amount = D(6)
    rule.save()
    accrue_metrics_for_date(**scope)
    url = f"/api/billing/metrics/{metric.pk}/"
    assert api.delete(url).status_code == 400
    assert api.patch(url, {"metric_type": "PALLET"}, format="json").status_code == 400
    closed = lock_period(**period_range(period), label=period.label)
    assert api.patch(url, {"value": 3}, format="json").status_code == 400
    assert api.post(f"/api/billing/periods/{period.pk}/generate-metrics/").status_code == 409
    with pytest.raises(StorageCorrectionBlocked):
        accrue_metrics_for_date(**scope)
    with pytest.raises(ValidationError):
        metric.delete()
    initial = generate_invoice_for_period(closed, "BILL-1", due_date=period.end_date)
    assert api.patch(url, {"value": 3}, format="json").status_code == 400
    metric.refresh_from_db()
    assert metric.value == 2
    assert initial.total == 4
    unlock_period(closed, reason="Client corrected day volume")
    metric.value = D(3)
    metric.save()
    accrue_metrics_for_date(**scope)
    closed = lock_period(**period_range(period), label=period.label)
    corrected = generate_invoice_for_period(closed, "BILL-2", due_date=period.end_date)
    initial.refresh_from_db()
    assert initial.status == BillStatus.VOID and initial.lines.get().amount == 4
    assert corrected.total == corrected.lines.get().amount == 6
    assert financial_ledger_accruals().aggregate(total=Sum("amount"))["total"] == 6
    assert reconcile_billing_accuracy(period_id=period.pk)["ok"]


def test_post_close_drift_stops_invoice_without_optional_gate(
    scope, metric, rule, period, settings
):
    settings.BILLING_RECONCILIATION_GATE_INVOICE_ENABLED = False
    accrue_metrics_for_date(**scope)
    closed = lock_period(**period_range(period), label=period.label)
    # Simulate a pre-upgrade write bypassing normal app validation.
    BillingMetricDaily.objects.filter(pk=metric.pk).update(value=D(3))
    with pytest.raises(BillingCloseBlocked):
        generate_invoice_for_period(closed, "INVALID", due_date=period.end_date)
    assert not Bill.objects.exists()
    assert BillingAccrual.objects.get().status == AccrualStatus.LOCKED
    assert not storage_check(period)["ok"]
    unlock_period(closed, reason="Recalculate")
    accrue_metrics_for_date(**scope)
    assert BillingAccrual.objects.get(status=AccrualStatus.OPEN).amount == 6


def test_invoiced_duplicate_is_detected_even_if_invoice_and_lines_balance(
    period, scope, metric, rule
):
    period.status = PeriodStatus.INVOICED
    period.save()
    BillingMetricDaily.objects.filter(pk=metric.pk).update(value=D(3))
    bill = Bill.objects.create(
        period=period,
        owner=period.owner,
        warehouse=period.warehouse,
        invoice_no="BEFORE-FIX",
        issue_date=period.end_date,
        due_date=period.end_date,
        subtotal=D(10),
        total=D(10),
        status=BillStatus.ISSUED,
    )
    for qty in (2, 3):
        event = BillingEvent.objects.create(
            **scope,
            metric=metric,
            charge_type=ChargeType.STORAGE,
            calc_method=rule.calc_method,
            quantity=D(qty),
            event_fp=f"legacy-{qty}",
        )
        fields = dict(
            charge_type=ChargeType.STORAGE,
            quantity=D(qty),
            unit_price=D(2),
            amount=D(2 * qty),
            tax_amount=D(0),
        )
        accrual = BillingAccrual.objects.create(
            **scope,
            **fields,
            rule=rule,
            event=event,
            period=period,
            status=AccrualStatus.INVOICED,
            acc_fingerprint=f"legacy-{qty}",
        )
        BillLine.objects.create(**fields, service_date=period.end_date, bill=bill, accrual=accrual)
    result = reconcile_billing_accuracy(period_id=period.pk)
    assert [c["name"] for c in result["checks"] if not c["ok"]] == [
        "billing_daily_storage_consistency"
    ]
    output = StringIO()
    with pytest.raises(CommandError):
        call_command(
            "reconcile_data_accuracy",
            "--billing-only",
            "--period",
            str(period.pk),
            "--json",
            "--fail-on-issues",
            stdout=output,
        )
    report = json.loads(output.getvalue())
    assert report["issue_count"] == 1
    check = next(c for c in report["billing"]["checks"] if not c["ok"])
    assert check["samples"][0]["metric_values"] == ["3.0000"]
    assert check["samples"][0]["accrual_amounts"] == ["CNY 4.00", "CNY 6.00"]
    with pytest.raises(StorageCorrectionBlocked):
        accrue_metrics_for_date(**scope)
    bill.refresh_from_db()
    assert bill.total == 10 and bill.lines.count() == 2

    # Finance explicitly cancels the historical invoice. All four ledger
    # entries (two original, two reversal) must survive the corrected invoice.
    reversal = unlock_period(period, reason="Duplicate daily storage")
    assert reversal["reversal_accruals_created"] == 2
    accrue_metrics_for_date(**scope)
    corrected_period = lock_period(**period_range(period), label=period.label)
    replacement = generate_invoice_for_period(
        corrected_period, "AFTER-FIX", due_date=period.end_date
    )
    bill.refresh_from_db()
    assert bill.status == BillStatus.VOID and bill.total == 10 and bill.lines.count() == 2
    assert replacement.total == replacement.lines.get().amount == 6
    assert financial_ledger_accruals().count() == 5
    assert financial_ledger_accruals().aggregate(total=Sum("amount"))["total"] == 6
    assert reconcile_billing_accuracy(period_id=period.pk)["ok"]


def test_auto_metric_zero_keeps_link_and_never_recharges_old_value(scope, period, metric, rule):
    metric.source = "AUTO:CBM"
    metric.save()
    accrue_metrics_for_date(**scope)
    with patch("allapp.billing.services.metrics._default_metric_payload", return_value=D(0)):
        generated = generate_metrics_for_date(**scope, metric_types=["CBM"])
    assert generated["updated"] == 1 and generated["deleted_zero"] == 0
    metric.refresh_from_db()
    assert metric.value == 0
    assert not storage_check(period)["ok"]
    accrue_metrics_for_date(**scope)
    assert not financial_ledger_accruals().exists()
    assert storage_check(period)["ok"]
    assert BillingEvent.objects.filter(metric=metric).count() == 2


def test_pending_price_does_not_resurrect_stale_storage(scope, period, metric):
    accrue_metrics_for_date(**scope)
    old = BillingEvent.objects.get()
    metric.value = D(3)
    metric.save()
    BillingRule.objects.create(
        owner=period.owner,
        warehouse=period.warehouse,
        charge_type=ChargeType.STORAGE,
        calc_method=CalcMethod.PER_CBM_DAY,
        unit_price=D(2),
    )
    params = dict(
        owner_id=period.owner_id,
        warehouse_id=period.warehouse_id,
        date_from=period.start_date,
        date_to=period.end_date,
        dry_run=False,
    )
    result = reprice_unpriced_events(**params)
    assert result["errors"] == [{"event": old.pk, "code": "STORAGE_RECALCULATION_REQUIRED"}]
    assert not BillingAccrual.objects.exists()
    accrue_metrics_for_date(**scope)
    assert BillingAccrual.objects.get().amount == 6
    assert reprice_unpriced_events(**params)["scanned"] == 0
    assert build_close_readiness(**period_range(period))["ready"]


def test_correction_is_atomic_on_write_failure(scope, metric, rule):
    accrue_metrics_for_date(**scope)
    metric.value = D(3)
    metric.save()
    with patch.object(BillingAccrual.objects, "create", side_effect=RuntimeError("write failed")):
        with pytest.raises(RuntimeError, match="write failed"):
            accrue_metrics_for_date(**scope)
    original = BillingAccrual.objects.get()
    assert original.status == AccrualStatus.OPEN and original.amount == 4
    assert BillingEvent.objects.get().pricing_status == PricingStatus.ACCRUED
    assert accrue_metrics_for_date(**scope) == (1, 1)
    assert financial_ledger_accruals().get().amount == 6


def test_daily_bundle_reallocates_without_losing_independent_metrics(scope, period, metric, rule):
    bundle = dict(
        bundle_key="DAILY",
        bundle_scope=BundleScope.PER_DAY,
        bundle_type=BundleType.CAP,
        bundle_price=D(7),
    )
    for name, value in bundle.items():
        setattr(rule, name, value)
    rule.save()
    BillingRule.objects.create(
        **bundle,
        owner=period.owner,
        warehouse=period.warehouse,
        charge_type=ChargeType.STORAGE,
        calc_method=CalcMethod.PER_PALLET_DAY,
        unit_price=D(1),
    )
    pallet = BillingMetricDaily.objects.create(
        **scope, metric_type=MetricType.PALLET, value=D(5), source="manual"
    )
    for cbm, expected in [(2, (4, 3)), (4, (7, 0)), (1, (2, 5)), (2, (4, 3))]:
        metric.value = D(cbm)
        metric.save()
        accrue_metrics_for_date(**scope)
        amounts = dict(financial_ledger_accruals().values_list("event__metric_id", "amount"))
        assert (amounts.get(metric.pk, 0), amounts.get(pallet.pk, 0)) == expected
        assert accrue_metrics_for_date(**scope) == (0, 0)
        assert storage_check(period)["ok"]


def test_onhand_recalculation_replaces_by_scope_and_can_clear_stock(period, scope):
    warehouse = period.warehouse
    sub = Subwarehouse.objects.create(warehouse=warehouse, code="SUB", name="Main")
    loc = Location.objects.create(
        warehouse=warehouse, subwarehouse=sub, code="SUB-01-01-01", name="Location 1"
    )
    product = Product.objects.create(
        owner=period.owner,
        code="BOX",
        sku="BOX",
        name="Boxes",
        base_uom=ProductUom.objects.create(code="EA", name="Each", is_active=True),
    )
    stock = InventoryDetail.objects.create(
        owner=period.owner,
        warehouse=warehouse,
        product=product,
        location=loc,
        onhand_qty=D(2),
        is_active=True,
    )
    BillingRule.objects.create(
        owner=period.owner,
        warehouse=warehouse,
        charge_type=ChargeType.STORAGE,
        calc_method=CalcMethod.PER_DAY_ONHAND_BASE,
        unit_price=D(2),
    )
    for qty in (2, 3, 0, 2):
        InventoryDetail.objects.filter(pk=stock.pk).update(onhand_qty=D(qty), available_qty=D(qty))
        accrue_storage_for_date(**scope)
        assert list(financial_ledger_accruals().values_list("amount", flat=True)) == (
            [qty * 2] if qty else []
        )
        assert accrue_storage_for_date(**scope) == (0, 0)
        assert storage_check(period)["ok"]


@pytest.mark.django_db(transaction=True)
def test_two_workers_serialize_one_correction(scope, metric, rule):
    accrue_metrics_for_date(**scope)
    metric.value = D(3)
    metric.save()
    barrier = Barrier(2, timeout=30)

    def recalculate():
        try:
            barrier.wait()
            return accrue_metrics_for_date(**scope)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [executor.submit(recalculate) for _ in range(2)]
        assert sorted(f.result(timeout=60) for f in results) == [(0, 0), (1, 1)]
    assert financial_ledger_accruals().get().amount == 6
    assert BillingAccrual.objects.filter(status=AccrualStatus.VOID).count() == 1


def test_scheduler_can_update_an_existing_charge_without_starting_a_new_one(
    period, scope, rule, metric, settings
):
    settings.BILLING_RECONCILIATION_GATE_ENABLED = True
    settings.BILLING_RECONCILIATION_GATE_DAILY_ENABLED = True
    metric.source = "AUTO:CBM"
    metric.save()
    accrue_metrics_for_date(**scope)
    with patch("allapp.billing.services.metrics._default_metric_payload", return_value=D(3)):
        result = run_scheduled_metric_generation_for_date(
            **scope, metric_types=["CBM", "PALLET"], force=True
        )
    assert result["success"] == 1
    assert BillingMetricDaily.objects.filter(**scope).count() == 2
    assert not BillingEvent.objects.filter(calc_method=CalcMethod.PER_PALLET_DAY).exists()
    assert financial_ledger_accruals().get().amount == 6
    assert storage_check(period)["ok"]


def test_corrections_and_period_audit_are_tenant_day_and_method_scoped(period, scope, metric, rule):
    from datetime import timedelta

    other_wh = Warehouse.objects.create(name="Warehouse 2", code="STORAGE-2")
    other_owner = Owner.objects.create(name="Tenant 2", code="STORAGE-2")
    for extra in (
        {"owner_id": other_owner.pk},
        {"warehouse_id": other_wh.pk},
        {"service_date": period.end_date + timedelta(days=1)},
    ):
        other_scope = {**scope, **extra}
        other_metric = BillingMetricDaily.objects.create(
            **other_scope, metric_type=MetricType.CBM, value=D(2), source="manual"
        )
        BillingRule.objects.get_or_create(
            owner_id=other_scope["owner_id"],
            warehouse_id=other_scope["warehouse_id"],
            charge_type=ChargeType.STORAGE,
            calc_method=rule.calc_method,
            unit_price=D(2),
        )
        accrue_metrics_for_date(**other_scope)
        other_metric.value = D(4)
        other_metric.save()
    accrue_metrics_for_date(**scope)
    metric.value = D(3)
    metric.save()
    accrue_metrics_for_date(**scope)
    assert reconcile_billing_accuracy(period_id=period.pk)["ok"]
    assert reconcile_billing_accuracy()["issue_count"] == 3
    assert financial_ledger_accruals().filter(**scope).get().amount == 6
    assert financial_ledger_accruals().exclude(**scope).filter(amount=D(4)).count() == 3


def test_period_adjustments_are_not_flagged_as_stale_daily_amounts(period, scope, metric, rule):
    rule.cap_mode = CapMode.PER_PERIOD
    rule.cap_amount = D(3)
    rule.save()
    accrue_metrics_for_date(**scope)
    closed = lock_period(**period_range(period), label=period.label)
    assert BillingAccrual.objects.get().amount == 3
    assert storage_check(period)["ok"]
    bill = generate_invoice_for_period(closed, "LIMITED", due_date=period.end_date)
    assert bill.total == 3
    assert storage_check(period)["ok"]


@pytest.mark.django_db(transaction=True)
def test_metric_edit_cannot_cross_the_close_readiness_check(period, scope, metric, rule):
    from allapp.billing.services.integrity import ensure_close_readiness

    accrue_metrics_for_date(**scope)
    validated = Event()
    edit_started = Event()

    def hold_after_validation(**kwargs):
        result = ensure_close_readiness(**kwargs)
        validated.set()
        assert edit_started.wait(30)
        return result

    def close():
        try:
            return lock_period(**period_range(period), label=period.label)
        finally:
            connections.close_all()

    def edit():
        try:
            assert validated.wait(30)
            current = BillingMetricDaily.objects.get(pk=metric.pk)
            current.value = D(3)
            edit_started.set()
            with pytest.raises(ValidationError, match="关账"):
                current.save()
        finally:
            connections.close_all()

    with patch(
        "allapp.billing.services.period.ensure_close_readiness", side_effect=hold_after_validation
    ):
        with ThreadPoolExecutor(max_workers=2) as pool:
            closing, editing = pool.submit(close), pool.submit(edit)
            assert closing.result(timeout=60).status == PeriodStatus.CLOSED
            editing.result(timeout=60)
    metric.refresh_from_db()
    assert metric.value == 2
    assert BillingAccrual.objects.get(status=AccrualStatus.LOCKED).amount == 4


def test_no_ordinary_empty_invoice_without_a_positive_charge_correction(
    period, scope, metric, rule
):
    metric.value = D(0)
    metric.save()
    accrue_metrics_for_date(**scope)
    closed = lock_period(**period_range(period), label=period.label)
    with pytest.raises(ValueError, match="No locked accruals"):
        generate_invoice_for_period(closed, "EMPTY", due_date=period.end_date)
    assert not Bill.objects.exists()
