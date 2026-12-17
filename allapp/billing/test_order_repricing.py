"""Retries, replacement and settlement of posted order processing charges."""

import datetime as dt
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import connections, transaction
from rest_framework.test import APIClient

from allapp.baseinfo.models import Owner
from allapp.billing.enums import (
    AccrualStatus,
    BundleScope,
    BundleType,
    CalcMethod,
    CapMode,
    ChargeType,
    PricingStatus,
)
from allapp.billing.models import BillingAccrual, BillingEvent, BillingPeriod, BillingRule
from allapp.billing.services import (
    _common,
    accrue_for_posting,
    accrue_order_processing_for_task,
    accrue_order_processing_from_posted,
    build_close_readiness,
    generate_invoice_for_period,
    lock_period,
    preview_lock_period,
    reprice_unpriced_events,
    unlock_period,
)
from allapp.billing.services.integrity import BillingCloseBlocked
from allapp.core.data_accuracy import reconcile_billing_accuracy
from allapp.inventory.models import PostingJournal
from allapp.locations.models import Warehouse
from allapp.tasking.models import TaskScanLog, WmsTask, WmsTaskLine

DAY = dt.date(2026, 8, 7)
ORDER = CalcMethod.PER_ORDER
LINE = CalcMethod.PER_ORDER_LINE
PERCENT = CalcMethod.PERCENT_OF_ORDER_AMOUNT
PARCEL = CalcMethod.PER_PARCEL


@pytest.fixture
def period(db):
    owner = Owner.objects.create(name="计提货主", code="REPRICE")
    warehouse = Warehouse.objects.create(name="计提仓库", code="BILL1")
    return BillingPeriod.objects.create(
        owner=owner, warehouse=warehouse, label="ORDER-08", start_date=DAY, end_date=DAY
    )


def post_task(period, number=1):
    task = WmsTask.objects.create(
        owner=period.owner,
        warehouse=period.warehouse,
        task_no=f"ORDER-{number}",
        task_type=WmsTask.TaskType.REVIEW,
    )
    line = WmsTaskLine.objects.create(task=task)
    journal = PostingJournal.objects.create(
        src_model="WmsTask", src_id=task.pk, tx_type="POST", status="POSTED"
    )
    TaskScanLog.objects.create(
        owner=period.owner,
        warehouse=period.warehouse,
        task=task,
        task_line=line,
        posting_journal=journal,
        status=TaskScanLog.ScanStatus.OK,
        qty_base_delta=D(3),
        fp=f"order-{number}",
        label_key=f"label-{number}",
        scan_snapshot_rev=0,
        posted_at=dt.datetime.combine(DAY, dt.time(10, number)),
    )
    return task, journal


def rule_for(period, method=ORDER, **limits):
    return BillingRule.objects.create(
        owner=period.owner,
        warehouse=period.warehouse,
        charge_type=ChargeType.PACK if method == PARCEL else ChargeType.DISPATCH,
        calc_method=method,
        currency="CNY",
        taxable=True,
        tax_rate=D("0.06"),
        unit_price=D("0.10") if method == PERCENT else D(10),
        **limits,
    )


@pytest.fixture(autouse=True)
def mapping():
    def resolve(line):
        return {
            "order_ids": {line.pk},
            "order_line_ids": {(line.pk, line.pk)},
            "order_amount": D(100),
            "parcels": 1,
        }

    with patch(
        "allapp.billing.services.accrual._load_taskline_order_resolver", return_value=resolve
    ):
        yield


def accrue(period, *methods):
    return accrue_order_processing_from_posted(
        period.owner_id, period.warehouse_id, DAY, DAY, allowed_methods=set(methods or [ORDER])
    )


def settle(period, expected):
    args = (period.owner_id, period.warehouse_id, period.label, DAY, DAY)
    preview = preview_lock_period(*args)
    assert preview["adjusted_subtotal"] + preview["adjusted_tax_total"] == D(expected)
    locked = lock_period(*args)
    bill = generate_invoice_for_period(locked, "INV-REPRICE", issue_date=DAY, due_date=DAY)
    assert bill.total == D(expected) == sum(r.amount + r.tax_amount for r in bill.lines.all())
    assert reconcile_billing_accuracy(period_id=period.pk)["ok"]


@pytest.mark.parametrize("method", [ORDER, LINE, PERCENT, PARCEL])
@pytest.mark.parametrize("cap", ["10", "10.01", "15"])
def test_task_and_batch_retries_preserve_one_charge(period, method, cap):
    rule_for(period, method, cap_mode=CapMode.PER_DAY, cap_amount=D(cap))
    task, journal = post_task(period)
    assert accrue_order_processing_for_task(task, journal, allowed_methods={method}) == (1, 1)
    charge = BillingAccrual.objects.get()
    assert accrue_order_processing_for_task(task, journal, allowed_methods={method}) == (0, 0)
    assert accrue(period, method) == (0, 0)
    assert BillingAccrual.objects.get() == charge
    event = BillingEvent.objects.get()
    assert event.pricing_status == PricingStatus.ACCRUED
    assert D(event.pricing_detail["final_amount"]) == charge.amount == D(10)
    settle(period, "10.60")


@pytest.mark.parametrize("bundle", [True, False])
def test_shared_budget_reprices_in_stable_order_and_preserves_history(period, bundle):
    limits = (
        dict(
            bundle_key="A",
            bundle_scope=BundleScope.PER_DAY,
            bundle_type=BundleType.CAP,
            bundle_price=D(15),
        )
        if bundle
        else dict(cap_mode=CapMode.PER_DAY, cap_amount=D(15))
    )
    rule = rule_for(period, **limits)
    post_task(period)
    accrue(period)
    post_task(period, 2)
    assert accrue(period) == (1, 1)
    active = BillingAccrual.objects.filter(status=AccrualStatus.OPEN).order_by("event_id")
    assert list(active.values_list("amount", flat=True)) == [D(10), D(5)]
    for price, expected in [(12, [12, 3]), (15, [15]), (10, [10, 5])]:
        rule.unit_price = D(price)
        rule.save()
        accrue(period)
        assert accrue(period) == (0, 0)
        assert list(active.values_list("amount", flat=True)) == expected
        assert BillingEvent.objects.filter(pricing_status=PricingStatus.ACCRUED).count() == len(
            expected
        )
        assert BillingEvent.objects.filter(
            pricing_status=PricingStatus.NO_CHARGE
        ).count() == 2 - len(expected)
    assert BillingAccrual.objects.filter(status=AccrualStatus.VOID).count() == 5
    settle(period, "15.90")


def test_reverting_price_replaces_open_version_only_and_can_be_retried(period):
    rule = rule_for(period)
    post_task(period)
    assert accrue(period) == (1, 1)
    for price in [12, 10]:
        rule.unit_price = D(price)
        rule.save()
        assert accrue(period) == (0, 1)
        assert accrue(period) == (0, 0)
    assert list(BillingAccrual.objects.order_by("pk").values_list("amount", "status")) == [
        (10, "VOID"),
        (12, "VOID"),
        (10, "OPEN"),
    ]
    settle(period, "10.60")
    original = BillingEvent.objects.get().priced_at
    with pytest.raises(ValueError):
        accrue(period)
    assert BillingEvent.objects.get().priced_at == original


def test_zero_charge_tax_change_and_failed_write_are_atomic(period):
    rule = rule_for(period)
    post_task(period)
    accrue(period)
    rule.unit_price = D(0)
    rule.save()
    assert accrue(period) == (0, 0)
    assert BillingAccrual.objects.get().status == AccrualStatus.VOID
    assert BillingEvent.objects.get().pricing_status == PricingStatus.NO_CHARGE
    rule.unit_price = D(10)
    rule.save()
    accrue(period)
    current = BillingAccrual.objects.get(status=AccrualStatus.OPEN)
    rule.tax_rate = D("0.13")
    rule.save()
    with patch.object(BillingAccrual.objects, "create", side_effect=RuntimeError("write failed")):
        with pytest.raises(RuntimeError, match="write failed"):
            accrue(period)
    assert BillingAccrual.objects.get(status=AccrualStatus.OPEN) == current
    assert accrue(period) == (0, 1)
    settle(period, "11.30")


def test_historical_duplicates_block_settlement_until_recalculated(period):
    rule_for(period, cap_mode=CapMode.PER_DAY, cap_amount=D(15))
    post_task(period)
    accrue(period)
    stale = BillingAccrual.objects.get()
    stale.pk = None
    stale.acc_fingerprint = "legacy-duplicate"
    stale.amount = D(5)
    stale.unit_price = D(5)
    stale.tax_amount = D("0.30")
    stale.save()
    scope = dict(owner_id=period.owner_id, warehouse_id=period.warehouse_id)
    assert not reconcile_billing_accuracy(**scope)["ok"]
    assert not build_close_readiness(**scope, start_date=DAY, end_date=DAY)["ready"]
    args = (period.owner_id, period.warehouse_id, period.label, DAY, DAY)
    with pytest.raises(BillingCloseBlocked):
        preview_lock_period(*args)
    with pytest.raises(BillingCloseBlocked):
        lock_period(*args)
    client = APIClient()
    client.force_authenticate(get_user_model().objects.create_superuser(username="preview"))
    preview = client.post(f"/api/billing/periods/{period.pk}/preview-lock/")
    assert preview.status_code == 409
    assert preview.data["readiness"]["by_code"]["BILLING_ORDER_PRICING_INCONSISTENT"] == 1
    accrue(period)
    settle(period, "10.60")


def test_historical_intermediate_price_blocks_invoice_even_with_a_single_charge(period):
    rule_for(period)
    post_task(period)
    accrue(period)
    BillingAccrual.objects.update(amount=D(12), unit_price=D(12), tax_amount=D(".72"))
    args = (period.owner_id, period.warehouse_id, period.label, DAY, DAY)
    with pytest.raises(BillingCloseBlocked) as blocked:
        lock_period(*args)
    assert (
        "accrual_amount_mismatch"
        in blocked.value.readiness["blockers"][0]["samples"][0]["problems"]
    )
    assert accrue(period) == (0, 1)
    settle(period, "10.60")


def test_daily_bundle_shared_between_order_and_line_reprices_once(period):
    limits = dict(
        bundle_scope=BundleScope.PER_DAY,
        bundle_type=BundleType.CAP,
        bundle_key="TWO-METHODS",
        bundle_price=D(15),
    )
    first = rule_for(period, ORDER, **limits)
    rule_for(period, LINE, **limits)
    post_task(period)
    assert accrue(period, ORDER, LINE) == (2, 2)
    for price, expected in [(15, [15]), (12, [12, 3]), (10, [10, 5])]:
        first.unit_price = D(price)
        first.save()
        accrue(period, ORDER, LINE)
        assert accrue(period, ORDER, LINE) == (0, 0)
        current = BillingAccrual.objects.filter(status=AccrualStatus.OPEN).order_by("rule_id")
        assert list(current.values_list("amount", flat=True)) == expected
    settle(period, "15.90")


def test_more_parcels_in_same_day_replaces_earlier_subtotal(period):
    rule_for(period, PARCEL)
    post_task(period)
    assert accrue(period, PARCEL) == (1, 1)
    post_task(period, 2)
    assert accrue(period, PARCEL) == (1, 1)
    assert accrue(period, PARCEL) == (0, 0)
    current = BillingAccrual.objects.get(status=AccrualStatus.OPEN)
    assert current.amount == 20 and current.quantity == 2
    assert BillingEvent.objects.get(pricing_status=PricingStatus.SUPERSEDED).quantity == 1
    # An older release could leave two independently consistent, payable
    # subtotals for the same day. The overlap must block closing as well.
    BillingEvent.objects.filter(quantity=1).update(pricing_status=PricingStatus.ACCRUED)
    BillingAccrual.objects.filter(quantity=1).update(status=AccrualStatus.OPEN)
    with pytest.raises(BillingCloseBlocked):
        lock_period(period.owner_id, period.warehouse_id, period.label, DAY, DAY)
    assert not reconcile_billing_accuracy(period_id=period.pk)["ok"]
    assert accrue(period, PARCEL) == (0, 0)
    settle(period, "21.20")


def test_batch_reprices_each_task_when_parcels_were_already_priced_by_task(period):
    rule = rule_for(period, PARCEL)
    task, journal = post_task(period)
    assert accrue_order_processing_for_task(task, journal, allowed_methods={PARCEL}) == (1, 1)
    post_task(period, 2)
    rule.unit_price = D(12)
    rule.save()
    assert accrue(period, PARCEL) == (1, 2)
    assert accrue(period, PARCEL) == (0, 0)
    assert BillingAccrual.objects.filter(status=AccrualStatus.OPEN, amount=12).count() == 2
    settle(period, "25.44")


def test_restored_order_amount_keeps_one_percentage_charge(period):
    rule_for(period, PERCENT)
    post_task(period)
    for amount in [100, 120, 100]:
        with patch("allapp.billing.services.accrual._load_taskline_order_resolver") as resolver:
            resolver.return_value = lambda line: {"order_amount": D(amount)}
            accrue(period, PERCENT)
            assert accrue(period, PERCENT) == (0, 0)
        current = BillingAccrual.objects.get(status=AccrualStatus.OPEN)
        assert current.quantity == amount
        assert current.amount == D(amount) / 10
        assert BillingEvent.objects.get(pricing_status=PricingStatus.ACCRUED) == current.event
    settle(period, "10.60")


def test_daily_caps_read_each_budget_once_and_account_for_other_charges(period):
    rule_for(
        period,
        cap_mode=CapMode.PER_DAY,
        cap_amount=D(24),
        bundle_scope=BundleScope.PER_DAY,
        bundle_type=BundleType.CAP,
        bundle_key="DAILY",
        bundle_price=D(25),
    )
    rule_for(
        period,
        LINE,
        bundle_scope=BundleScope.PER_DAY,
        bundle_type=BundleType.CAP,
        bundle_key="DAILY",
        bundle_price=D(25),
    )
    post_task(period)
    accrue(period, LINE)
    for number in range(2, 7):
        post_task(period, number)
    assert accrue(period) == (6, 2)
    with (
        patch.object(_common, "_sum_amount_rule_day", wraps=_common._sum_amount_rule_day) as daily,
        patch.object(
            _common, "_sum_amount_bundle_day", wraps=_common._sum_amount_bundle_day
        ) as shared,
    ):
        assert accrue(period) == (0, 0)
    assert daily.call_count == shared.call_count == 1
    assert list(BillingAccrual.objects.order_by("pk").values_list("amount", flat=True)) == [
        10,
        10,
        5,
    ]
    settle(period, "26.50")


def test_unpriced_recovery_after_deactivating_and_restoring_a_rule(period):
    post_task(period)
    assert accrue(period) == (1, 0)
    rule = rule_for(period, cap_mode=CapMode.PER_DAY, cap_amount=D(15))
    scope = dict(
        owner_id=period.owner_id, warehouse_id=period.warehouse_id, date_from=DAY, date_to=DAY
    )
    assert reprice_unpriced_events(**scope, dry_run=False)["repriced"] == 1
    rule.active = False
    rule.save()
    assert accrue(period) == (0, 0)
    assert BillingAccrual.objects.get().status == AccrualStatus.VOID
    rule.active = True
    rule.save()
    assert reprice_unpriced_events(**scope, dry_run=True)["repriced"] == 1
    assert BillingAccrual.objects.count() == 1
    assert reprice_unpriced_events(**scope, dry_run=False)["repriced"] == 1
    assert accrue(period) == (0, 0)
    settle(period, "10.60")


def test_authorized_reversal_releases_original_fee_and_keeps_its_history(period):
    rule_for(period, cap_mode=CapMode.PER_DAY, cap_amount=D(15))
    post_task(period)
    accrue(period)
    settle(period, "10.60")
    original = BillingAccrual.objects.get()
    actor = get_user_model().objects.create_superuser(username="finance")
    unlock_period(period, by_user=actor, reason="复核后红冲")
    assert accrue(period) == (0, 1)
    assert accrue(period) == (0, 0)
    current = BillingAccrual.objects.get(status=AccrualStatus.OPEN)
    assert current.amount == 10 and current.pk != original.pk
    original.refresh_from_db()
    assert original.status == AccrualStatus.INVOICED
    assert BillingAccrual.objects.get(reversal_of=original).amount == -10
    locked = lock_period(period.owner_id, period.warehouse_id, period.label, DAY, DAY)
    new = generate_invoice_for_period(locked, "INV-NEW", issue_date=DAY, due_date=DAY)
    assert new.total == D("10.60")


def test_period_cap_is_legitimate_and_unlock_restores_the_daily_amount(period):
    rule_for(period, cap_mode=CapMode.PER_PERIOD, cap_amount=D(6))
    post_task(period)
    accrue(period)
    args = (period.owner_id, period.warehouse_id, period.label, DAY, DAY)
    locked = lock_period(*args)
    current = BillingAccrual.objects.get()
    assert current.amount == 6 and current.pre_adjustment_amount == 10
    assert reconcile_billing_accuracy(period_id=period.pk)["ok"]
    with pytest.raises(ValueError):
        accrue(period)
    unlock_period(locked, reason="复核账期限额")
    current.refresh_from_db()
    assert current.amount == 10 and current.pre_adjustment_amount is None
    assert accrue(period) == (0, 0)
    assert BillingAccrual.objects.get() == current
    settle(period, "6.36")


def test_retrying_posted_scan_does_not_consume_daily_budget_twice(period):
    rule = rule_for(period, CalcMethod.PER_LINE, cap_mode=CapMode.PER_DAY, cap_amount=D(15))
    rule.charge_type = ChargeType.REVIEW
    rule.save()
    task, journal = post_task(period)
    assert accrue_for_posting(task, journal) == (1, 1)
    assert accrue_for_posting(task, journal) == (0, 0)
    assert BillingAccrual.objects.get().quantity == 1
    settle(period, "10.60")


@pytest.mark.django_db(transaction=True)
def test_concurrent_postings_before_period_share_daily_limit_without_blocking_owner():
    scope = SimpleNamespace(
        owner=Owner.objects.create(name="并发过账货主", code="POST-OPEN"),
        warehouse=Warehouse.objects.create(name="并发过账仓库", code="POST-OPEN"),
    )
    target = rule_for(scope, cap_mode=CapMode.PER_DAY, cap_amount=D(15))
    barrier = Barrier(2)

    def post(number):
        try:
            with transaction.atomic():
                task, journal = post_task(scope, number)
                barrier.wait(timeout=15)
                accrue_for_posting(task, journal)
                return accrue_order_processing_for_task(task, journal, allowed_methods={ORDER})
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(post, n) for n in (1, 2)]
        assert [f.result(timeout=45) for f in futures] == [(1, 1), (1, 1)]
    live = BillingAccrual.objects.filter(rule=target, status=AccrualStatus.OPEN)
    assert sorted(live.values_list("amount", flat=True)) == [D(5), D(10)]


@pytest.mark.django_db(transaction=True)
def test_two_period_requests_serialize_and_charge_once(period):
    rule_for(period, cap_mode=CapMode.PER_DAY, cap_amount=D(15))
    post_task(period)
    user = get_user_model().objects.create_superuser(username="pricing")
    barrier = Barrier(2)

    def run():
        try:
            client = APIClient()
            client.force_authenticate(get_user_model().objects.get(pk=user.pk))
            barrier.wait(timeout=15)
            response = client.post(f"/api/billing/periods/{period.pk}/accrue-orders-posted/")
            assert response.status_code == 200
            return response.data["accruals_created"]
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(run) for _ in range(2)]
        assert sorted(f.result(timeout=40) for f in results) == [0, 1]
    assert BillingAccrual.objects.get().amount == 10


@pytest.mark.parametrize(
    "task_type,method,billed",
    [
        (WmsTask.TaskType.REVIEW, CalcMethod.PER_LINE, 1),
        (WmsTask.TaskType.DISPATCH, CalcMethod.PER_TASK, 1),
        (WmsTask.TaskType.PICK, CalcMethod.PER_QTY_ABSDEL, 3),
    ],
)
def test_unpriced_posting_recovery_preserves_billable_quantity_and_versions(
    period, task_type, method, billed
):
    task, journal = post_task(period)
    task.task_type = task_type
    task.save(update_fields=["task_type"])
    assert accrue_for_posting(task, journal) == (1, 0)
    rule = rule_for(period, method)
    rule.charge_type = task_type
    rule.save()
    scope = dict(
        owner_id=period.owner_id, warehouse_id=period.warehouse_id, date_from=DAY, date_to=DAY
    )
    for version in (1, 2):
        if version > 1:
            rule.active = False
            rule.save()
            assert accrue_for_posting(task, journal) == (0, 0)
            assert BillingEvent.objects.get().pricing_status == PricingStatus.UNPRICED
            rule.active = True
            rule.save()
        assert reprice_unpriced_events(**scope, dry_run=True)["repriced"] == 1
        assert not BillingAccrual.objects.filter(status=AccrualStatus.OPEN).exists()
        result = reprice_unpriced_events(**scope, dry_run=False)
        assert not result["errors"] and result["repriced"] == 1
        assert reprice_unpriced_events(**scope, dry_run=False)["scanned"] == 0
        assert BillingEvent.objects.get().quantity == 3
        current = BillingAccrual.objects.get(status=AccrualStatus.OPEN)
        assert current.quantity == billed
        assert current.amount == billed * 10
        assert accrue_for_posting(task, journal) == (0, 0)
        assert BillingAccrual.objects.count() == version
        assert BillingAccrual.objects.get(status=AccrualStatus.OPEN) == current
    settle(period, D("10.60") * billed)


@pytest.mark.parametrize("bundle", [True, False])
def test_reprice_preview_applies_shared_daily_allowance_to_later_pending_events(period, bundle):
    post_task(period)
    post_task(period, 2)
    assert accrue(period) == (2, 0)
    limits = (
        dict(bundle_key="SHARED", bundle_scope=BundleScope.PER_DAY, bundle_price=D(10))
        if bundle
        else dict(cap_mode=CapMode.PER_DAY, cap_amount=D(10))
    )
    rule_for(period, **limits)
    scope = dict(
        owner_id=period.owner_id, warehouse_id=period.warehouse_id, date_from=DAY, date_to=DAY
    )
    preview = reprice_unpriced_events(**scope, dry_run=True)
    assert not BillingAccrual.objects.exists()
    result = reprice_unpriced_events(**scope, dry_run=False)
    assert result["repriced"] == 1 and result["no_charge"] == 1
    assert preview == result
    assert accrue(period) == (0, 0)
    settle(period, "10.60")


@pytest.mark.parametrize("bundle", [True, False])
def test_explicit_zero_daily_cap_and_restoration_do_not_reuse_a_void_version(period, bundle):
    limits = (
        dict(bundle_key="REVERT", bundle_scope=BundleScope.PER_DAY, bundle_price=D(15))
        if bundle
        else dict(cap_mode=CapMode.PER_DAY, cap_amount=D(15))
    )
    rule = rule_for(period, **limits)
    post_task(period)
    assert accrue(period) == (1, 1)
    original = BillingAccrual.objects.get()
    field = "bundle_price" if bundle else "cap_amount"
    setattr(rule, field, D(0))
    rule.save()
    assert accrue(period) == (0, 0)
    assert BillingEvent.objects.get().pricing_status == PricingStatus.NO_CHARGE
    original.refresh_from_db()
    assert original.status == AccrualStatus.VOID
    setattr(rule, field, D(15))
    rule.save()
    assert accrue(period) == (0, 1)
    assert accrue(period) == (0, 0)
    assert BillingAccrual.objects.get(status=AccrualStatus.OPEN).pk != original.pk
    settle(period, "10.60")


@pytest.mark.parametrize("bundle", [True, False])
def test_zero_period_cap_preview_lock_and_unlock_agree(period, bundle):
    limits = (
        dict(bundle_key="WAIVE", bundle_scope=BundleScope.PER_PERIOD, bundle_price=D(0))
        if bundle
        else dict(cap_mode=CapMode.PER_PERIOD, cap_amount=D(0))
    )
    rule_for(period, **limits)
    post_task(period)
    accrue(period)
    args = (period.owner_id, period.warehouse_id, period.label, DAY, DAY)
    preview = preview_lock_period(*args)
    locked = lock_period(*args)
    current = BillingAccrual.objects.get()
    assert current.amount == preview["adjusted_subtotal"] == 0
    assert current.tax_amount == preview["adjusted_tax_total"] == 0
    assert current.pre_adjustment_amount == 10
    assert reconcile_billing_accuracy(period_id=period.pk)["ok"]
    unlock_period(locked, reason="核对零封顶回退")
    current.refresh_from_db()
    assert current.amount == 10 and current.tax_amount == D(".60")
    assert accrue(period) == (0, 0)


def test_overlapping_task_and_daily_parcel_totals_block_close(period):
    rule_for(period, PARCEL)
    task, _ = post_task(period)
    assert accrue(period, PARCEL) == (1, 1)
    duplicate = BillingEvent.objects.get()
    duplicate.pk = None
    duplicate.event_fp = _common._event_fp(task.pk, None, ChargeType.PACK, PARCEL, DAY, 1)
    duplicate.save()
    charge = BillingAccrual.objects.get()
    charge.pk = None
    charge.event = duplicate
    charge.acc_fingerprint = "legacy-task-and-day"
    charge.save()
    args = (period.owner_id, period.warehouse_id, period.label, DAY, DAY)
    with pytest.raises(BillingCloseBlocked):
        preview_lock_period(*args)
    with pytest.raises(BillingCloseBlocked):
        lock_period(*args)
    assert not reconcile_billing_accuracy(period_id=period.pk)["ok"]
    with pytest.raises(ValueError, match="按任务和按日"):
        accrue(period, PARCEL)


def test_pending_posting_with_existing_charge_must_be_recalculated_from_journal(period):
    rule = rule_for(period, CalcMethod.PER_LINE)
    rule.charge_type = ChargeType.REVIEW
    rule.save()
    task, journal = post_task(period)
    assert accrue_for_posting(task, journal) == (1, 1)
    current = BillingAccrual.objects.get()
    BillingEvent.objects.update(pricing_status=PricingStatus.UNPRICED)
    result = reprice_unpriced_events(
        owner_id=period.owner_id,
        warehouse_id=period.warehouse_id,
        date_from=DAY,
        date_to=DAY,
        dry_run=False,
    )
    assert result["repriced"] == 0
    assert result["errors"] == [
        {"event": current.event_id, "code": "POSTING_RECALCULATION_REQUIRED"}
    ]
    assert accrue_for_posting(task, journal) == (0, 0)
    assert BillingAccrual.objects.get() == current
    settle(period, "10.60")
