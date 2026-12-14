"""Explicit real-browser acceptance; run with pytest --reuse-db and MySQL 8.

WMS_BROWSER_ARTIFACTS must name an external artifacts directory. All HTTP writes
are routed to pytest-django's isolated LiveServer, never the application's
configured LAN backend. This opt-in file is outside default testpaths.
"""

import json
import os
import subprocess
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from django.conf import settings as django_settings
from django.urls import reverse

from allapp.core.choices import ZoneType
from allapp.inventory import services
from allapp.inventory.models import InventoryDetail, InventorySummary, InventoryTransaction
from allapp.locations.models import Container, Location
from allapp.tasking.models import CountScopeLock, WmsTask, WmsTaskLine
from allapp.tasking.test_count_acceptance import case as count_case_fixture
from allapp.tasking.test_count_acceptance import detail, operator, release
from wmsmaster.test_database import validate_test_process, verify_test_database

ROOT = Path(__file__).resolve().parents[1]
case = count_case_fixture


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "scenario",
    [
        "closure-390",
        "closure-1280",
        "no-difference",
        "reject-cancel",
        "release-conflict",
        "excel",
        "expiry",
        "thousand",
        "admin-wizard",
        "pda-layers-390",
        "unbatched-layers-390",
        "android-layers-390",
    ],
)
def test_real_count_browser(case, live_server, settings, scenario):
    validate_test_process(django_settings.DATABASES["default"])
    identity = verify_test_database(django_settings.DATABASES["default"])
    settings.ALLOWED_HOSTS = ["127.0.0.1", "localhost", "testserver"]
    if scenario == "reject-cancel":
        settings.COUNT_MAX_TIMES = 1
    worker = operator(case, "count-browser-worker")
    artifacts = Path(os.environ["WMS_BROWSER_ARTIFACTS"]).resolve() / scenario
    assert not artifacts.is_relative_to(ROOT), "Evidence must be outside the checkout"
    artifacts.mkdir(parents=True, exist_ok=True)
    payload = {
        **identity,
        "backend": live_server.url,
        "scenario": scenario,
        "artifacts": str(artifacts),
        "manager": case.manager.username,
        "operator": worker.username,
        "warehouse": case.warehouse.name,
        "owner": case.owner.name,
    }
    if scenario == "admin-wizard":
        other_location = Location.objects.create(
            warehouse=case.warehouse,
            subwarehouse=case.subwarehouse,
            zone_type=ZoneType.PICK,
            code="COUNTSW-01-01-02",
        )
        detail(case, location=other_location, qty="6")
        payload.update(
            task_list=reverse("admin:tasking_wmstask_changelist"),
            warehouse_id=case.warehouse.pk,
            owner_id=case.owner.pk,
        )
    if scenario.endswith("layers-390"):
        settings.COUNT_MAX_TIMES = 1
        unbatched = scenario == "unbatched-layers-390"
        if unbatched:
            case.owner.require_batch_traceability = True
            case.owner.save(update_fields=["require_batch_traceability"])
        second = detail(case, batch="SAME", qty="9")
        for number, layer in enumerate((case.detail, second), 1):
            layer.batch_no = "" if unbatched else "SAME"
            layer.production_date = date(2026, 1, 1)
            year = 2031 if number == 2 and scenario != "pda-layers-390" else 2030
            layer.expiry_date = date(year, 1, 1)
            layer.container = Container.objects.create(
                owner=case.owner,
                warehouse=case.warehouse,
                location=case.location,
                container_no=f"COUNT-CAGE-{number}",
            )
            layer.save()
        task = release(case)
        payload.update(task_no=task.task_no, code=case.product.code)
    if scenario == "excel":
        from openpyxl import Workbook

        from allapp.products.models import Product

        settings.CORS_ALLOWED_ORIGIN_REGEXES = [r"^http://127\.0\.0\.1:[0-9]+$"]

        workbook = Workbook()
        workbook.active.append(["货主商品编码", "库位编码"])
        workbook.active.append([case.product.code, case.location.code])
        workbook.active.append([case.product.code, case.location.code])
        missing = Product.objects.create(
            owner=case.owner, code="000123", name="暂无库存记录商品", base_uom=case.uom
        )
        workbook.active.append([missing.code])
        book_path = artifacts / "盘点货品清单.xlsx"
        workbook.save(book_path)
        payload["workbook"] = str(book_path)
    if scenario == "release-conflict":
        picking = WmsTask.objects.create(
            owner=case.owner,
            warehouse=case.warehouse,
            task_no="PICK-CONFLICT",
            task_type="PICK",
            status="RELEASED",
        )
        WmsTaskLine.objects.create(
            task=picking,
            product=case.product,
            from_location=case.location,
            qty_plan=1,
        )
        payload.update(conflict_task=picking.task_no, conflict_location=case.location.code)
    if scenario == "expiry":
        case.detail.batch_no = "SAME"
        case.detail.expiry_date = date(2030, 1, 1)
        case.detail.save()
        detail(case, batch="SAME", expiry=date(2031, 1, 1), qty="9")
        task = release(case)
        payload.update(task_id=task.pk, task_no=task.task_no)
    if scenario == "thousand":
        InventoryDetail.objects.bulk_create(
            [
                InventoryDetail(
                    owner=case.owner,
                    warehouse=case.warehouse,
                    subwarehouse=case.subwarehouse,
                    location=case.location,
                    product=case.product,
                    batch_no=f"LOAD-{index:04d}",
                    onhand_qty=1,
                    available_qty=1,
                    base_unit=case.uom.code,
                )
                for index in range(1, 1000)
            ],
            batch_size=250,
        )
        started = time.monotonic()
        task = release(case)
        payload.update(task_id=task.pk, task_no=task.task_no)
        (artifacts / "setup-timing.json").write_text(
            json.dumps({"create_and_release_1000_lines_seconds": time.monotonic() - started})
        )
    original = services._apply_receive_like
    remaining_failures = int(scenario.startswith("closure"))

    def fail_first_post_after_stock_write(*args, **kwargs):
        nonlocal remaining_failures
        result = original(*args, **kwargs)
        if remaining_failures:
            remaining_failures -= 1
            raise RuntimeError("Injected count acceptance posting failure")
        return result

    with patch.object(
        services, "_apply_receive_like", side_effect=fail_first_post_after_stock_write
    ):
        process = subprocess.run(
            ["node", str(ROOT / "scripts/count-browser-acceptance.mjs")],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=240,
        )
    (artifacts / "browser.log").write_text(process.stdout + process.stderr)
    result_path = artifacts / "result.json"
    assert result_path.exists(), "Browser harness failed before writing its sanitized result"
    result = json.loads(result_path.read_text())
    if result.get("flow_complete"):
        case.detail.refresh_from_db()
        if scenario.startswith("closure"):
            assert case.detail.onhand_qty == 4
            assert (
                InventorySummary.objects.get(owner=case.owner, product=case.product).onhand_qty == 4
            )
            assert InventoryTransaction.objects.count() == 1
            assert InventoryTransaction.objects.get().qty_delta == -1
            assert WmsTask.objects.filter(posting_status="POSTED").count() == 1
            assert not CountScopeLock.objects.filter(released_at__isnull=True).exists()
        elif scenario == "admin-wizard":
            task = WmsTask.objects.get(task_type="COUNT")
            assert task.status == "RELEASED"
            assert task.counttaskextra.scope_payload["zone_type"] is None
            locations = {case.location.pk, other_location.pk}
            assert set(task.lines.values_list("from_location_id", flat=True)) == locations
            locks = task.count_scope_locks.filter(released_at__isnull=True)
            assert set(locks.values_list("location_id", flat=True)) == locations
        elif scenario.endswith("layers-390"):
            task.refresh_from_db()
            assert task.status == "COMPLETED" and task.review_status == "PENDING"
            counted = dict(task.lines.values_list("src_id", "countlineextra__qty_counted"))
            assert counted == {case.detail.pk: Decimal("4"), second.pk: Decimal("9")}
            assert case.detail.onhand_qty == 5
            assert task.scan_logs.filter(status="OK").count() == 2
            scanned = task.scan_logs.get(barcode=case.product.code)
            source_id = second.pk if scenario == "android-layers-390" else case.detail.pk
            assert scanned.task_line.src_id == source_id
            if unbatched:
                assert not any(task.scan_logs.values_list("lot_no", flat=True))
            assert not InventoryTransaction.objects.exists()
        elif scenario == "excel":
            task = WmsTask.objects.get(task_type="COUNT")
            assert task.assignments.get(finished_at__isnull=True).assignee == worker
            assert task.counttaskextra.scope_payload["excel_items"] == [
                [case.product.pk, case.location.pk]
            ]
            assert task.lines.count() == 1
        elif scenario == "release-conflict":
            assert WmsTask.objects.get(task_type="COUNT").status == "DRAFT"
            assert not CountScopeLock.objects.filter(released_at__isnull=True).exists()
        elif scenario in ("no-difference", "reject-cancel"):
            assert case.detail.onhand_qty == 5
            assert not InventoryTransaction.objects.exists()
            assert not CountScopeLock.objects.filter(released_at__isnull=True).exists()
        elif scenario == "thousand":
            assert task.lines.count() == 1000
            assert task.scan_logs.filter(status="OK").count() == 1
            assert task.lines.order_by("id").last().countlineextra.qty_counted == Decimal("7.0001")
            assert not InventoryTransaction.objects.exists()
        elif scenario == "expiry":
            assert list(
                InventoryDetail.objects.order_by("expiry_date").values_list("onhand_qty", flat=True)
            ) == [5, 9]
            assert not InventoryTransaction.objects.exists()
            assert task.lines.count() == 2
        result["database_assertions"] = "PASS"
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    assert process.returncode == 0, json.dumps(result, ensure_ascii=False)
