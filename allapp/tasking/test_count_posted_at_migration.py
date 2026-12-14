from datetime import timedelta

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from allapp.tasking.test_count_acceptance import case as count_case_fixture

case = count_case_fixture


@pytest.mark.migrations
@pytest.mark.django_db(transaction=True)
def test_count_posted_at_upgrade_uses_only_consistent_evidence(case, caplog):
    assert connection.settings_dict["NAME"] == "wms_db_test"
    executor = MigrationExecutor(connection)
    heads = executor.loader.graph.leaf_nodes()
    before = [("tasking", "0010_count_quantity_capacity")]
    try:
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        Task = apps.get_model("tasking", "WmsTask")
        Scan = apps.get_model("tasking", "TaskScanLog")
        Ledger = apps.get_model("inventory", "InventoryTransaction")
        Detail = apps.get_model("inventory", "InventoryDetail")
        stamp = timezone.now() - timedelta(days=3)
        later = stamp + timedelta(hours=1)
        scope = dict(owner_id=case.owner.pk, warehouse_id=case.warehouse.pk)

        def task(number, **changes):
            values = dict(
                task_no=number,
                task_type="COUNT",
                posting_status="POSTED",
                review_status="APPROVED",
                status="COMPLETED",
                **scope,
            )
            return Task.objects.create(**(values | changes))

        def scan(task, time, **changes):
            return Scan.objects.create(
                task_id=task.pk,
                scan_snapshot_rev=1,
                qty_base=1,
                posted_at=time,
                fp=f"scan-{Scan.objects.count()}",
                **scope,
                **changes,
            )

        def adjustment(task, time, line=1):
            return Ledger.objects.create(
                src_model="WmsTask",
                src_id=task.pk,
                src_line_id=line,
                product_id=case.product.pk,
                location_id=case.location.pk,
                base_unit=case.uom.code,
                tx_type="ADJ_GAIN",
                qty_delta=1,
                posted_at=time,
                **scope,
            )

        zero_diff = task("MIG-COUNT-ZERO")
        scan(zero_diff, stamp)
        scan(zero_diff, stamp)
        scan(zero_diff, later, status="IGNORED")
        scan(zero_diff, later, review_status="REJECTED")
        ledger_only = task("MIG-COUNT-LEDGER")
        scan(ledger_only, None)
        adjustment(ledger_only, stamp)
        both = task("MIG-COUNT-BOTH")
        scan(both, stamp)
        adjustment(both, stamp)
        conflict = task("MIG-COUNT-CONFLICT")
        scan(conflict, stamp)
        adjustment(conflict, later)
        mixed_scans = task("MIG-COUNT-MIXED")
        scan(mixed_scans, later)
        scan(mixed_scans, stamp)
        mixed_ledger = task("MIG-COUNT-TWO-TX")
        adjustment(mixed_ledger, stamp)
        adjustment(mixed_ledger, later, line=2)
        missing = task("MIG-COUNT-UNKNOWN", approved_at=stamp, finished_at=later)
        existing = task("MIG-COUNT-EXISTS", posted_at=later)
        scan(existing, stamp)
        recount = task(
            "MIG-COUNT-FIRST", review_status="NEED_RECOUNT", posting_status="NEED_RECOUNT"
        )
        other = task("MIG-RECEIVE", task_type="RECEIVE")
        for item in (recount, other):
            scan(item, stamp)

        def balances():
            return list(
                Detail.objects.order_by("pk").values_list("pk", "onhand_qty", "available_qty")
            )

        previous_balances, ledger_count = balances(), Ledger.objects.count()
        MigrationExecutor(connection).migrate(heads)
        expected = {
            zero_diff.pk: stamp,
            both.pk: stamp,
            ledger_only.pk: stamp,
            existing.pk: later,
            **{
                item.pk: None
                for item in (conflict, mixed_scans, mixed_ledger, missing, recount, other)
            },
        }
        assert dict(Task.objects.filter(pk__in=expected).values_list("pk", "posted_at")) == expected
        assert "4 个任务" in caplog.text
        assert balances() == previous_balances
        assert Ledger.objects.count() == ledger_count
    finally:
        MigrationExecutor(connection).migrate(heads)
