"""The posted receipt and its putaway are independent billable operations."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from threading import Barrier
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections
from django.utils import timezone

from allapp.billing import services
from allapp.billing.enums import CalcMethod, ChargeType, PeriodStatus, PricingStatus
from allapp.billing.models import (
    BillingAccrual,
    BillingEvent,
    BillingPeriod,
    BillingRule,
    BillingServiceContract,
)
from allapp.billing.services.integrity import build_close_readiness
from allapp.inbound import test_arrivals
from allapp.inbound.arrival_posting import post_batch
from allapp.inventory.models import InventoryTransaction, PostingJournal
from allapp.tasking.models import TaskScanLog, WmsTask


@pytest.fixture
def batch(db):
    f = test_arrivals.ArrivalTests()
    f.setUpTestData()
    f.setUp()
    f.day = timezone.now().date()
    f.period_range = dict(
        owner_id=f.owner.pk, warehouse_id=f.warehouse.pk, start_date=f.day, end_date=f.day
    )
    for kind, price in [(ChargeType.RECEIVE, "1.20"), (ChargeType.PUTAWAY, "0.80")]:
        scope = dict(
            owner=f.owner,
            warehouse=f.warehouse,
            charge_type=kind,
            calc_method=CalcMethod.PER_QTY_ABSDEL,
        )
        BillingServiceContract.objects.create(**scope, effective_from=f.day)
        BillingRule.objects.create(**scope, unit_price=Decimal(price))
    return f


def test_batch_receipt_to_invoice_with_mixed_quality_and_replays(batch):
    f = batch
    obj = f.receive(f.ready("6"), "3", "2", "1")
    received = BillingEvent.objects.get()
    assert (received.charge_type, received.quantity) == ("RECEIVE", 5)
    obj = f.record_putaway(obj)
    assert BillingEvent.objects.count() == 1
    obj = f.batch(obj, "putaway-approve", f.wh)
    assert obj["is_closed"]
    assert InventoryTransaction.objects.count() == 5
    assert not TaskScanLog.objects.exists()
    for putaway in (False, True):
        assert post_batch(f.wh, obj["batches"][0]["id"], putaway=putaway)
    for event in BillingEvent.objects.select_related("task", "posting_journal"):
        task, journal = event.task, event.posting_journal
        assert (event.owner_id, event.warehouse_id) == (f.owner.pk, f.warehouse.pk)
        assert event.service_date == task.posted_at.date() == f.day
        assert event.pricing_status == PricingStatus.ACCRUED
        assert event.charge_type == task.task_type
        assert (journal.src_id, journal.status) == (task.pk, "POSTED")
        assert services.accrue_for_posting(task, journal) == (0, 0)
    assert BillingEvent.objects.count() == 2
    assert list(
        BillingAccrual.objects.order_by("charge_type").values_list(
            "charge_type", "quantity", "amount"
        )
    ) == [("PUTAWAY", 5, 4), ("RECEIVE", 5, 6)]
    assert build_close_readiness(**f.period_range)["ready"]
    period = services.lock_period(**f.period_range, label="arrival")
    bill = services.generate_invoice_for_period(
        period, invoice_no="BATCH-INV", issue_date=f.day, due_date=f.day
    )
    assert bill.total == 10
    assert bill.lines.count() == 2


def test_optional_missing_lot_does_not_block_receipt_putaway_or_period_close(batch):
    f = batch
    f.product.batch_control = True
    f.product.save()
    received = f.receive(
        f.ready("3"), "3", "0", "0", lot_no="", mfg_date="2026-01-01", exp_date="2030-01-01"
    )
    f.putaway(received)
    assert not InventoryTransaction.objects.filter(product=f.product).exclude(batch_no="").exists()
    assert build_close_readiness(**f.period_range)["ready"]
    period = services.lock_period(**f.period_range, label="optional-lot")
    bill = services.generate_invoice_for_period(
        period, invoice_no="OPTIONAL-INV", issue_date=f.day, due_date=f.day
    )
    assert bill.total == Decimal("6.00")
    assert bill.lines.count() == 2


def test_rejected_and_rolled_back_batches_leave_no_fees(batch):
    f = batch
    assert f.receive(f.ready("1"), "0", "0", "1")["batches"][0]["stage"] == "NO_STOCK"
    assert not BillingEvent.objects.exists()
    obj = f.ready("2")
    obj = f.batch(
        obj,
        "batch-edit",
        lines=[
            {
                "order_line_id": obj["lines"][0]["id"],
                "location_id": f.location.pk,
                "qty_ok": "2",
            }
        ],
    )
    obj = f.batch(obj, "batch-submit")
    with patch("allapp.inbound.arrival_posting.update_completion", side_effect=ValueError):
        obj = f.batch(obj, "batch-approve", f.wh)
    assert obj["batches"][0]["posting_error"]
    assert not BillingEvent.objects.exists()
    assert not BillingAccrual.objects.exists()
    assert not InventoryTransaction.objects.exists()
    obj = f.batch(obj, "retry-posting", f.wh)
    assert BillingAccrual.objects.get().quantity == 2
    assert build_close_readiness(**f.period_range)["ready"]


def test_unpriced_arrival_can_be_repriced_without_touching_inventory(batch):
    f = batch
    rule = BillingRule.objects.get(charge_type=ChargeType.RECEIVE)
    rule.active = False
    rule.save()
    f.receive(f.ready("1"), "1", "0", "0")
    assert BillingEvent.objects.get().pricing_status == PricingStatus.UNPRICED
    assert not BillingAccrual.objects.exists()
    assert build_close_readiness(**f.period_range)["by_code"] == {
        "BILLING_EVENT_PRICING_INCOMPLETE": 1
    }
    rule.active = True
    rule.save()
    services.reprice_unpriced_events(
        owner_id=f.owner.pk,
        warehouse_id=f.warehouse.pk,
        date_from=f.day,
        date_to=f.day,
        dry_run=False,
    )
    assert BillingAccrual.objects.get().amount == Decimal("1.20")
    assert build_close_readiness(**f.period_range)["ready"]
    assert InventoryTransaction.objects.count() == 1


def test_billing_failure_is_retryable_without_reposting_stock(batch):
    f = batch
    with patch("allapp.billing.services.accrual._mark_priced", side_effect=RuntimeError):
        obj = f.putaway(f.receive(f.ready("5"), "5", "0", "0"))
    assert obj["is_closed"]
    assert PostingJournal.objects.filter(message__contains="BILLING_FAILED").count() == 2
    assert build_close_readiness(**f.period_range)["by_code"] == {
        "BILLING_CONTRACT_EVENT_MISSING": 2
    }
    assert not BillingEvent.objects.exists()
    call_command("billing_retry_failed", stdout=StringIO())
    call_command("billing_retry_failed", stdout=StringIO())
    assert not PostingJournal.objects.filter(message__contains="BILLING_FAILED").exists()
    assert BillingAccrual.objects.count() == 2
    assert build_close_readiness(**f.period_range)["ready"]
    assert InventoryTransaction.objects.count() == 3


def backfill(f, *args, owner=None, warehouse=None, day=None):
    stream = StringIO()
    call_command(
        "billing_backfill_arrivals",
        "--owner",
        str(owner or f.owner.pk),
        "--warehouse",
        str(warehouse or f.warehouse.pk),
        "--date-from",
        str(day or f.day),
        "--date-to",
        str(day or f.day),
        *args,
        stdout=stream,
    )
    return stream.getvalue()


def test_historical_backfill_is_scoped_previewed_and_idempotent(batch):
    f = batch
    with patch("allapp.billing.services.accrue_for_posting"):
        obj = f.putaway(f.receive(f.ready("5"), "5", "0", "0"))
    assert obj["is_closed"]
    assert not BillingEvent.objects.exists()
    assert "missing=2" in backfill(f)
    assert not BillingEvent.objects.exists()
    assert "events=2" in backfill(f, "--apply")
    assert "missing=0" in backfill(f, "--apply")
    assert BillingAccrual.objects.count() == 2
    assert build_close_readiness(**f.period_range)["ready"]
    assert InventoryTransaction.objects.count() == 3


def test_backfill_only_prices_matching_scope_and_effective_service_contracts(batch):
    f = batch
    with patch("allapp.billing.services.accrue_for_posting"):
        f.putaway(f.receive(f.ready("5"), "5", "0", "0"))
    assert "missing=0" in backfill(f, owner=f.owner.pk + 1)
    assert "missing=0" in backfill(f, warehouse=f.warehouse.pk + 1)
    assert "missing=0" in backfill(f, day=f.day + timedelta(days=1))
    contract = BillingServiceContract.objects.get(charge_type=ChargeType.PUTAWAY)
    contract.effective_from = f.day + timedelta(days=1)
    contract.save()
    assert "missing=1 events=1 accruals=1" in backfill(f, "--apply")
    assert BillingEvent.objects.get().charge_type == ChargeType.RECEIVE
    assert build_close_readiness(**f.period_range)["ready"]
    assert InventoryTransaction.objects.count() == 3


@pytest.mark.parametrize("blocker", ["closed", "invoiced", "invalid_ledger"])
def test_backfill_refuses_settled_or_inconsistent_history(batch, blocker):
    f = batch
    with patch("allapp.billing.services.accrue_for_posting"):
        f.putaway(f.receive(f.ready("5"), "5", "0", "0"))
    if blocker == "invalid_ledger":
        InventoryTransaction.objects.filter(tx_type="MOVE_IN").update(qty_delta=4)
    else:
        BillingPeriod.objects.create(
            **f.period_range,
            label="settled",
            status=PeriodStatus.CLOSED if blocker == "closed" else PeriodStatus.INVOICED,
        )
    with pytest.raises(CommandError):
        backfill(f, "--apply")
    assert not BillingEvent.objects.exists()
    assert not BillingAccrual.objects.exists()
    assert WmsTask.objects.filter(posting_status="POSTED").count() == 2


def test_two_deliveries_on_one_order_are_priced_independently(batch):
    f = batch
    first = f.putaway(f.receive(f.ready()))
    assert not first["is_closed"]
    later = f.batch(f.act(first, "batch-create", f.wh), "claim")
    complete = f.putaway(f.receive(later, "5", "0", "0"))
    assert complete["is_closed"]
    assert BillingEvent.objects.values("task_id").distinct().count() == 4
    for kind in (ChargeType.RECEIVE, ChargeType.PUTAWAY):
        assert list(
            BillingAccrual.objects.filter(charge_type=kind)
            .order_by("quantity")
            .values_list("quantity", flat=True)
        ) == [4, 5]
    # The first delivery included one reject, so only nine of the ten units are billable.
    assert sum(BillingAccrual.objects.values_list("amount", flat=True)) == Decimal("18.00")
    assert build_close_readiness(**f.period_range)["ready"]
    assert "missing=0" in backfill(f, "--apply")


def test_backfill_checks_receipt_line_link_before_pricing(batch):
    f = batch
    with patch("allapp.billing.services.accrue_for_posting"):
        f.receive(f.ready("2"), "2", "0", "0")
    InventoryTransaction.objects.filter(tx_type="RECEIVE").update(src_line_id=999999)
    with pytest.raises(CommandError):
        backfill(f, "--apply")
    assert not BillingEvent.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_two_simultaneous_backfills_never_duplicate_fees(batch):
    f = batch
    with patch("allapp.billing.services.accrue_for_posting"):
        f.putaway(f.receive(f.ready("5"), "5", "0", "0"))
    barrier = Barrier(2)

    def apply(_):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return backfill(f, "--apply")
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(apply, range(2)))
    assert sum("events=2 accruals=2" in log for log in results) == 1
    assert sum("missing=0" in log for log in results) == 1
    assert BillingEvent.objects.count() == 2
    assert BillingAccrual.objects.count() == 2
    assert build_close_readiness(**f.period_range)["ready"]
    assert InventoryTransaction.objects.count() == 3
