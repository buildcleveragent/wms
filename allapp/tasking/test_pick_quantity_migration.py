"""Check the picking precision upgrade with persisted three-place data."""

from decimal import Decimal

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from allapp.tasking.test_count_acceptance import case as count_case_fixture

case = count_case_fixture


@pytest.mark.migrations
@pytest.mark.django_db(transaction=True)
def test_pick_quantities_preserve_legacy_capacity_and_store_four_places(case):
    assert connection.settings_dict["NAME"] == "wms_db_test"
    before = [("tasking", "0011_backfill_count_posted_at")]
    after = [("tasking", "0012_pick_quantity_precision")]
    executor = MigrationExecutor(connection)
    heads = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        task = apps.get_model("tasking", "WmsTask").objects.create(
            task_no="PICK-MIGRATION",
            task_type="PICK",
            owner_id=case.owner.pk,
            warehouse_id=case.warehouse.pk,
        )
        line = apps.get_model("tasking", "WmsTaskLine").objects.create(
            task=task, product_id=case.product.pk, from_location_id=case.location.pk
        )
        maximum = Decimal("999999999999999.999")
        extra = apps.get_model("tasking", "PickLineExtra").objects.create(
            line=line, qty_picked=maximum, qty_short=Decimal("0.001"), short_reason="OTHER"
        )
        scan = apps.get_model("tasking", "TaskScanLog").objects.create(
            task=task,
            task_line=line,
            owner_id=case.owner.pk,
            warehouse_id=case.warehouse.pk,
            product_id=case.product.pk,
            location_id=case.location.pk,
            pack_qty=Decimal("0.001"),
            qty_aux=maximum,
            qty_base_delta=maximum * Decimal("0.001"),
            scan_snapshot_rev=0,
            fp="pick-upgrade",
        )

        executor = MigrationExecutor(connection)
        executor.migrate(after)
        apps = executor.loader.project_state(after).apps
        extra = apps.get_model("tasking", "PickLineExtra").objects.get(pk=extra.pk)
        scan = apps.get_model("tasking", "TaskScanLog").objects.get(pk=scan.pk)
        assert extra.qty_picked == scan.qty_aux == maximum
        assert extra.qty_short == Decimal("0.001")

        extra.qty_picked = scan.qty_aux = Decimal("0.5005")
        extra.qty_short = Decimal("0.4995")
        scan.pack_qty = Decimal("1")
        scan.qty_base_delta = scan.qty_aux
        extra.save()
        scan.save()
        extra.refresh_from_db()
        scan.refresh_from_db()
        assert extra.qty_picked == scan.qty_aux == Decimal("0.5005")
        assert extra.qty_short == Decimal("0.4995")
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, extra._meta.db_table)
            for name in ("ck_pik_qpk_ge0", "ck_pik_qsh_ge0", "ck_pik_short_reason"):
                assert constraints[name]["check"]
    finally:
        MigrationExecutor(connection).migrate(heads)
    assert not MigrationExecutor(connection).migration_plan(heads)
