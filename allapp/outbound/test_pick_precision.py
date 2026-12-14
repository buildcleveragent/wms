"""A sellable quantity can be split across four-place inventory layers."""

from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase

from allapp.baseinfo.models import OwnerWarehouseBinding
from allapp.inventory.models import InventoryDetail, InventorySummary, InventoryTransaction
from allapp.salesapp import tests as sale
from allapp.salesapp.models import SaleMiniOrderMapping
from allapp.tasking.models import TaskAssignment, TaskScanLog, WmsTask
from allapp.tasking.serializers import WmsTaskLineSerializer

from .services import confirm_warehouse_order
from .test_physical_review import PhysicalReviewFixture


class SplitLotPickTests(PhysicalReviewFixture, TestCase):
    setUp = sale.SaleMiniApiTests.setUp
    checkout_payload = sale.SaleMiniApiTests.checkout_payload

    def start_pick(self, first="0.5005"):
        first = Decimal(first)
        self.quantities = {"A": first, "B": 1 - first}
        stock = InventoryDetail.objects.get(product=self.product)
        stock.batch_no = "A"
        stock.onhand_qty = first
        stock.save()
        InventoryDetail.objects.create(
            owner=self.owner,
            warehouse=self.warehouse,
            product=self.product,
            location=self.location,
            batch_no="B",
            base_unit=self.uom.code,
            onhand_qty=1 - first,
        )
        OwnerWarehouseBinding.objects.get_or_create(owner=self.owner, warehouse=self.warehouse)
        manager = get_user_model().objects.create_superuser(
            username="split-lot-manager", warehouse=self.warehouse
        )
        payload = self.checkout_payload()
        payload["lines"][0]["qty"] = "1.000"
        response = self.client.post(
            "/api/sale-mini/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=uuid4().hex
        )
        self.assertEqual(response.status_code, 201, response.data)
        mapping = SaleMiniOrderMapping.objects.get(pk=response.data["mapping_id"])
        self.order, task = confirm_warehouse_order(mapping.outbound_order, by_user=manager)
        picker = self.operator("split-lot-picker", warehouse=self.warehouse)
        TaskAssignment.objects.create(task=task, assignee=picker)
        self.client.force_authenticate(picker)
        self.url = f"/api/pda/pick-tasks/{task.pk}/"
        self.assertEqual(
            dict(
                InventoryDetail.objects.filter(product=self.product).values_list(
                    "batch_no", "allocated_qty"
                )
            ),
            self.quantities,
        )
        return task

    def adjust(self, line_id, qty, seq):
        return self.client.post(
            self.url + "adjust-line-qty/",
            {"line_id": line_id, "final_qty_done": qty, "client_seq": seq},
            format="json",
        )

    def scan(self, qty, seq):
        return self.client.post(
            self.url + "scan/",
            {"barcode": self.product.sku, "qty": qty, "client_seq": seq},
            format="json",
        )

    def assert_review_and_issue(self, task):
        submitted = self.client.post(self.url + "create-review-task/")
        self.assertEqual(submitted.status_code, 200, submitted.data)
        reviewer = self.operator("split-lot-reviewer", warehouse=self.warehouse)
        self.client.force_authenticate(reviewer)
        context = self.context(task)
        self.assertEqual(context.status_code, 200, context.data)
        self.assertEqual(len(context.data["lines"]), 2)
        self.assertEqual(Decimal(context.data["quantity_totals"][0]["qty_done"]), 1)
        for line in context.data["lines"]:
            (detail,) = line["picking_details"]
            expected = self.quantities[detail["lot_no"]]
            self.assertEqual(Decimal(detail["qty"]), expected)
            self.assertEqual(Decimal(line["qty_plan"]), expected)
            self.assertEqual(Decimal(line["qty_done"]), expected)
        for _ in range(2):
            posted = self.post_review(task)
            self.assertEqual(posted.status_code, 200, posted.data)
        if self.product.pack_requirement == "BOX":
            self.complete_work("PACK")
        self.complete_work("DISPATCH")
        self.order.refresh_from_db()
        self.assertTrue(self.order.is_closed)
        self.assertCountEqual(
            InventoryTransaction.objects.filter(product=self.product, tx_type="ISSUE").values_list(
                "batch_no", "qty_delta"
            ),
            [(lot, -qty) for lot, qty in self.quantities.items()],
        )
        self.assertEqual(
            InventoryDetail.objects.filter(
                product=self.product, onhand_qty=0, allocated_qty=0, available_qty=0
            ).count(),
            2,
        )
        summary = InventorySummary.objects.get(product=self.product)
        self.assertEqual(
            (summary.onhand_qty, summary.allocated_qty, summary.available_qty), (0, 0, 0)
        )

    def complete_work(self, kind):
        work = WmsTask.objects.get(task_type=kind, source_pk=str(self.order.pk))
        url = f"/api/tasking/tasks/{work.pk}/"
        claimed = self.client.post(url + "claim/")
        self.assertEqual(claimed.status_code, 200, claimed.data)
        detail = self.client.get(url + "outbound-work/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertCountEqual(
            [Decimal(row["qty_plan"]) for row in detail.data["lines"]], self.quantities.values()
        )
        for row in detail.data["lines"]:
            source = {"barcode": self.product.sku} if kind == "PACK" else {"line_id": row["id"]}
            payload = {**source, "qty": row["qty_plan"], "client_seq": uuid4().hex}
            for retry in (False, True):
                result = self.client.post(url + "scan/", payload, format="json")
                self.assertEqual(result.status_code, 200, result.data)
                self.assertEqual(result.data["idempotent"], retry)
                self.assertEqual(result.data["qty_done"], Decimal(row["qty_plan"]))
        done = self.client.post(url + "complete/")
        self.assertEqual(done.status_code, 200, done.data)

    def test_mall_order_can_be_picked_from_displayed_quantities_and_corrected_exactly(self):
        task = self.start_pick()
        response = self.client.get(self.url + "lines/")
        self.assertEqual(response.status_code, 200, response.data)
        lines = {row["source_inventory"]["batch_no"]: row for row in response.data}
        self.assertEqual(lines["A"]["qty_plan"], "0.5005")
        self.assertEqual(lines["B"]["qty_plan"], "0.4995")
        self.assertEqual(self.adjust(lines["A"]["id"], "0.5000", "partial").status_code, 200)
        for lot, row in lines.items():
            result = self.adjust(row["id"], row["qty_plan"], lot)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["qty_done"], self.quantities[lot])
            retry = self.adjust(row["id"], row["qty_plan"], lot)
            self.assertTrue(retry.data["idempotent"])
            saved = WmsTaskLineSerializer(task.lines.get(pk=row["id"])).data
            self.assertEqual(saved["qty_done"], row["qty_plan"])
        line_id = lines["A"]["id"]
        self.assertEqual(self.adjust(line_id, "0.5004", "A").status_code, 400)
        self.assertEqual(self.adjust(line_id, "0.5004", "correct").status_code, 200)
        self.assertEqual(self.client.post(self.url + "create-review-task/").status_code, 400)
        self.assertEqual(self.adjust(line_id, "0.5005", "finish").status_code, 200)
        self.assertEqual(
            list(
                TaskScanLog.objects.filter(task=task, lot_no="A")
                .order_by("id")
                .values_list("qty_base_delta", flat=True)
            ),
            [Decimal("0.5000"), Decimal("0.0005"), Decimal("-0.0001"), Decimal("0.0001")],
        )
        self.assert_review_and_issue(task)

    def test_scan_and_retry_keep_the_fourth_digit_on_the_original_batch(self):
        self.product.pack_requirement = "BOX"
        self.product.save(update_fields=["pack_requirement"])
        task = self.start_pick("0.5004")
        for lot, qty in self.quantities.items():
            result = self.scan(str(qty), lot)
            self.assertEqual(result.status_code, 200, result.data)
            scan = TaskScanLog.objects.get(pk=result.data["scan_id"])
            self.assertEqual((scan.lot_no, scan.qty_aux, scan.qty_base_delta), (lot, qty, qty))
            retry = self.scan(str(qty), lot)
            self.assertEqual(retry.status_code, 200, retry.data)
            self.assertTrue(retry.data["idempotent"])
            self.assertEqual(retry.data["scan_id"], scan.pk)
        self.assertEqual(TaskScanLog.objects.filter(task=task).count(), 2)
        self.assert_review_and_issue(task)

    def test_invalid_or_excess_precision_never_changes_pick_progress(self):
        task = self.start_pick()
        line = task.lines.get(qty_plan=Decimal("0.5005"))
        for qty in ("0.50051", "0.5006", "-0.0001", "NaN", "0.00001"):
            with self.subTest(qty=qty):
                self.assertEqual(self.adjust(line.pk, qty, "invalid").status_code, 400)
                self.assertEqual(self.scan(qty, "invalid").status_code, 400)
        self.assertEqual(self.scan(0, "zero").status_code, 400)
        with patch("allapp.tasking.services._resolver") as resolver:
            resolver.return_value.return_value = {"product_id": self.product.pk, "pack_qty": "0.5"}
            self.assertEqual(self.scan("0.0001", "too-small").status_code, 400)
        self.assertFalse(TaskScanLog.objects.filter(task=task).exists())
        self.assertFalse(task.lines.exclude(qty_done=0).exists())
        self.assertFalse(InventoryTransaction.objects.filter(product=self.product).exists())
