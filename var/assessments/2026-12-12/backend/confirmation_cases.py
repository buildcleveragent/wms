"""Independent controls for contract corrections and putaway scope on a reused test DB."""

from decimal import Decimal

import pytest
from assessment_cases import note, reconcile
from assessment_cases import verify_environment as verify_test_target
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.utils import timezone

from allapp.billing import tests as billing
from allapp.billing.enums import CalcMethod, ChargeType, MetricType
from allapp.billing.models import (
    Bill,
    BillingMetricDaily,
    BillingPeriod,
    BillingRule,
    BillingServiceContract,
)
from allapp.inbound import test_arrivals as arrivals
from allapp.inventory.models import InventoryDetail, InventoryTransaction
from allapp.tasking import counting
from allapp.test_business_flows import build_close_readiness

pytestmark = pytest.mark.django_db
verify_environment = verify_test_target


@pytest.mark.parametrize("series", ["33", "23", "32", "30", "232"])
def test_active_contract(series):
    f = billing.BillingApiTests()
    f.setUp()
    f.user.user_permissions.add(Permission.objects.get(codename="change_billingmetricdaily"))
    day = timezone.now().date()
    scope = {"owner": f.owner, "warehouse": f.warehouse}
    pricing = dict(**scope, charge_type=ChargeType.STORAGE, calc_method=CalcMethod.PER_CBM_DAY)
    contract = BillingServiceContract.objects.create(
        **pricing, source_type="DAILY_METRIC", effective_from=day
    )
    BillingRule.objects.create(**pricing, unit_price=Decimal("2"))
    period = BillingPeriod.objects.create(**scope, label="contract", start_date=day, end_date=day)
    base = f"/api/billing/periods/{period.pk}/"

    def readiness():
        return build_close_readiness(
            owner_id=f.owner.pk, warehouse_id=f.warehouse.pk, start_date=day, end_date=day
        )

    missing = readiness()
    assert missing["by_code"].get("BILLING_CONTRACT_METRIC_EVENT_MISSING") == 1
    metric = BillingMetricDaily.objects.create(
        **scope,
        service_date=day,
        metric_type=MetricType.CBM,
        value=Decimal(series[0]),
        source="manual",
    )
    for i, value in enumerate(series):
        if i:
            edited = f.client.patch(
                f"/api/billing/metrics/{metric.pk}/", {"value": value}, format="json"
            )
            assert edited.status_code == 200
        response = f.client.post(base + "accrue-storage/")
        assert response.status_code == 200
    metric.refresh_from_db()
    assert metric.value == Decimal(series[-1])
    ready = readiness()
    assert f.client.post(base + "lock/").status_code == 200
    response = f.client.post(
        base + "invoice/",
        {"invoice_no": "SYNTHETIC-REVISED", "due_date": day.isoformat()},
        format="json",
    )
    assert response.status_code == 201
    invoice = Bill.objects.get(period=period)
    check = reconcile(f.owner, "--period", str(period.pk), "--warehouse", str(f.warehouse.pk))
    expected = metric.value * 2
    note(
        "contract-" + series,
        dict(
            source=contract.source_type,
            input_cbm=list(map(int, series)),
            before_metric=missing["by_code"],
            after_accrual=ready["by_code"],
            ready=ready["ready"],
            final_cbm=metric.value,
            unit_price=2,
            lines=list(invoice.lines.order_by("pk").values("quantity", "amount")),
            expected=expected,
            invoiced=invoice.total,
            difference=invoice.total - expected,
            audit_issues=check["issue_count"],
        ),
    )
    assert invoice.total == expected


@pytest.mark.parametrize("at_source", [True, False])
def test_putaway_count_boundary(at_source):
    f = arrivals.ArrivalTests()
    f.setUpTestData()
    f.setUp()
    obj = f.receive(f.ready("5"), "5", "0", "0")
    location = f.location if at_source else f.location2
    if not at_source:
        InventoryDetail.objects.create(
            owner=f.owner,
            warehouse=f.warehouse,
            product=f.product,
            location=location,
            batch_no="LOT-A",
            onhand_qty=5,
        )
    stock = InventoryDetail.objects.filter(product=f.product, location=location)
    before = stock.aggregate(x=Sum("onhand_qty"))["x"]
    scope = dict(owner_id=f.owner.pk, warehouse_id=f.warehouse.pk, location_id=location.pk)
    try:
        task = counting.create_count_task(created_by=f.wh, scope="LOC", **scope)[0]
        counting.release_count_task(task.pk, by_user=f.wh)
    except ValidationError as exc:
        assert "在途任务" in str(exc)
        note(
            f"putaway-source-{at_source}",
            dict(count_blocked=True, reason="pending task", before=before),
        )
        return
    with pytest.raises(ValidationError, match="盘点冻结"):
        counting.assert_inventory_not_count_locked(
            **scope, product_id=f.product.pk, batch_no="LOT-A"
        )
    result = f.putaway(obj)
    after = stock.aggregate(x=Sum("onhand_qty"))["x"]
    note(
        f"putaway-source-{at_source}",
        dict(
            count_blocked=False,
            at_source=at_source,
            before=before,
            after=after,
            lock_active=task.count_scope_locks.filter(released_at__isnull=True).exists(),
            closed=result["is_closed"],
            posting_error=bool(result["batches"][0]["posting_error"]),
            transactions=list(
                InventoryTransaction.objects.order_by("pk").values_list("tx_type", "qty_delta")
            ),
        ),
    )
    assert before == after


def test_pos_half_unit():
    from allapp.pos import tests as pos

    f = pos.PosApiTests()
    f.setUp()
    pos.Product.objects.filter(pk=f.product.pk).update(
        price="1.23", min_price=None, max_discount=None
    )
    stock = InventoryDetail.objects.get(product=f.product)
    before = stock.onhand_qty
    response = f.client.post(
        "/api/pos/checkout/",
        {
            "items": [{"product_id": f.product.pk, "qty": "0.500", "price": "1.2300"}],
            "payment": f.payment("0.62"),
        },
        format="json",
    )
    stock.refresh_from_db()
    sale = pos.PosSale.objects.first()
    note(
        "pos-half",
        dict(
            unit_price="1.23",
            qty="0.500",
            status=response.status_code,
            total=sale.total_amount if sale else None,
            stock_delta=stock.onhand_qty - before,
        ),
    )
    assert response.status_code == 201 and sale.total_amount == Decimal("0.62")
    assert before - stock.onhand_qty == Decimal("0.5")
