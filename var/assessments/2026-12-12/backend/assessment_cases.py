"""Synthetic audit cases. Run explicitly via pytest --reuse-db from /wms.

Outputs are sidecars to a fresh WMS_TEST_MANIFEST, never business data.
"""

import json
import os
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.db.models import Sum
from django.utils import timezone

from allapp import test_business_flows as flows
from allapp.billing import tests as billing
from allapp.billing.enums import CalcMethod, ChargeType, MetricType
from allapp.billing.models import (
    Bill,
    BillingAccrual,
    BillingEvent,
    BillingMetricDaily,
    BillingPeriod,
    BillingRule,
)
from allapp.core import tests as accuracy
from allapp.inventory.models import InventoryDetail, InventorySummary, InventoryTransaction
from allapp.locations.models import Warehouse
from allapp.outbound import test_pda_returns as physical
from allapp.salesapp import tests as mall
from allapp.tasking import test_count_history as history
from allapp.tasking.models import TaskScanLog, WmsTask
from wmsmaster.test_database import validate_test_process

pytestmark = pytest.mark.django_db
case = history.case
env = physical.env


@pytest.fixture(autouse=True)
def verify_environment(db):
    validate_test_process(connection.settings_dict)
    with connection.cursor() as cur:
        cur.execute("SELECT DATABASE(), VERSION()")
        name, version = cur.fetchone()
        assert name == "wms_db_test" and version.startswith("8.")


def note(label, data):
    target = Path(os.environ["WMS_TEST_MANIFEST"]).with_suffix(f".{label}.json")
    with target.open("x") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, default=str)
        stream.write("\n")


def reconcile(owner, *args):
    stream = StringIO()
    call_command(
        "reconcile_data_accuracy", "--owner", str(owner.pk), *args, "--json", stdout=stream
    )
    return json.loads(stream.getvalue())


def test_receive_to_bill(settings):
    settings.TASKING_BARCODE_RESOLVER = "allapp.test_business_flows.business_flow_barcode_resolver"
    f = flows.BusinessFlowTests()
    f.setUp()
    f.test_flow_12_operational_inventory_to_billing_invoice_chain()
    scope = {"warehouse": f.warehouse, "owner": f.owner}
    tx = list(
        InventoryTransaction.objects.filter(**scope)
        .order_by("id")
        .values_list("tx_type", "qty_delta")
    )
    stock = InventoryDetail.objects.filter(**scope).aggregate(total=Sum("onhand_qty"))["total"]
    summary = InventorySummary.objects.get(owner=f.owner).onhand_qty
    cbm = BillingMetricDaily.objects.get(**scope, metric_type=MetricType.CBM).value
    accrued = BillingAccrual.objects.get(**scope).amount
    bill = Bill.objects.get(**scope)
    billed = sum(bill.lines.values_list("amount", flat=True))
    audit = reconcile(f.owner)
    note(
        "ledger",
        dict(
            transactions=tx,
            onhand=stock,
            owner_total=summary,
            cbm=cbm,
            accrual=accrued,
            bill_lines=billed,
            total=bill.total,
            audit=audit,
        ),
    )
    assert sum(qty for _, qty in tx) == stock == summary == 5
    assert cbm == stock * Decimal("0.25")
    assert cbm * 2 == accrued == billed == bill.total
    assert audit["ok"]


@pytest.mark.parametrize("previous,corrected", [(3, 3), (2, 3), (3, 2)])
def test_correct_one_storage_day(previous, corrected):
    f = billing.BillingApiTests()
    f.setUp()
    f.user.user_permissions.add(Permission.objects.get(codename="change_billingmetricdaily"))
    day = timezone.now().date()
    scope = {"owner": f.owner, "warehouse": f.warehouse}
    period = BillingPeriod.objects.create(**scope, label="audit-day", start_date=day, end_date=day)
    BillingRule.objects.create(
        **scope,
        charge_type=ChargeType.STORAGE,
        calc_method=CalcMethod.PER_CBM_DAY,
        unit_price=Decimal(2),
    )
    metric = BillingMetricDaily.objects.create(
        **scope,
        service_date=day,
        metric_type=MetricType.CBM,
        value=Decimal(previous),
        source="manual",
    )
    base = f"/api/billing/periods/{period.pk}/"
    steps = []

    def check(action, response, expected=200):
        steps.append([action, response.status_code])
        assert response.status_code == expected, (steps, response.data)

    check("first accrual", f.client.post(base + "accrue-storage/"))
    check(
        "update",
        f.client.patch(
            f"/api/billing/metrics/{metric.pk}/", {"value": str(corrected)}, format="json"
        ),
    )
    metric.refresh_from_db()
    assert metric.value == corrected
    check("recalculate", f.client.post(base + "accrue-storage/"))
    check("lock", f.client.post(base + "lock/"))
    check(
        "invoice",
        f.client.post(
            base + "invoice/",
            {"invoice_no": "SYNTHETIC-DAY", "due_date": day.isoformat()},
            format="json",
        ),
        201,
    )
    invoice = Bill.objects.get(period=period)
    audit = reconcile(f.owner, "--period", str(period.pk), "--warehouse", str(f.warehouse.pk))
    expected = metric.value * 2
    result = dict(
        steps=steps,
        previous_cbm=previous,
        final_cbm=metric.value,
        unit_price=2,
        metric_count=BillingMetricDaily.objects.filter(**scope, metric_type="CBM").count(),
        event_quantities=list(
            BillingEvent.objects.filter(metric=metric)
            .order_by("pk")
            .values_list("quantity", flat=True)
        ),
        invoice_lines=list(invoice.lines.order_by("id").values("quantity", "amount")),
        expected=expected,
        actual=invoice.total,
        difference=invoice.total - expected,
        reconciliation_issues=audit["issue_count"],
    )
    note(f"cbm-{previous}-{corrected}", result)
    assert invoice.total == expected, result


def test_other_warehouse_billing_event():
    f = accuracy.DataAccuracyCommandTests()
    f.setUp()
    f.create_consistent_billing()
    other = Warehouse.objects.create(code="OTHER-WH", name="Second warehouse")
    args = ["--period", str(f.period.pk), "--billing-only"]
    baseline = reconcile(f.owner, *args)
    BillingEvent.objects.create(
        owner=f.owner,
        warehouse=other,
        charge_type=ChargeType.RECEIVE,
        service_date=f.period.start_date,
        quantity=1,
        event_fp="other-wh",
    )
    scoped = reconcile(f.owner, *args)
    explicit = reconcile(f.owner, *args, "--warehouse", str(f.warehouse.pk))
    note(
        "scope",
        dict(
            period_warehouse=f.warehouse.pk,
            pending_event_warehouse=other.pk,
            before=baseline["issue_count"],
            after=scoped["issue_count"],
            explicit_warehouse=explicit["issue_count"],
            failures=[r for r in scoped["billing"]["checks"] if not r["ok"]],
        ),
    )
    assert baseline["ok"] and explicit["ok"] and scoped["ok"]


def test_checkout_replay():
    f = mall.SaleMiniApiTests()
    f.setUp()
    key = uuid4().hex
    observations = []
    for request_key in (key, key, uuid4().hex):
        response = f.client.post(
            "/api/sale-mini/orders/",
            f.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY=request_key,
        )
        detail = InventoryDetail.objects.get(product=f.product)
        observations.append(
            [
                response.status_code,
                mall.OutboundOrder.objects.count(),
                int(detail.allocated_qty),
                int(detail.available_qty),
            ]
        )
    note(
        "checkout",
        {"fields": ["status", "orders", "allocated", "available"], "new_replay_new": observations},
    )
    assert observations == [[201, 1, 2, 8], [200, 1, 2, 8], [201, 2, 4, 6]]


@pytest.mark.parametrize("serial_gap", [False, True])
def test_mall_traceability(serial_gap):
    f = mall.SaleMiniApiTests()
    f.setUp()
    # Existing fixture creates one valid serial, then simulates historical missing tracking.
    f.test_saleable_stock_counts_serial_controlled_inventory_without_serial()
    stock = InventoryDetail.objects.get(product__code="MP-SERIAL-GAP")
    if not serial_gap:
        InventoryDetail.objects.filter(pk=stock.pk).update(
            serial_no="AUDIT1", serial_no_norm="AUDIT1"
        )
    payload = f.checkout_payload()
    payload["lines"][0].update(product_id=stock.product_id, qty="1.000")
    response = f.client.post(
        "/api/sale-mini/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=uuid4().hex
    )
    stock.refresh_from_db()
    checks = reconcile(f.owner, "--inventory-only")["inventory"]["checks"]
    serial = next(c for c in checks if c["name"] == "inventory_serial_tracking_integrity")
    note(
        f"serial-gap-{serial_gap}",
        dict(
            missing_serial=serial_gap,
            status=response.status_code,
            reserved=stock.allocated_qty,
            available=stock.available_qty,
            orders=mall.OutboundOrder.objects.count(),
            serial_check=serial,
        ),
    )
    if serial_gap:
        assert stock.allocated_qty == 0 and not mall.OutboundOrder.objects.exists()
    else:
        assert response.status_code == 201 and stock.allocated_qty == 1


def test_conflicting_posting_dates(case):
    now = timezone.now() - timedelta(days=1)
    earlier = now - timedelta(days=1)
    scope = {"owner": case.owner, "warehouse": case.warehouse}
    task = WmsTask.objects.create(
        task_no="COUNT-DATE-CHECK",
        task_type="COUNT",
        status="COMPLETED",
        review_status="APPROVED",
        posting_status="POSTED",
        **scope,
    )
    for i, stamp in enumerate([earlier, now]):
        TaskScanLog.objects.create(
            task=task,
            scan_snapshot_rev=1,
            qty_base=1,
            posted_at=stamp,
            fp=f"synthetic-date-{i}",
            **scope,
        )
    task.refresh_from_db()
    assert task.posted_at is None
    result = history.get(case.manager, {"q": task.task_no})
    days = [
        history.get(case.manager, {"q": task.task_no, "start": s.date(), "end": s.date()})["count"]
        for s in (earlier, now)
    ]
    stamp = result["results"][0]["posted_at"]
    note(
        "count-date",
        dict(
            scan_dates=[earlier, now], stored=task.posted_at, reported=stamp, tasks_on_each_day=days
        ),
    )
    assert stamp is None and days == [0, 0]


@pytest.mark.parametrize("direction", ["confirm", "reverse"])
def test_count_freeze_vs_physical_return(env, direction):
    env.manager = get_user_model().objects.create_superuser(username="count-check")
    row = physical.create(env)
    if direction == "reverse":
        sent = physical.action(env, row)
        assert sent.status_code == 200
        row = sent.data
    env.detail.refresh_from_db()
    before = env.detail.onhand_qty
    task = history.release(env, scope="LOC", location_id=env.location.pk)
    locked = task.count_scope_locks.filter(released_at__isnull=True)
    assert locked.exists()
    with pytest.raises(ValidationError, match="盘点冻结"):
        history.counting.assert_inventory_not_count_locked(
            owner_id=env.owner.pk,
            warehouse_id=env.warehouse.pk,
            location_id=env.location.pk,
            product_id=env.product.pk,
            batch_no=env.detail.batch_no,
        )
    response = physical.action(env, row, name=direction)
    env.detail.refresh_from_db()
    after = env.detail.onhand_qty
    result = dict(
        direction=direction,
        count_book=task.lines.get().countlineextra.qty_book,
        guard_refused_same_layer=True,
        before=before,
        after=after,
        http=response.status_code,
        still_locked=locked.exists(),
        transactions=list(
            InventoryTransaction.objects.filter(src_model="ReturnOrder")
            .order_by("id")
            .values_list("qty_delta", flat=True)
        ),
    )
    note(f"return-{direction}", result)
    assert before == after, result


@pytest.mark.parametrize("kind", ["PACK", "DISPATCH"])
def test_console_outbound_entry(case, kind):
    from django.test import Client

    from allapp.tasking.models import WmsTaskLine

    worker = history.operator(case, "workflow-operator")
    task = WmsTask.objects.create(
        task_no=f"FLOW-{kind}",
        owner=case.owner,
        warehouse=case.warehouse,
        task_type=kind,
        status="RELEASED",
    )
    line = WmsTaskLine.objects.create(
        task=task, product=case.product, qty_plan=1, from_location=case.location, status="RELEASED"
    )
    client = Client(raise_request_exception=False)
    client.force_login(worker)
    base = f"/console/op/tasks/{task.pk}/"
    detail = client.get(base)
    ops = {"detail": detail.status_code}
    for endpoint, form in [
        ("manual", {"line_id": line.id, "qty": "1"}),
        ("scan", {"payload": f"L{line.id};Q1"}),
    ]:
        result = client.post(base + endpoint + "/", form, HTTP_HX_REQUEST="true")
        ops[endpoint] = result.status_code
        if result.exc_info:
            ops[endpoint + "_error"] = str(result.exc_info[1])[:100]
    note(f"console-{kind}", ops)
    assert ops == {"detail": 200, "manual": 200, "scan": 200}


@pytest.mark.parametrize("stage", ["receive", "putaway"])
def test_count_vs_batch_arrival(stage):
    from allapp.inbound import test_arrivals as arrivals

    f = arrivals.ArrivalTests()
    f.setUpTestData()
    f.setUp()
    obj = f.ready("5")
    if stage == "receive":
        InventoryDetail.objects.create(
            owner=f.owner,
            warehouse=f.warehouse,
            product=f.product,
            location=f.location,
            batch_no="LOT-A",
            onhand_qty=5,
        )
    else:
        obj = f.receive(obj, "5", "0", "0")
    stock = InventoryDetail.objects.filter(product=f.product, location=f.location)
    before = stock.aggregate(x=Sum("onhand_qty"))["x"]
    task = history.counting.create_count_task(
        created_by=f.wh,
        owner_id=f.owner.pk,
        warehouse_id=f.warehouse.pk,
        scope="LOC",
        location_id=f.location.pk,
    )[0]
    history.counting.release_count_task(task.pk, by_user=f.wh)
    with pytest.raises(ValidationError, match="盘点冻结"):
        history.counting.assert_inventory_not_count_locked(
            owner_id=f.owner.pk,
            warehouse_id=f.warehouse.pk,
            location_id=f.location.pk,
            product_id=f.product.pk,
            batch_no="LOT-A",
        )
    if stage == "receive":
        obj = f.batch(
            obj,
            "batch-edit",
            lines=[
                {
                    "order_line_id": obj["lines"][0]["id"],
                    "location_id": f.location.pk,
                    "qty_ok": "5",
                    "lot_no": "LOT-A",
                }
            ],
        )
        obj = f.batch(obj, "batch-submit")
        obj = f.batch(obj, "batch-approve", f.wh)
    else:
        obj = f.putaway(obj)
    after = stock.aggregate(x=Sum("onhand_qty"))["x"]
    result = dict(
        stage=stage,
        before=before,
        after=after,
        source_lock_still_active=task.count_scope_locks.filter(released_at__isnull=True).exists(),
        transactions=list(
            InventoryTransaction.objects.filter(product=f.product)
            .order_by("pk")
            .values_list("tx_type", "qty_delta")
        ),
        blocked=bool(obj["batches"][0]["posting_error"]),
    )
    note(f"arrival-{stage}", result)
    assert before == after, result


def test_pack_dispatch_api_control():
    from allapp.outbound import services, test_production_remediation
    from allapp.tasking.models import TaskAssignment

    f = test_production_remediation.OutboundProductionRemediationTests()
    f.setUp()
    worker = history.operator(f, "workflow-api")
    client = history.client(worker)
    order, line = f._order(pack_requirement="BOX")
    task = services._create_workflow_task(
        task_type="PACK",
        order=order,
        group_no="AUDIT-GROUP",
        by_user=worker,
        payload=[
            dict(
                order_line_id=line.id,
                product_id=f.product.id,
                qty=3,
                from_location_id=f.location.id,
            )
        ],
    )
    states = []
    for kind in ("PACK", "DISPATCH"):
        if kind == "DISPATCH":
            task = WmsTask.objects.get(task_type=kind, source_pk=str(order.pk))
        TaskAssignment.objects.create(task=task, assignee=worker, accepted_at=timezone.now())
        path = f"/api/tasking/tasks/{task.pk}/"
        scan = client.post(
            path + "scan/",
            {"qty": 3, "barcode": f.product.code, "client_seq": f"scan-{kind}"},
            format="json",
        )
        done = client.post(path + "complete/", {}, format="json")
        task.refresh_from_db()
        order.refresh_from_db()
        states.append(
            dict(
                kind=kind,
                scan=scan.status_code,
                completion=done.status_code,
                actual_qty=task.lines.get().qty_done,
                state_in_database=task.status,
                state_in_response=(
                    getattr(done, "data", {}).get("status")
                    if isinstance(getattr(done, "data", None), dict)
                    else None
                ),
                closed=order.is_closed,
            )
        )
        if task.status != "COMPLETED":
            break
    note("dispatch-api", states)
    assert len(states) == 2 and order.is_closed, states
    assert all(row["actual_qty"] == 3 for row in states)


def test_arrival_tasks_billing():
    from allapp.billing.models import BillingServiceContract
    from allapp.inbound import test_arrivals as arrivals

    f = arrivals.ArrivalTests()
    f.setUpTestData()
    f.setUp()
    day = timezone.now().date()
    for kind in (ChargeType.RECEIVE, ChargeType.PUTAWAY):
        scope = dict(
            owner=f.owner,
            warehouse=f.warehouse,
            charge_type=kind,
            calc_method=CalcMethod.PER_QTY_ABSDEL,
        )
        BillingServiceContract.objects.create(**scope, effective_from=day, source_type="TASK")
        BillingRule.objects.create(**scope, unit_price=Decimal(1))
    obj = f.putaway(f.receive(f.ready("5"), "5", "0", "0"))
    assert obj["is_closed"]
    tasks = WmsTask.objects.filter(warehouse=f.warehouse, owner=f.owner, posting_status="POSTED")
    ready = flows.build_close_readiness(
        owner_id=f.owner.id, warehouse_id=f.warehouse.id, start_date=day, end_date=day
    )
    result = dict(
        posted_tasks=list(tasks.values_list("task_type", "posted_at")),
        scans=TaskScanLog.objects.filter(task__in=tasks).count(),
        movements=list(
            InventoryTransaction.objects.order_by("pk").values_list("tx_type", "qty_delta")
        ),
        task_events=BillingEvent.objects.filter(task__in=tasks).count(),
        accrual_count=BillingAccrual.objects.filter(owner=f.owner).count(),
        ready=ready["ready"],
        blockers=ready["by_code"],
    )
    note("arrival-fees", result)
    assert tasks.count() == 2 and result["task_events"] == 2 and ready["ready"], result
