from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.test import override_settings
from django.utils import timezone

from allapp.baseinfo.models import OwnerWarehouseBinding
from allapp.inventory.daily_close_models import InventoryDailyClose
from allapp.inventory.models import InventorySnapshotDaily, InventoryTransaction
from allapp.locations.models import Location, Warehouse
from allapp.products.models import Product, ProductUom
from allapp.tasking import counting
from allapp.tasking import test_count_acceptance as acceptance
from allapp.tasking.models import TaskScanLog, WmsTask
from allapp.tasking.test_count_acceptance import client, detail, operator, record, release

pytestmark = pytest.mark.django_db
URL = "/api/pda/count-tasks/posted-history/"


# Reuse the real count lifecycle fixture from the acceptance suite.
case = acceptance.case


def get(user, params=None, path=""):
    response = client(user).get(URL + path, params or {})
    assert response.status_code == 200, response.content[:500]
    return response.json()


def opening(case, rows):
    day = date.today() - timedelta(days=1)
    for batch, qty in rows:
        location = case.location
        if batch == "MISSED":
            location = Location.objects.create(
                warehouse=case.warehouse,
                subwarehouse=case.subwarehouse,
                code="COUNTSW-01-01-02",
                name="备用库位",
            )
            detail(case, location=location, qty=qty, batch=batch)
        InventorySnapshotDaily.objects.create(
            warehouse=case.warehouse,
            owner=case.owner,
            snapshot_date=day,
            product=case.product,
            location=location,
            batch_no=batch,
            onhand_qty=qty,
            allocated_qty=0,
            locked_qty=0,
            damaged_qty=0,
            available_qty=qty,
            base_unit_code=case.uom.code,
            base_unit_source="VERIFIED",
            snapshot_source="TX_ROLLFORWARD",
        )
    return InventoryDailyClose.objects.create(
        warehouse=case.warehouse,
        owner=case.owner,
        business_date=day,
        quality="TRUSTED",
        sealed_at=timezone.now(),
        row_count=len(rows),
    )


def test_operator_scope_blind_and_unknown_date(case):
    worker = operator(case)
    other = operator(case, "other-counter")
    task = release(case)
    counting.claim_count_task(task.pk, by_user=worker)
    record(case, task, "5", user=worker)
    counting.submit_count_task(task.pk, by_user=worker)
    assert get(worker)["summary"]["tasks"] == 1
    assert get(other)["count"] == 0
    assert client(other).get(f"{URL}{task.pk}/").status_code == 404
    assert client(worker).get(URL, {"view": "baseline"}).status_code == 403
    row = get(worker, path=f"{task.pk}/")["results"][0]
    assert "book" not in row and "diff" not in row and "first_match" not in row
    assert list(get(worker)["units"][case.uom.code]) == ["actual"]
    assert get(worker, {"view": "gain"})["count"] == 0
    day = {"start": date.today(), "end": date.today()}
    assert get(case.manager, day)["count"] == 1
    task.scan_logs.update(posted_at=None)
    WmsTask.objects.filter(pk=task.pk).update(posted_at=None)
    assert get(case.manager, day)["count"] == 0
    assert get(case.manager)["results"][0]["posted_at"] is None


def test_unresolved_posting_evidence_is_filterable_but_never_attributed_to_a_day(case):
    scope = dict(owner=case.owner, warehouse=case.warehouse)
    t = timezone.now() - timedelta(days=2)
    other_day = t + timedelta(days=1)

    def posted(number, stamp=None):
        return WmsTask.objects.create(
            **scope,
            task_no=number,
            task_type="COUNT",
            posting_status="POSTED",
            review_status="APPROVED",
            status="COMPLETED",
            posted_at=stamp,
        )

    def scan(task, stamp, **kwargs):
        return TaskScanLog.objects.create(
            **(scope | kwargs),
            task=task,
            scan_snapshot_rev=1,
            qty_base=1,
            posted_at=stamp,
            fp=f"test-time-{TaskScanLog.objects.count()}",
        )

    def move(task, stamp, source="WmsTask", line=1):
        InventoryTransaction.objects.create(
            **scope,
            src_model=source,
            src_id=task.pk,
            src_line_id=line,
            product=case.product,
            location=case.location,
            tx_type="ADJ_GAIN",
            qty_delta=1,
            posted_at=stamp,
        )

    mixed = posted("HIST-SCANS")
    scan(mixed, t)
    scan(mixed, other_day)
    different_source = posted("HIST-BOTH")
    scan(different_source, t)
    move(different_source, t + timedelta(seconds=1))
    stored = posted("HIST-STORED", t)
    scan(stored, other_day)
    ledger = posted("HIST-LEDGER")
    move(ledger, t)
    move(ledger, other_day, line=2)
    unknown = posted("HIST-NONE")
    scan(unknown, t, status="IGNORED")
    scan(unknown, t, review_status="REJECTED")
    # Simulate an inconsistent historical import. Ordinary scan validation forbids this.
    foreign = scan(unknown, t)
    TaskScanLog.objects.filter(pk=foreign.pk).update(
        warehouse=Warehouse.objects.create(code="HIST-W", name="Other")
    )
    known = posted("HIST-KNOWN")
    move(known, t, source="tasking.WmsTask")
    scan(known, other_day, review_status="REJECTED")
    matching = posted("HIST-MATCH", t)
    scan(matching, t)
    move(matching, t)
    result = get(case.manager, {"time_status": "conflict"})
    assert {row["id"] for row in result["results"]} == {
        mixed.pk,
        different_source.pk,
        stored.pk,
        ledger.pk,
    }
    assert all(row["posted_at"] is None for row in result["results"])
    assert get(case.manager, path=f"{mixed.pk}/")["time_status"] == "conflict"
    assert get(case.manager, {"time_status": "unknown"})["results"][0]["id"] == unknown.pk
    assert get(case.manager, {"time_status": "unresolved"})["count"] == 5
    one_day = get(case.manager, {"start": t.date(), "end": t.date()})
    assert {row["id"] for row in one_day["results"]} == {known.pk, matching.pk}
    assert one_day["summary"]["tasks"] == 2
    assert get(case.manager, {"start": other_day.date()})["count"] == 0
    assert client(case.manager).get(f"{URL}{mixed.pk}/", {"start": t.date()}).status_code == 404
    stored.refresh_from_db()
    assert stored.posted_at == t


def test_recount_rollup_and_coverage(case):
    day = {"start": date.today(), "end": date.today()}
    opening(case, [("", 5), ("B", 3), ("MISSED", 2)])
    detail(case, qty="3", batch="B")
    detail(case, qty="0", batch="NEW")
    task = release(case, blind=False, scope="LOC", location_id=case.location.pk)
    worker = operator(case)
    counting.claim_count_task(task.pk, by_user=worker)
    for line in task.lines.all():
        counted = {"": "3", "B": "3", "NEW": "1"}[line.countlineextra.lot_no]
        record(case, task, counted, seq=str(line.pk), user=worker, line=line)
    second = WmsTask.objects.get(
        pk=counting.submit_count_task(task.pk, by_user=worker)["next_task_id"]
    )
    for line in second.lines.all():
        record(
            case,
            second,
            "4" if not line.countlineextra.lot_no else "1",
            seq=str(line.pk),
            line=line,
        )
    counting.submit_count_task(second.pk, by_user=case.manager)
    counting.approve_count_task(second.pk, by_user=case.manager)
    assert get(case.manager, day)["summary"]["tasks"] == 0
    counting.post_count_task(second.pk, by_user=case.manager)
    for number in (task.task_no, second.task_no):
        report = get(case.manager, {**day, "q": number})
        assert report["summary"]["lines"] == 3
        assert report["summary"]["differences"] == 2
        assert report["summary"]["new"] == 1
        assert report["coverage"]["partial"] == 1
        assert Decimal(str(report["coverage"]["units"][case.uom.code]["rate"])) == 80
        amounts = report["units"][case.uom.code]
        assert [Decimal(str(amounts[k])) for k in ("gain", "loss", "net", "gross")] == [1, 1, 0, 2]
    assert get(worker, day)["summary"]["tasks"] == 1
    assert get(case.manager, {**day, "view": "partial"})["count"] == 3
    assert get(case.manager, {**day, "view": "loss"})["results"][0]["task_no"] == second.task_no
    InventoryDailyClose.objects.update(quality="APPROXIMATE")
    assert get(case.manager, day)["coverage"] is None


@override_settings(COUNT_MAX_TIMES=1)
def test_repeat_count_changes_losses_but_does_not_repeat_coverage(case):
    day = {"start": date.today(), "end": date.today()}
    opening(case, [("", 5)])
    for i, amount in enumerate(("4", "3")):
        task = release(case, blind=False)
        record(case, task, amount, seq=f"repeat-{i}")
        counting.submit_count_task(task.pk, by_user=case.manager)
        counting.approve_count_task(task.pk, by_user=case.manager)
        counting.post_count_task(task.pk, by_user=case.manager)
    report = get(case.manager, day)
    assert report["summary"]["tasks"] == 2
    assert Decimal(str(report["coverage"]["units"][case.uom.code]["covered"])) == 5
    assert Decimal(str(report["units"][case.uom.code]["loss"])) == 2


def test_scope_options_and_direct_access(case):
    task = release(case)
    record(case, task, "5")
    counting.submit_count_task(task.pk, by_user=case.manager)
    outside = Warehouse.objects.create(code="COUNT-OUT", name="其他仓库")
    for warehouse, expected in [(outside, False), (case.warehouse, True)]:
        manager = operator(case, warehouse.code, warehouse=warehouse)
        manager.user_permissions.add(Permission.objects.get(codename="taskconfirm_as_wh_manager"))
        assert bool(get(manager, path="options/")) == expected
        assert bool(get(manager, {"warehouse": case.warehouse.pk})["count"]) == expected
        assert client(manager).get(f"{URL}{task.pk}/").status_code == (200 if expected else 404)
    assert client(operator(case, "unprivileged", permission=False)).get(URL).status_code == 403


def test_hundred_lines_three_recounts_and_pagination(case):
    for index in range(99):
        detail(case, qty="2", batch=f"B{index}")
    root = release(case)
    for index, line in enumerate(root.lines.select_related("countlineextra").order_by("id")):
        qty = line.countlineextra.qty_book - (index < 3)
        record(case, root, str(qty), seq=str(line.pk), line=line)
    child = WmsTask.objects.get(
        pk=counting.submit_count_task(root.pk, by_user=case.manager)["next_task_id"]
    )
    assert child.lines.count() == 3
    for line in child.lines.select_related("countlineextra"):
        record(case, child, str(line.countlineextra.qty_book), seq=str(line.pk), line=line)
    counting.submit_count_task(child.pk, by_user=case.manager)
    report = get(case.manager)
    assert report["summary"]["tasks"] == 1
    assert report["summary"]["lines"] == 100
    assert report["summary"]["first_accuracy"] == "97.00"
    assert report["summary"]["accuracy"] == "100.00"
    pages = [get(case.manager, {"page": page}, f"{child.pk}/") for page in range(1, 5)]
    assert [len(page["results"]) for page in pages] == [30, 30, 30, 10]
    assert len({row["id"] for page in pages for row in page["results"]}) == 100


@override_settings(COUNT_MAX_TIMES=1)
def test_units_zero_book_and_historical_unit_fallback(case):
    kg = ProductUom.objects.create(code="KG", name="千克")
    product = Product.objects.create(
        owner=case.owner, code="COUNT-KG", name="称重商品", base_uom=kg
    )
    detail(case, product=product, qty="0", batch="GAIN")
    task = release(case, blind=False)
    for line in task.lines.all():
        qty = "0.2001" if line.product_id == product.pk else "5"
        record(case, task, qty, seq=str(line.pk), line=line)
    counting.submit_count_task(task.pk, by_user=case.manager)
    counting.approve_count_task(task.pk, by_user=case.manager)
    counting.post_count_task(task.pk, by_user=case.manager)
    report = get(case.manager)
    assert report["units"]["KG"]["actual"] == "0.2001"
    assert report["units"]["KG"]["gain"] == "0.2001"
    assert report["units"]["KG"]["gain_rate"] is None
    assert report["units"][case.uom.code]["gain_rate"] == "0.00"
    assert get(case.manager, {"view": "gain", "unit": case.uom.code})["count"] == 0
    assert not report["summary"]["has_inferred_units"]
    legacy = task.lines.get(product=case.product)
    legacy.plan_meta.pop("count_base_unit")
    legacy.save(update_fields=["plan_meta"])
    assert get(case.manager)["summary"]["has_inferred_units"]


def test_count_date_for_coverage_and_missing_pair_baseline(case):
    day = {"start": date.today(), "end": date.today()}
    opening(case, [("", 5)])
    task = release(case)
    record(case, task, "5")
    counting.submit_count_task(task.pk, by_user=case.manager)
    task.lines.update(finished_at=timezone.now() - timedelta(days=1))
    report = get(case.manager, day)
    assert report["summary"]["lines"] == 1
    assert report["coverage"]["rate"] == "0.00"
    assert report["coverage"]["missed"] == 1
    warehouse = Warehouse.objects.create(code="NO-BASE", name="缺少期初仓")
    OwnerWarehouseBinding.objects.create(owner=case.owner, warehouse=warehouse)
    assert get(case.manager, day)["coverage"] is None
    assert get(case.manager, {**day, "warehouse": case.warehouse.pk})["coverage"]["missed"] == 1
