import csv
import datetime
import json
import tempfile
import threading
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from allapp.baseinfo.models import Owner
from allapp.core.choices import InvTxType
from allapp.inventory import services as inventory_services
from allapp.inventory import snapshot_services as inventory_snapshot_services
from allapp.inventory.models import (
    InventoryDetail,
    InventorySnapshotDaily,
    InventorySummary,
    InventoryTransaction,
    PostingJournal,
    ReviewDifference,
)
from allapp.inventory.services_quick_adjust import QuickAdjustInput, quick_adjust_via_post_task
from allapp.inventory.snapshot_services import generate_inventory_snapshot_for_date
from allapp.locations.models import Location, Subwarehouse, Warehouse
from allapp.products.models import Product, ProductUom
from allapp.tasking.models import TaskScanLog, WmsTask, WmsTaskLine


class TrackingReplyTests(SimpleTestCase):
    def test_only_identical_tracking_facts_share_a_business_confirmation(self):
        from allapp.inventory.tracking_cleanup import (
            build_inventory_tracking_business_reply_rows,
            export_inventory_tracking_gap_rows,
            merge_inventory_tracking_business_reply_into_template,
        )

        base = dict(
            owner_code="O",
            product_code="P",
            warehouse_code="W",
            location_code="L",
            problems="optional_batch_no_missing",
            current_expiry_date="2027-05-01",
            current_production_date="2026-05-01",
            source="detail",
        )
        rows = [
            dict(base, id=1),
            dict(base, id=2, source="transaction"),
            dict(base, id=3, current_expiry_date="2027-05-02"),
            dict(base, id=4, current_production_date="2026-05-02"),
            dict(base, id=5, current_serial_no="S5"),
            dict(base, id=6, current_batch_no="FACT", problems="missing_serial_no"),
        ]
        replies = build_inventory_tracking_business_reply_rows(rows)
        self.assertEqual(len(replies), 5)
        self.assertEqual(replies[0]["inventory_detail_ids"], "1")
        self.assertEqual(replies[0]["inventory_transaction_ids"], "2")
        self.assertEqual(replies[1]["current_expiry_date"], "2027-05-02")
        replies[0]["business_confirmed_batch_no"] = "0001"
        replies[1]["business_confirmed_batch_no"] = "0002"
        with tempfile.TemporaryDirectory() as path:
            template = f"{path}/template.csv"
            reply = f"{path}/reply.csv"
            output = f"{path}/merged.csv"
            export_inventory_tracking_gap_rows(rows, template)

            def merge(confirmations):
                with open(reply, "w", encoding="utf-8", newline="") as file:
                    writer = csv.DictWriter(file, fieldnames=confirmations[0].keys())
                    writer.writeheader()
                    writer.writerows(confirmations)
                return merge_inventory_tracking_business_reply_into_template(
                    template, reply, output
                )

            self.assertEqual(merge(replies[::-1])["updated_rows"], 3)
            with open(output, encoding="utf-8-sig", newline="") as file:
                lots = [row["new_batch_no"] for row in csv.DictReader(file)]
            self.assertEqual(lots, ["0001", "0001", "0002", "", "", ""])
            with self.assertRaises(ValidationError):
                merge([dict(replies[0], current_expiry_date="2027-05-02")])
            legacy = {k: v for k, v in replies[0].items() if not k.startswith("current_")}
            self.assertEqual(merge([legacy])["updated_rows"], 2)
            with self.assertRaises(ValidationError):
                merge([dict(legacy, inventory_detail_ids="1,3,4,5,6")])


class InventoryWarehouseScopeTests(TestCase):
    def setUp(self):
        self.owner = Owner.objects.create(name="Owner Inventory", code="OWN-INV")
        self.warehouse = Warehouse.objects.create(code="WH-INV-1", name="Warehouse Inventory 1")
        self.other_warehouse = Warehouse.objects.create(
            code="WH-INV-2",
            name="Warehouse Inventory 2",
        )
        self.subwarehouse = Subwarehouse.objects.create(
            warehouse=self.warehouse,
            code="SWINV1",
            name="Subwarehouse Inventory 1",
        )
        self.other_subwarehouse = Subwarehouse.objects.create(
            warehouse=self.other_warehouse,
            code="SWINV2",
            name="Subwarehouse Inventory 2",
        )
        self.location = Location.objects.create(
            warehouse=self.warehouse,
            code="SWINV1-01-01-01",
            name="Inventory Location 1",
        )
        self.other_location = Location.objects.create(
            warehouse=self.other_warehouse,
            code="SWINV2-01-01-01",
            name="Inventory Location 2",
        )
        self.uom = ProductUom.objects.create(code="PCS-INV", name="件", is_active=True)
        self.product = Product.objects.create(
            owner=self.owner,
            code="SKU-INV",
            name="Inventory Product",
            sku="SKU-INV",
            base_uom=self.uom,
            volume=Decimal("0.100000"),
            price=Decimal("10.00"),
        )
        self.user = get_user_model().objects.create_user(
            username="inventory-user",
            password="x",
            warehouse=self.warehouse,
        )

    def test_snapshot_audit_reconstructs_historical_onhand_without_rewriting_it(self):
        scope = dict(owner=self.owner, warehouse=self.warehouse, product=self.product)
        dimension = {**scope, "location": self.location}
        day = datetime.date(2026, 4, 3)
        InventoryDetail.objects.create(**dimension, onhand_qty=20)
        snapshot = InventorySnapshotDaily.objects.create(
            **dimension, snapshot_date=day, onhand_qty=11, available_qty=11
        )
        InventoryTransaction.objects.create(
            **dimension,
            tx_type=InvTxType.RECEIVE,
            qty_delta=2,
            src_model="audit-test",
            src_id=1,
            posted_at=datetime.datetime(2026, 4, 4),
        )
        out = StringIO()
        args = ("--owner", str(self.owner.pk), "--warehouse", str(self.warehouse.pk))
        call_command(
            "audit_inventory_snapshot",
            *args,
            "--date",
            "2026-04-02",
            "--date",
            day.isoformat(),
            stdout=out,
        )
        missing, audit = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertFalse(missing["snapshot_present"])
        self.assertTrue(audit["snapshot_present"])
        self.assertEqual(len(audit["issues"]), 1)
        issue = audit["issues"][0]
        self.assertEqual(issue["issue"], "onhand_difference")
        self.assertEqual(Decimal(issue["snapshot_onhand"]), 11)
        self.assertEqual(Decimal(issue["reconstructed_onhand"]), 18)
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.onhand_qty, 11)

        InventoryTransaction.objects.create(
            **dimension,
            tx_type=InvTxType.RECEIVE,
            qty_delta=1,
            src_model="audit-test",
            src_id=2,
        )
        out = StringIO()
        call_command("audit_inventory_snapshot", *args, "--date", day.isoformat(), stdout=out)
        self.assertEqual(json.loads(out.getvalue())["issues"][0]["issue"], "undated_movements")

    def test_snapshot_review_csv_separates_missing_matching_and_mismatched_days(self):
        scope = dict(owner=self.owner, warehouse=self.warehouse, product=self.product)
        dimension = {**scope, "location": self.location}
        InventoryDetail.objects.create(**dimension, onhand_qty=18)
        for day, qty in [(2, 11), (3, 18)]:
            InventorySnapshotDaily.objects.create(
                **dimension, snapshot_date=datetime.date(2026, 4, day), onhand_qty=qty
            )
        options = [
            "--owner",
            str(self.owner.pk),
            "--warehouse",
            str(self.warehouse.pk),
            "--format",
            "review-csv",
            "--source-reference",
            "=合成副本",
            "--as-of",
            "2026-04-03T18:00:00+00:00",
        ]
        out = StringIO()
        call_command(
            "audit_inventory_snapshot",
            *options,
            "--date",
            "2026-04-01",
            "--date",
            "2026-04-02",
            "--date",
            "2026-04-03",
            stdout=out,
        )
        rows = list(csv.DictReader(StringIO(out.getvalue())))
        self.assertEqual(
            [r["在库核查结果"] for r in rows],
            [
                "no_snapshot_rows",
                "onhand_difference",
                "comparable_onhand_matches",
            ],
        )
        self.assertEqual(Decimal(rows[1]["倒推在库"]), 18)
        self.assertEqual({r["副本编号"] for r in rows}, {"'=合成副本"})
        self.assertEqual({r["复核状态"] for r in rows}, {"待复核"})
        with self.assertRaisesMessage(CommandError, "已结束"):
            call_command(
                "audit_inventory_snapshot", *options, "--date", "2026-04-04", stdout=StringIO()
            )

    def test_inventory_detail_derives_warehouse_from_location(self):
        detail = InventoryDetail.objects.create(
            owner=self.owner,
            product=self.product,
            location=self.location,
            onhand_qty=Decimal("5.0000"),
            allocated_qty=Decimal("0"),
            locked_qty=Decimal("0"),
            damaged_qty=Decimal("0"),
        )

        self.assertEqual(detail.warehouse_id, self.warehouse.id)
        self.assertEqual(detail.subwarehouse_id, self.subwarehouse.id)

    def test_inventory_detail_rejects_mismatched_subwarehouse(self):
        with self.assertRaises(ValidationError) as exc:
            InventoryDetail.objects.create(
                owner=self.owner,
                product=self.product,
                location=self.location,
                subwarehouse=self.other_subwarehouse,
                onhand_qty=Decimal("5.0000"),
                allocated_qty=Decimal("0"),
                locked_qty=Decimal("0"),
                damaged_qty=Decimal("0"),
            )

        self.assertIn("subwarehouse", exc.exception.message_dict)

    def test_inventory_transaction_derives_warehouse_from_location(self):
        tx = InventoryTransaction.objects.create(
            tx_type=InvTxType.RECEIVE,
            owner=self.owner,
            product=self.product,
            location=self.location,
            qty_delta=Decimal("2.0000"),
            src_model="inventory.tests",
            src_id=1,
            src_line_id=1,
            src_no="INV-TX-1",
        )

        self.assertEqual(tx.warehouse_id, self.warehouse.id)
        self.assertEqual(tx.subwarehouse_id, self.subwarehouse.id)

    def test_inventory_transaction_rejects_mismatched_subwarehouse(self):
        with self.assertRaises(ValidationError) as exc:
            InventoryTransaction.objects.create(
                tx_type=InvTxType.RECEIVE,
                owner=self.owner,
                product=self.product,
                location=self.location,
                subwarehouse=self.other_subwarehouse,
                qty_delta=Decimal("2.0000"),
                src_model="inventory.tests",
                src_id=2,
                src_line_id=1,
                src_no="INV-TX-2",
            )

        self.assertIn("subwarehouse", exc.exception.message_dict)

    def test_review_difference_requires_explicit_warehouse(self):
        with self.assertRaises(ValidationError) as exc:
            ReviewDifference.objects.create(order_no="RD-INV-1")

        self.assertIn("warehouse", exc.exception.message_dict)

    def test_quick_adjust_rejects_mismatched_location_and_warehouse(self):
        with self.assertRaisesMessage(ValueError, "warehouse 必须与 location.warehouse 一致"):
            quick_adjust_via_post_task(
                QuickAdjustInput(
                    user=self.user,
                    owner=self.owner,
                    product=self.product,
                    qty_base_delta=Decimal("1.0000"),
                    warehouse=self.other_warehouse,
                    location=self.location,
                )
            )

    def test_multi_location_pick_failure_rolls_back_every_inventory_write(self):
        second_location = Location.objects.create(
            warehouse=self.warehouse,
            code="SWINV1-01-01-02",
            name="Inventory Location 2",
        )
        first_detail = InventoryDetail.objects.create(
            owner=self.owner,
            product=self.product,
            location=self.location,
            onhand_qty=Decimal("3.0000"),
            allocated_qty=Decimal("2.0000"),
            locked_qty=Decimal("0"),
            damaged_qty=Decimal("0"),
        )
        second_detail = InventoryDetail.objects.create(
            owner=self.owner,
            product=self.product,
            location=second_location,
            onhand_qty=Decimal("1.0000"),
            allocated_qty=Decimal("0"),
            locked_qty=Decimal("0"),
            damaged_qty=Decimal("0"),
        )
        task = WmsTask.objects.create(
            owner=self.owner,
            warehouse=self.warehouse,
            task_no="INV-ROLLBACK-PICK",
            task_type=WmsTask.TaskType.PICK,
            status=WmsTask.Status.COMPLETED,
            review_status=WmsTask.ReviewStatus.APPROVED,
            posting_status=WmsTask.PostingStatus.PENDING,
        )
        first_line = WmsTaskLine.objects.create(
            task=task,
            product=self.product,
            from_location=self.location,
            qty_plan=Decimal("2.000"),
            qty_done=Decimal("2.000"),
            status=WmsTaskLine.Status.COMPLETED,
        )
        second_line = WmsTaskLine.objects.create(
            task=task,
            product=self.product,
            from_location=second_location,
            qty_plan=Decimal("2.000"),
            qty_done=Decimal("2.000"),
            status=WmsTaskLine.Status.COMPLETED,
        )
        scans = [
            TaskScanLog.objects.create(
                owner=self.owner,
                task=task,
                task_line=line,
                product=self.product,
                location=location,
                qty_base_delta=Decimal("2.000000"),
                fp=f"inventory-rollback-{index}",
                scan_snapshot_rev=0,
            )
            for index, (line, location) in enumerate(
                ((first_line, self.location), (second_line, second_location)),
                start=1,
            )
        ]

        with self.assertRaisesMessage(
            ValidationError,
            "库存不足：出库数量超出当前账面库存",
        ):
            inventory_services.post_task(
                task=task,
                user=self.user,
                scans=scans,
                batch_no="INV-ROLLBACK",
            )

        first_detail.refresh_from_db()
        second_detail.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(first_detail.onhand_qty, Decimal("3.0000"))
        self.assertEqual(first_detail.allocated_qty, Decimal("2.0000"))
        self.assertEqual(second_detail.onhand_qty, Decimal("1.0000"))
        self.assertEqual(second_detail.allocated_qty, Decimal("0.0000"))
        self.assertEqual(task.posting_status, WmsTask.PostingStatus.PENDING)
        self.assertFalse(InventoryTransaction.objects.filter(src_id=task.pk).exists())
        self.assertFalse(InventorySummary.objects.filter(owner=self.owner).exists())
        self.assertFalse(PostingJournal.objects.filter(src_id=task.pk).exists())
        self.assertFalse(TaskScanLog.objects.filter(task=task, posted_at__isnull=False).exists())

    def test_tracking_repair_commands_export_and_apply_csv(self):
        tracked_product = Product.objects.create(
            owner=self.owner,
            code="SKU-TRACK",
            name="Tracked Product",
            sku="SKU-TRACK",
            base_uom=self.uom,
            volume=Decimal("0.100000"),
            price=Decimal("12.00"),
            batch_control=True,
            expiry_control=True,
            expiry_basis="MFG",
            shelf_life_days=30,
            expiry_warning_days=5,
        )
        detail = InventoryDetail.objects.create(
            owner=self.owner,
            product=tracked_product,
            warehouse=self.warehouse,
            location=self.location,
            onhand_qty=Decimal("2.0000"),
            allocated_qty=Decimal("0"),
            locked_qty=Decimal("0"),
            damaged_qty=Decimal("0"),
        )
        tx = InventoryTransaction.objects.create(
            tx_type=InvTxType.RECEIVE,
            owner=self.owner,
            product=tracked_product,
            warehouse=self.warehouse,
            location=self.location,
            qty_delta=Decimal("2.0000"),
            src_model="inventory.tests",
            src_id=2,
            src_line_id=2,
            src_no="INV-TX-2",
            posted_at="2026-04-02 10:00:00",
        )

        with tempfile.NamedTemporaryFile(
            "w+",
            newline="",
            suffix=".csv",
            encoding="utf-8-sig",
        ) as export_file:
            out = StringIO()
            call_command(
                "export_inventory_tracking_repair_template",
                export_file.name,
                "--owner",
                str(self.owner.id),
                stdout=out,
            )
            export_file.seek(0)
            rows = list(csv.DictReader(export_file))

        self.assertEqual(len(rows), 2)
        self.assertEqual({row["source"] for row in rows}, {"detail", "transaction"})

        with tempfile.NamedTemporaryFile("w+", newline="", suffix=".csv") as repair_file:
            writer = csv.DictWriter(repair_file, fieldnames=rows[0].keys())
            writer.writeheader()
            for row in rows:
                row["new_batch_no"] = "LOT-202604"
                row["new_production_date"] = "2026-04-01"
                row["new_expiry_date"] = "2026-05-01"
                writer.writerow(row)
            repair_file.flush()

            out = StringIO()
            call_command(
                "apply_inventory_tracking_repairs",
                repair_file.name,
                stdout=out,
            )

        detail.refresh_from_db()
        tx.refresh_from_db()
        self.assertEqual(detail.batch_no, "LOT-202604")
        self.assertEqual(detail.production_date.isoformat(), "2026-04-01")
        self.assertEqual(detail.expiry_date.isoformat(), "2026-05-01")
        self.assertEqual(tx.batch_no, "LOT-202604")
        self.assertEqual(tx.production_date.isoformat(), "2026-04-01")
        self.assertEqual(tx.expiry_date.isoformat(), "2026-05-01")

    def test_tracking_repair_keeps_open_fifo_layer_attached_to_verified_stock(self):
        from allapp.inventory.fifo import consume_fifo, create_receipt_layer
        from allapp.inventory.tracking_cleanup import (
            collect_inventory_tracking_gap_rows,
            export_inventory_tracking_gap_rows,
        )

        self.owner.require_batch_traceability = True
        self.owner.save()
        detail = InventoryDetail.objects.create(
            owner=self.owner,
            product=self.product,
            warehouse=self.warehouse,
            location=self.location,
            production_date=datetime.date(2031, 3, 6),
            expiry_date=datetime.date(2031, 4, 5),
            onhand_qty=2,
        )
        dims = dict(
            owner_id=self.owner.pk,
            warehouse_id=self.warehouse.pk,
            product_id=self.product.pk,
            location_id=self.location.pk,
        )
        layer, _ = create_receipt_layer(
            **dims,
            quantity=2,
            source_type="LEGACY_OPENING",
            source_id=detail.pk,
            expiry_date=detail.expiry_date,
            unit_cost=7,
            cost_currency="CNY",
        )
        rows = collect_inventory_tracking_gap_rows(owner_id=self.owner.pk)
        rows[0]["new_batch_no"] = "  0008a "
        with tempfile.NamedTemporaryFile(suffix=".csv") as template:
            export_inventory_tracking_gap_rows(rows, template.name)
            call_command("apply_inventory_tracking_repairs", template.name, stdout=StringIO())
        detail.refresh_from_db()
        layer.refresh_from_db()
        self.assertEqual((detail.batch_no, layer.batch_no), ("0008A", "0008A"))
        self.assertEqual((layer.unit_cost, layer.original_qty), (7, 2))
        used = consume_fifo(**dims, quantity=2, batch_no="0008A", expiry_date=detail.expiry_date)
        self.assertEqual(used, [{"layer_id": layer.pk, "quantity": 2}])

    def test_fifo_repair_requires_consistent_evidence_for_all_open_locations(self):
        from allapp.inventory.fifo import create_receipt_layer, move_layer_quantity
        from allapp.inventory.tracking_cleanup import (
            collect_inventory_tracking_gap_rows,
            export_inventory_tracking_gap_rows,
        )

        self.product.expiry_control = False
        self.product.save()
        target = Location.objects.create(warehouse=self.warehouse, code="SWINV1-01-01-02")
        scope = dict(
            owner_id=self.owner.pk, warehouse_id=self.warehouse.pk, product_id=self.product.pk
        )
        for loc in (self.location, target):
            InventoryDetail.objects.create(**scope, location=loc, onhand_qty=1)
        layer, _ = create_receipt_layer(
            **scope,
            location_id=self.location.pk,
            quantity=2,
            source_type="TEST",
            source_id=1,
        )
        move_layer_quantity(
            layer_id=layer.pk,
            from_location_id=self.location.pk,
            to_location_id=target.pk,
            quantity=1,
        )
        rows = collect_inventory_tracking_gap_rows(
            owner_id=self.owner.pk, preview_batch_requirement=True
        )
        self.assertEqual(len(rows), 2)
        rows[0]["new_batch_no"] = "LOT-1"
        with tempfile.NamedTemporaryFile(suffix=".csv") as template:
            for second, error in (("", "其他库位"), ("LOT-2", "追溯信息冲突")):
                rows[1]["new_batch_no"] = second
                export_inventory_tracking_gap_rows(rows, template.name)
                with self.assertRaisesMessage(CommandError, error):
                    call_command(
                        "apply_inventory_tracking_repairs", template.name, stdout=StringIO()
                    )
                self.assertEqual(InventoryDetail.objects.filter(**scope, batch_no="").count(), 2)
                layer.refresh_from_db()
                self.assertEqual(layer.batch_no, "")
            rows[1]["new_batch_no"] = "LOT-1"
            export_inventory_tracking_gap_rows(rows, template.name)
            call_command("apply_inventory_tracking_repairs", template.name, stdout=StringIO())
        layer.refresh_from_db()
        self.assertEqual(layer.batch_no, "LOT-1")
        self.assertEqual(InventoryDetail.objects.filter(**scope, batch_no="LOT-1").count(), 2)

    def test_tracking_repair_command_rejects_stale_template(self):
        self.owner.require_batch_traceability = True
        self.owner.save()
        tracked_product = Product.objects.create(
            owner=self.owner,
            code="SKU-TRACK-STALE",
            name="Tracked Product Stale",
            sku="SKU-TRACK-STALE",
            base_uom=self.uom,
            volume=Decimal("0.100000"),
            price=Decimal("12.00"),
            batch_control=True,
            expiry_control=False,
        )
        detail = InventoryDetail.objects.create(
            owner=self.owner,
            product=tracked_product,
            warehouse=self.warehouse,
            location=self.location,
            onhand_qty=Decimal("1.0000"),
            allocated_qty=Decimal("0"),
            locked_qty=Decimal("0"),
            damaged_qty=Decimal("0"),
        )
        tx = InventoryTransaction.objects.create(
            tx_type=InvTxType.RECEIVE,
            owner=self.owner,
            product=tracked_product,
            warehouse=self.warehouse,
            location=self.location,
            qty_delta=Decimal("1.0000"),
            src_model="inventory.tests",
            src_id=3,
            src_line_id=3,
            src_no="INV-TX-3",
            posted_at="2026-04-02 11:00:00",
        )

        with tempfile.NamedTemporaryFile(
            "w+",
            newline="",
            suffix=".csv",
            encoding="utf-8-sig",
        ) as export_file:
            call_command(
                "export_inventory_tracking_repair_template",
                export_file.name,
                "--owner",
                str(self.owner.id),
            )
            export_file.seek(0)
            rows = list(csv.DictReader(export_file))

        detail.batch_no = "MANUAL-FIXED"
        detail.save()

        with tempfile.NamedTemporaryFile(
            "w+",
            newline="",
            suffix=".csv",
            encoding="utf-8-sig",
        ) as repair_file:
            writer = csv.DictWriter(repair_file, fieldnames=rows[0].keys())
            writer.writeheader()
            for row in rows:
                row["new_batch_no"] = "LOT-STALE"
                writer.writerow(row)
            repair_file.flush()

            with self.assertRaisesMessage(CommandError, "current value does not match database"):
                call_command("apply_inventory_tracking_repairs", repair_file.name)

        detail.refresh_from_db()
        tx.refresh_from_db()
        self.assertEqual(detail.batch_no, "MANUAL-FIXED")
        self.assertEqual(tx.batch_no, "")

    def test_tracking_repairs_fix_reversed_dates_without_inventing_optional_lots(self):
        from allapp.inventory.tracking_cleanup import (
            build_inventory_tracking_business_reply_rows,
            collect_inventory_tracking_gap_rows,
            export_inventory_tracking_gap_rows,
        )

        self.product.expiry_control = False
        self.product.batch_control = True
        self.product.save()
        dimensions = dict(
            owner=self.owner,
            product=self.product,
            warehouse=self.warehouse,
            location=self.location,
        )
        detail = InventoryDetail.objects.create(**dimensions, onhand_qty=1)
        tx = InventoryTransaction.objects.create(
            **dimensions,
            tx_type=InvTxType.RECEIVE,
            qty_delta=1,
            src_model="test.tracking",
            src_id=9,
            src_line_id=9,
            posted_at=datetime.datetime(2026, 12, 13, 10, 0),
        )
        self.assertEqual(collect_inventory_tracking_gap_rows(owner_id=self.owner.pk), [])
        for obj in (detail, tx):
            type(obj).objects.filter(pk=obj.pk).update(
                production_date=datetime.date(2026, 12, 5), expiry_date=datetime.date(2026, 12, 4)
            )
        rows = collect_inventory_tracking_gap_rows(owner_id=self.owner.pk)
        self.assertEqual([row["source"] for row in rows], ["detail", "transaction"])
        self.assertEqual({row["problems"] for row in rows}, {"expiry_before_production_date"})
        reply = build_inventory_tracking_business_reply_rows(rows)[0]
        self.assertEqual(reply["need_batch_no"], "N")
        self.assertEqual((reply["need_production_date"], reply["need_expiry_date"]), ("Y", "Y"))
        with tempfile.NamedTemporaryFile(suffix=".csv") as template:
            rows[0]["new_expiry_date"] = "2026-12-31"
            rows[1]["new_expiry_date"] = "2026-12-01"
            export_inventory_tracking_gap_rows(rows, template.name)
            with self.assertRaisesMessage(CommandError, "有效期不得早于生产日期"):
                call_command("apply_inventory_tracking_repairs", template.name)
            detail.refresh_from_db()
            self.assertEqual(detail.expiry_date, datetime.date(2026, 12, 4))
            rows[1]["new_expiry_date"] = "2026-12-31"
            export_inventory_tracking_gap_rows(rows, template.name)
            call_command("apply_inventory_tracking_repairs", template.name)
        self.assertEqual(collect_inventory_tracking_gap_rows(owner_id=self.owner.pk), [])
        self.product.batch_control = False
        self.product.save()
        self.owner.require_batch_traceability = True
        self.owner.save()
        gaps = collect_inventory_tracking_gap_rows(owner_id=self.owner.pk)
        self.assertEqual([row["problems"] for row in gaps], ["missing_batch_no"] * 2)

    def test_business_reply_sheet_can_merge_back_into_repair_template(self):
        tracked_product = Product.objects.create(
            owner=self.owner,
            code="SKU-TRACK-REPLY",
            name="Tracked Product Reply",
            sku="SKU-TRACK-REPLY",
            base_uom=self.uom,
            volume=Decimal("0.100000"),
            price=Decimal("12.00"),
            batch_control=True,
            expiry_control=True,
            expiry_basis="MFG",
            shelf_life_days=30,
            expiry_warning_days=5,
        )
        detail = InventoryDetail.objects.create(
            owner=self.owner,
            product=tracked_product,
            warehouse=self.warehouse,
            location=self.location,
            onhand_qty=Decimal("3.0000"),
            allocated_qty=Decimal("0"),
            locked_qty=Decimal("0"),
            damaged_qty=Decimal("0"),
        )
        tx = InventoryTransaction.objects.create(
            tx_type=InvTxType.RECEIVE,
            owner=self.owner,
            product=tracked_product,
            warehouse=self.warehouse,
            location=self.location,
            qty_delta=Decimal("3.0000"),
            src_model="inventory.tests",
            src_id=4,
            src_line_id=4,
            src_no="INV-TX-4",
            posted_at="2026-04-02 12:00:00",
        )

        with (
            tempfile.NamedTemporaryFile(
                "w+",
                newline="",
                suffix=".csv",
                encoding="utf-8-sig",
            ) as template_file,
            tempfile.NamedTemporaryFile(
                "w+",
                newline="",
                suffix=".csv",
                encoding="utf-8-sig",
            ) as reply_file,
            tempfile.NamedTemporaryFile(
                "w+",
                newline="",
                suffix=".csv",
                encoding="utf-8-sig",
            ) as merged_file,
        ):
            call_command(
                "export_inventory_tracking_repair_template",
                template_file.name,
                "--owner",
                str(self.owner.id),
            )
            call_command(
                "export_inventory_tracking_business_reply_sheet",
                template_file.name,
                reply_file.name,
            )

            reply_file.seek(0)
            reply_rows = list(csv.DictReader(reply_file))
            self.assertEqual(len(reply_rows), 1)
            reply_rows[0]["business_confirmed_batch_no"] = "LOT-REPLY-1"
            reply_rows[0]["business_confirmed_production_date"] = "2026-04-01"
            reply_rows[0]["business_confirmed_expiry_date"] = "2026-05-01"
            reply_rows[0]["evidence_source"] = "ERP"
            reply_rows[0]["confirmed_by"] = "ops_user"
            reply_rows[0]["confirmed_at"] = "2026-04-03"
            reply_rows[0]["remarks"] = "checked"

            reply_file.seek(0)
            reply_file.truncate()
            writer = csv.DictWriter(reply_file, fieldnames=reply_rows[0].keys())
            writer.writeheader()
            writer.writerows(reply_rows)
            reply_file.flush()

            call_command(
                "merge_inventory_tracking_business_reply",
                template_file.name,
                reply_file.name,
                "--output",
                merged_file.name,
            )

            merged_file.seek(0)
            merged_rows = list(csv.DictReader(merged_file))

            self.assertEqual(len(merged_rows), 2)
            self.assertEqual({row["new_batch_no"] for row in merged_rows}, {"LOT-REPLY-1"})
            self.assertEqual(
                {row["new_production_date"] for row in merged_rows},
                {"2026-04-01"},
            )
            self.assertEqual(
                {row["new_expiry_date"] for row in merged_rows},
                {"2026-05-01"},
            )
            self.assertTrue(all("confirmed_by=ops_user" in row["note"] for row in merged_rows))

            call_command("apply_inventory_tracking_repairs", merged_file.name)

        detail.refresh_from_db()
        tx.refresh_from_db()
        self.assertEqual(detail.batch_no, "LOT-REPLY-1")
        self.assertEqual(detail.production_date.isoformat(), "2026-04-01")
        self.assertEqual(detail.expiry_date.isoformat(), "2026-05-01")
        self.assertEqual(tx.batch_no, "LOT-REPLY-1")
        self.assertEqual(tx.production_date.isoformat(), "2026-04-01")
        self.assertEqual(tx.expiry_date.isoformat(), "2026-05-01")


class InventorySnapshotConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.owner = Owner.objects.create(name="Owner Snapshot C", code="OWSNPC")
        self.warehouse = Warehouse.objects.create(code="WHSNPC", name="Warehouse Snapshot C")
        self.subwarehouse = Subwarehouse.objects.create(
            warehouse=self.warehouse,
            code="SWSNPC",
            name="SW Snap C",
        )
        self.location = Location.objects.create(
            warehouse=self.warehouse,
            code="SWSNPC-01-01-01",
            name="Snapshot C Loc",
        )
        self.uom = ProductUom.objects.create(code="PCS-SNPC", name="件", is_active=True)
        self.product = Product.objects.create(
            owner=self.owner,
            code="SKU-SNPC",
            name="Snapshot Product C",
            sku="SKU-SNPC",
            base_uom=self.uom,
            volume=Decimal("0.100000"),
            price=Decimal("10.00"),
        )

    def test_generate_inventory_snapshot_for_date_is_serialized_under_concurrency(self):
        service_date = datetime.date(2026, 4, 3)
        InventoryDetail.objects.create(
            owner=self.owner,
            product=self.product,
            warehouse=self.warehouse,
            location=self.location,
            onhand_qty=Decimal("5.0000"),
            allocated_qty=Decimal("0"),
            locked_qty=Decimal("0"),
            damaged_qty=Decimal("0"),
        )

        payload_entered = threading.Event()
        release_payload = threading.Event()
        payload_calls = 0
        payload_lock = threading.Lock()
        results = [None, None]
        errors = []
        real_build_bootstrap_payloads = inventory_snapshot_services._build_bootstrap_payloads

        def fake_build_bootstrap_payloads(*args, **kwargs):
            nonlocal payload_calls
            with payload_lock:
                payload_calls += 1
                current_call = payload_calls
            if current_call == 1:
                payload_entered.set()
                if not release_payload.wait(timeout=5):
                    raise AssertionError("timed out waiting to release snapshot concurrent test")
            return real_build_bootstrap_payloads(*args, **kwargs)

        def invoke(index):
            close_old_connections()
            try:
                results[index] = generate_inventory_snapshot_for_date(
                    service_date,
                    owner_id=self.owner.id,
                    warehouse_id=self.warehouse.id,
                    bootstrap=True,
                )
            except BaseException as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        with mock.patch(
            "allapp.inventory.snapshot_services._build_bootstrap_payloads",
            side_effect=fake_build_bootstrap_payloads,
        ):
            thread1 = threading.Thread(target=invoke, args=(0,))
            thread1.start()
            self.assertTrue(payload_entered.wait(timeout=5))

            thread2 = threading.Thread(target=invoke, args=(1,))
            thread2.start()

            self.assertEqual(payload_calls, 1)
            self.assertTrue(thread2.is_alive())

            release_payload.set()
            thread1.join(timeout=5)
            thread2.join(timeout=5)

        if thread1.is_alive() or thread2.is_alive():
            self.fail("concurrent inventory snapshot threads did not finish")
        if errors:
            raise errors[0]

        self.assertEqual(payload_calls, 2)
        self.assertEqual(
            InventorySnapshotDaily.objects.filter(
                snapshot_date=service_date,
                owner=self.owner,
                warehouse=self.warehouse,
            ).count(),
            1,
        )
        snapshot = InventorySnapshotDaily.objects.get(
            snapshot_date=service_date,
            owner=self.owner,
            warehouse=self.warehouse,
            location=self.location,
            product=self.product,
        )
        self.assertEqual(snapshot.onhand_qty, Decimal("5.0000"))
        self.assertEqual(results[0]["rows_created"], 1)
        self.assertEqual(results[1]["rows_created"], 1)
