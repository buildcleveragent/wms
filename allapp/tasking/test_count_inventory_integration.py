"""Exercise actual stock-changing services while a count scope is frozen."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db.models import F
from django.utils import timezone

from allapp.baseinfo.models import Customer
from allapp.core import data_accuracy_cleanup
from allapp.inventory import services as inventory_services
from allapp.inventory.models import InventoryTransaction
from allapp.inventory.sale_eligibility import sale_layers
from allapp.inventory.tracking_cleanup import (
    apply_inventory_tracking_repairs_from_csv,
    collect_inventory_tracking_gap_rows,
    export_inventory_tracking_gap_rows,
)
from allapp.locations.models import Location
from allapp.outbound.models import OutboundOrder, OutboundOrderLine
from allapp.outbound.services import allocate_inventory, unallocate_for_order
from allapp.pos.models import PosPayment, PosRefund, PosReturn, PosSale, PosShift
from allapp.pos.services import create_pos_return, create_pos_sale
from allapp.products.models import Product
from allapp.tasking import counting, relocation
from allapp.tasking.models import CountScopeLock, TaskScanLog, WmsTask, WmsTaskLine
from allapp.tasking.test_count_acceptance import case as count_case_fixture
from allapp.tasking.test_count_acceptance import client, detail, release

pytestmark = pytest.mark.django_db
case = count_case_fixture


def set_sellable_dates(layer):
    today = date.today()
    layer.production_date = today - timedelta(days=1)
    layer.expiry_date = today + timedelta(days=60)
    layer.save(update_fields=["production_date", "expiry_date"])


def stock_posting(case, kind, location=None):
    location = location or case.location
    task = WmsTask.objects.create(
        owner=case.owner,
        warehouse=case.warehouse,
        task_no=f"COUNT-GUARD-{kind}",
        task_type=kind,
        status="COMPLETED",
        review_status="APPROVED",
        posting_status="PENDING",
    )
    line = WmsTaskLine.objects.create(
        task=task,
        product=case.product,
        from_location=location,
        to_location=location,
        qty_plan=1,
        qty_done=1,
        status="COMPLETED",
    )
    scan = TaskScanLog.objects.create(
        owner=case.owner,
        warehouse=case.warehouse,
        task=task,
        task_line=line,
        product=case.product,
        location=location,
        qty_base=Decimal("1"),
        qty_base_delta=Decimal("1"),
        fp=f"count-guard-{kind}",
        scan_snapshot_rev=0,
    )
    return task, scan


@pytest.mark.parametrize("kind", ["RECEIVE", "PICK"])
def test_frozen_count_blocks_real_posting_until_cancelled(case, kind):
    count = release(case)
    task, scan = stock_posting(case, kind)
    with pytest.raises(ValidationError, match="盘点冻结"):
        inventory_services.post_task(task=task, user=case.manager, scans=[scan])
    case.detail.refresh_from_db()
    assert case.detail.onhand_qty == 5
    assert not InventoryTransaction.objects.exists()
    counting.cancel_count_task(count.pk, by_user=case.manager)
    inventory_services.post_task(task=task, user=case.manager, scans=[scan])
    case.detail.refresh_from_db()
    assert case.detail.onhand_qty == (6 if kind == "RECEIVE" else 4)


@pytest.mark.parametrize("kind", ["RECEIVE", "PICK"])
def test_unfrozen_location_accepts_real_stock_writes(case, kind):
    other_location = Location.objects.create(
        warehouse=case.warehouse,
        subwarehouse=case.subwarehouse,
        code="COUNTSW-01-01-02",
        name="范围外库位",
    )
    other = detail(case, location=other_location, qty="5", batch="")
    release(case, scope="LOC", location_id=case.location.pk)
    task, scan = stock_posting(case, kind, other_location)
    inventory_services.post_task(task=task, user=case.manager, scans=[scan])
    other.refresh_from_db()
    case.detail.refresh_from_db()
    assert other.onhand_qty == (6 if kind == "RECEIVE" else 4)
    assert case.detail.onhand_qty == 5


def test_frozen_count_blocks_outbound_reservation_without_partial_allocation(case):
    set_sellable_dates(case.detail)
    count = release(case)
    customer = Customer.objects.create(
        owner=case.owner, code="CNT-CUST", name="测试客户", salesperson=case.manager
    )
    order = OutboundOrder.objects.create(
        owner=case.owner, warehouse=case.warehouse, customer=customer, order_no="CNT-ORDER"
    )
    OutboundOrderLine.objects.create(order=order, product=case.product, base_qty=1, base_price=1)
    with pytest.raises(ValidationError, match="盘点冻结"):
        allocate_inventory(order, by_user=case.manager, allow_backorder=False)
    case.detail.refresh_from_db()
    assert case.detail.allocated_qty == 0
    assert case.detail.onhand_qty == 5
    counting.cancel_count_task(count.pk, by_user=case.manager)
    allocate_inventory(order, by_user=case.manager, allow_backorder=False)
    case.detail.refresh_from_db()
    assert case.detail.allocated_qty == 1


@pytest.mark.parametrize("operation", ["release", "void"])
def test_existing_count_lock_protects_cancellation_of_previous_stock_holds(case, operation):
    set_sellable_dates(case.detail)
    if operation == "release":
        customer = Customer.objects.create(
            owner=case.owner, code="CNT-OLD", name="测试客户", salesperson=case.manager
        )
        order = OutboundOrder.objects.create(
            owner=case.owner, warehouse=case.warehouse, customer=customer, order_no="CNT-OLD"
        )
        OutboundOrderLine.objects.create(
            order=order, product=case.product, base_qty=1, base_price=1
        )
        allocate_inventory(order, by_user=case.manager, allow_backorder=False)
    else:
        target = Location.objects.create(
            warehouse=case.warehouse,
            subwarehouse=case.subwarehouse,
            code="COUNTSW-01-01-02",
            name="移库目标",
        )
        move = relocation.create_layer_request(
            owner=case.owner,
            warehouse=case.warehouse,
            reason="库存移库",
            by_user=case.manager,
            lines=[
                {"inventory_detail_id": case.detail.pk, "qty": "1", "to_location_id": target.pk}
            ],
        )
        task = relocation.approve_request(move.pk, by_user=case.manager)

    def cancel():
        if operation == "release":
            return unallocate_for_order(order, by_user=case.manager)
        return relocation.void_task(task.pk, by_user=case.manager, note="取消移库")

    # Legacy holds may coexist with a scope lock even when a new count would refuse release.
    count = WmsTask.objects.create(
        owner=case.owner, warehouse=case.warehouse, task_type="COUNT", task_no="CNT-LEGACY"
    )
    CountScopeLock.objects.create(
        root_task=count,
        active_task=count,
        owner=case.owner,
        warehouse=case.warehouse,
        location=case.location,
        product=case.product,
        lock_key="CNT-LEGACY",
        active_key="CNT-LEGACY",
    )
    with pytest.raises(ValidationError, match="盘点冻结"):
        cancel()
    case.detail.refresh_from_db()
    assert case.detail.available_qty == 4
    counting.release_count_locks(count, by_user=case.manager)
    cancel()
    case.detail.refresh_from_db()
    assert case.detail.available_qty == 5


def pos_sale_values(case):
    set_sellable_dates(case.detail)
    case.manager.warehouse = case.warehouse
    case.manager.save(update_fields=["warehouse"])
    PosShift.objects.create(
        shift_no="COUNT-QA-SHIFT",
        warehouse=case.warehouse,
        cashier=case.manager,
        opened_by=case.manager,
        opened_at=timezone.now(),
    )
    return {
        "user": case.manager,
        "items": [{"product_id": case.product.pk, "qty": "1", "price": "1"}],
        "payment": {"method": "CASH", "amount_received": "1"},
        "idempotency_key": "count-qa-pos",
    }


def test_frozen_count_blocks_real_pos_sale_and_releases_after_cancel(case):
    values = pos_sale_values(case)
    count = release(case)
    with pytest.raises(ValidationError, match="盘点冻结"):
        create_pos_sale(**values)
    assert not PosSale.objects.exists()
    assert not InventoryTransaction.objects.exists()
    case.detail.refresh_from_db()
    assert case.detail.onhand_qty == 5 and case.detail.allocated_qty == 0
    counting.cancel_count_task(count.pk, by_user=case.manager)
    create_pos_sale(**values)
    case.detail.refresh_from_db()
    assert case.detail.onhand_qty == 4


@pytest.mark.parametrize("operation", ["return", "void"])
def test_count_freeze_prevents_pos_restock_and_refund_until_release(case, operation):
    create_pos_sale(**pos_sale_values(case))
    sale = PosSale.objects.get()
    count = release(case)
    txs = InventoryTransaction.objects.count()
    api = client(case.manager)
    if operation == "void":
        url = f"/api/pos/sales/{sale.pk}/void/"
        data = {"reason": "撤销销售"}
    else:
        url = "/api/pos/returns/"
        data = {
            "sale_id": sale.pk,
            "reason": "退货",
            "lines": [{"sale_line_id": sale.lines.get().pk, "qty": "1"}],
            "refunds": [{"method": "CASH", "amount": "1"}],
            "idempotency_key": "count-qa-return",
        }

    blocked = api.post(url, data, format="json")
    assert blocked.status_code == 400, blocked.data
    assert "盘点冻结" in str(blocked.data)
    case.detail.refresh_from_db()
    sale.refresh_from_db()
    assert case.detail.onhand_qty == 4
    assert sale.status == PosSale.Status.COMPLETED
    assert sale.payment.status == PosPayment.Status.PAID
    assert not PosReturn.objects.exists()
    assert not PosRefund.objects.exists()
    assert InventoryTransaction.objects.count() == txs
    counting.cancel_count_task(count.pk, by_user=case.manager)
    retried = api.post(url, data, format="json")
    assert retried.status_code == (200 if operation == "void" else 201), retried.data
    case.detail.refresh_from_db()
    assert case.detail.onhand_qty == 5


def test_partial_pos_return_only_checks_layers_being_restored(case):
    second = detail(case, qty="2", batch="SECOND")
    set_sellable_dates(second)
    values = pos_sale_values(case)
    values["items"][0]["qty"] = "6"
    values["payment"]["amount_received"] = "6"
    create_pos_sale(**values)
    sale = PosSale.objects.get()
    count = release(case, scope="SKU", product_id=case.product.pk, batch_no="second")

    def restore(qty):
        return create_pos_return(
            user=case.manager,
            sale_id=sale.pk,
            reason="分批退货",
            lines=[{"sale_line_id": sale.lines.get().pk, "qty": qty}],
            refunds=[{"method": "CASH", "amount": qty}],
            idempotency_key=f"count-partial-return-{qty}",
        )

    restore("5")
    with pytest.raises(ValidationError, match="盘点冻结"):
        restore("1")
    case.detail.refresh_from_db()
    second.refresh_from_db()
    assert (case.detail.onhand_qty, second.onhand_qty) == (5, 1)
    assert PosReturn.objects.count() == PosRefund.objects.count() == 1
    counting.cancel_count_task(count.pk, by_user=case.manager)
    restore("1")
    second.refresh_from_db()
    assert second.onhand_qty == 2
    assert PosReturn.objects.count() == PosRefund.objects.count() == 2


@pytest.mark.parametrize("frozen_side", ["source", "target"])
def test_frozen_count_blocks_relocation_approval_on_either_side(case, frozen_side):
    target = Location.objects.create(
        warehouse=case.warehouse,
        subwarehouse=case.subwarehouse,
        code="COUNTSW-01-01-02",
        name="移库目标",
    )
    if frozen_side == "target":
        detail(case, location=target)
    frozen_location = case.location if frozen_side == "source" else target
    count = release(case, scope="LOC", location_id=frozen_location.pk)
    request = relocation.create_layer_request(
        owner=case.owner,
        warehouse=case.warehouse,
        lines=[{"inventory_detail_id": case.detail.pk, "qty": "1", "to_location_id": target.pk}],
        reason="count acceptance",
        by_user=case.manager,
    )
    with pytest.raises(ValidationError, match="盘点冻结"):
        relocation.approve_request(request.pk, by_user=case.manager)
    case.detail.refresh_from_db()
    assert case.detail.locked_qty == 0
    counting.cancel_count_task(count.pk, by_user=case.manager)
    task = relocation.approve_request(request.pk, by_user=case.manager)
    assert task.status == "RELEASED"


def test_nonoverlapping_batch_is_not_frozen(case):
    detail(case, batch="COUNTED")
    release(case, scope="SKU", product_id=case.product.pk, batch_no="COUNTED")
    counting.assert_inventory_not_count_locked(
        owner_id=case.owner.pk,
        warehouse_id=case.warehouse.pk,
        location_id=case.location.pk,
        product_id=case.product.pk,
        batch_no="UNRELATED",
    )
    with pytest.raises(ValidationError, match="盘点冻结"):
        counting.assert_inventory_not_count_locked(
            owner_id=case.owner.pk,
            warehouse_id=case.warehouse.pk,
            location_id=case.location.pk,
            product_id=case.product.pk,
            batch_no="COUNTED",
        )


def test_counted_lot_does_not_hide_or_block_unbatched_stock_of_same_sku(case):
    values = pos_sale_values(case)
    earlier = detail(case, batch="COUNTED", expiry=date.today() + timedelta(days=3))
    earlier.production_date = date.today() - timedelta(days=1)
    earlier.save()
    count = release(case, scope="SKU", product_id=case.product.pk, batch_no=" counted ")
    available = sale_layers().filter(product=case.product).values_list("pk", flat=True)
    assert list(available) == [case.detail.pk]
    create_pos_sale(**values)
    case.detail.refresh_from_db()
    earlier.refresh_from_db()
    assert (case.detail.onhand_qty, earlier.onhand_qty) == (4, 2)
    assert InventoryTransaction.objects.get(tx_type="ISSUE").batch_no == ""
    counting.cancel_count_task(count.pk, by_user=case.manager)
    assert set(available.all()) == {case.detail.pk, earlier.pk}


@pytest.mark.parametrize("single_product", [True, False])
def test_location_count_keeps_the_batch_and_optional_product_filters(case, single_product):
    set_sellable_dates(case.detail)
    product = Product.objects.create(
        owner=case.owner, code="CNT-SIBLING", name="同批号其他商品", base_uom=case.uom
    )
    counted = detail(case, batch="TRACE")
    sibling = detail(case, product=product, batch="TRACE")
    for layer in (counted, sibling):
        set_sellable_dates(layer)
    count = release(
        case,
        scope="LOC",
        location_id=case.location.pk,
        batch_no=" trace ",
        product_id=case.product.pk if single_product else None,
    )
    frozen = {counted.pk} if single_product else {counted.pk, sibling.pk}
    assert set(count.lines.values_list("src_id", flat=True)) == frozen
    assert set(sale_layers().filter(owner=case.owner).values_list("pk", flat=True)) == (
        {case.detail.pk, counted.pk, sibling.pk} - frozen
    )
    for layer in (case.detail, counted, sibling):
        key = counting.CountStockKey.from_detail(layer)
        if layer.pk in frozen:
            with pytest.raises(counting.CountScopeFrozen):
                counting.assert_inventory_scopes_not_count_locked([key])
        else:
            counting.assert_inventory_scopes_not_count_locked([key])


def test_lot_count_allows_other_reserved_lot_but_rejects_its_own_or_unknown_source(case):
    case.detail.batch_no = "RESERVED"
    case.detail.save()
    set_sellable_dates(case.detail)
    customer = Customer.objects.create(
        owner=case.owner, code="CNT-RES", name="预留客户", salesperson=case.manager
    )
    order = OutboundOrder.objects.create(
        owner=case.owner, warehouse=case.warehouse, customer=customer, order_no="CNT-RES"
    )
    OutboundOrderLine.objects.create(order=order, product=case.product, base_qty=1, base_price=1)
    allocate_inventory(order, by_user=case.manager, allow_backorder=False)
    detail(case, batch="OTHER")
    count = release(case, scope="SKU", product_id=case.product.pk, batch_no="OTHER")
    counting.cancel_count_task(count.pk, by_user=case.manager)
    with pytest.raises(ValidationError, match="在途任务"):
        release(case, scope="SKU", product_id=case.product.pk, batch_no="RESERVED")
    WmsTaskLine.objects.filter(task__task_type="PICK").update(plan_meta={})
    with pytest.raises(ValidationError, match="在途任务"):
        release(case, scope="SKU", product_id=case.product.pk, batch_no="OTHER")


def test_tracking_repair_checks_existing_and_proposed_lot(case, tmp_path):
    counted = detail(case, batch="COUNTED")
    assert collect_inventory_tracking_gap_rows(owner_id=case.owner.pk) == []
    # Only a configured product needs the missing dates repaired.
    case.product.expiry_control = True
    case.product.shelf_life_days = 365
    case.product.save(update_fields=["expiry_control", "shelf_life_days"])
    count = release(case, scope="SKU", product_id=case.product.pk, batch_no="COUNTED")
    template = tmp_path / "repair.csv"
    by_id = {row["id"]: row for row in collect_inventory_tracking_gap_rows(owner_id=case.owner.pk)}
    assert set(by_id) == {case.detail.pk, counted.pk}
    for layer, proposed in [(counted, "OUTSIDE"), (case.detail, "counted")]:
        row = dict(
            by_id[layer.pk],
            new_batch_no=proposed,
            new_production_date="2026-10-10",
            new_expiry_date="2027-10-10",
        )
        export_inventory_tracking_gap_rows([row], template)
        with pytest.raises(counting.CountScopeFrozen, match="盘点冻结"):
            apply_inventory_tracking_repairs_from_csv(template)
        layer.refresh_from_db()
        assert layer.expiry_date is None
    counting.cancel_count_task(count.pk, by_user=case.manager)
    assert apply_inventory_tracking_repairs_from_csv(template)["updated"] == 1
    case.detail.refresh_from_db()
    assert case.detail.batch_no == "COUNTED"


def test_available_quantity_repair_skips_only_the_frozen_lot(case, monkeypatch):
    detail(case, batch="COUNTED")
    release(case, scope="SKU", product_id=case.product.pk, batch_no="COUNTED")
    # Simulate a discrepancy in the discovery query without disabling MySQL's CHECK.
    expressions = iter([F("available_qty") + 1, data_accuracy_cleanup._available_qty_expression()])
    monkeypatch.setattr(
        data_accuracy_cleanup, "_available_qty_expression", lambda: next(expressions)
    )
    result = data_accuracy_cleanup.repair_inventory_detail_available_quantities(
        owner_id=case.owner.pk
    )
    assert result == {"processed": 2, "updated": 1, "frozen": 1}


def test_batch_check_matches_exact_scope_across_chunks(case, django_assert_max_num_queries):
    counted = detail(case, batch="COUNTED")
    release(
        case,
        scope="SKU",
        location_id=case.location.pk,
        product_id=case.product.pk,
        batch_no="COUNTED",
    )
    key = counting.CountStockKey.from_detail(counted)
    # Each row is outside the count, even though all frozen values occur somewhere in the set.
    allowed = [
        key._replace(location_id=key.location_id + 1),
        key._replace(owner_id=key.owner_id + 1),
        key._replace(warehouse_id=key.warehouse_id + 1),
        key._replace(product_id=key.product_id + 1),
        *(key._replace(batch_no=f"OTHER-{n}") for n in range(100)),
    ]
    with django_assert_max_num_queries(2):
        counting.assert_inventory_scopes_not_count_locked(allowed * 3)
    with pytest.raises(counting.CountScopeFrozen, match="盘点冻结"):
        counting.assert_inventory_scopes_not_count_locked(
            [*allowed, key._replace(batch_no=" counted ")]
        )


@pytest.mark.parametrize("operation", ["sale", "relocation"])
def test_other_product_can_sell_or_relocate_while_count_remains_frozen(case, operation):
    product = Product.objects.create(
        owner=case.owner, code="COUNT-OUTSIDE", name="范围外商品", base_uom=case.uom, price=1
    )
    outside = detail(case, product=product, qty="5", batch="")
    count = release(case, scope="SKU", product_id=case.product.pk)
    if operation == "sale":
        set_sellable_dates(outside)
        case.manager.warehouse = case.warehouse
        case.manager.save(update_fields=["warehouse"])
        PosShift.objects.create(
            shift_no="COUNT-OUTSIDE-SHIFT",
            warehouse=case.warehouse,
            cashier=case.manager,
            opened_by=case.manager,
            opened_at=timezone.now(),
        )
        create_pos_sale(
            user=case.manager,
            items=[{"product_id": product.pk, "qty": "1", "price": "1"}],
            payment={"method": "CASH", "amount_received": "1"},
            idempotency_key="count-outside-sale",
        )
        outside.refresh_from_db()
        assert outside.onhand_qty == 4
        assert InventoryTransaction.objects.filter(product=product).count() == 1
    else:
        target = Location.objects.create(
            warehouse=case.warehouse,
            subwarehouse=case.subwarehouse,
            code="COUNTSW-01-01-02",
            name="范围外移库目标",
        )
        request = relocation.create_layer_request(
            owner=case.owner,
            warehouse=case.warehouse,
            lines=[{"inventory_detail_id": outside.pk, "qty": "1", "to_location_id": target.pk}],
            reason="count outside-scope acceptance",
            by_user=case.manager,
        )
        task = relocation.approve_request(request.pk, by_user=case.manager)
        assert task.status == "RELEASED"
        outside.refresh_from_db()
        assert outside.locked_qty == 1
    case.detail.refresh_from_db()
    assert case.detail.onhand_qty == 5
    assert count.count_scope_locks.filter(released_at__isnull=True).exists()
