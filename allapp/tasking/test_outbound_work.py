"""Operator paths from a real posted PICK through PACK and DISPATCH."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from allapp.inbound.customer_return_services import allowance
from allapp.inventory.models import InventoryTransaction, PostingJournal
from allapp.inventory.services import post_task
from allapp.locations.models import Warehouse
from allapp.outbound import services as outbound_services
from allapp.outbound.models import OutboundOrder
from allapp.outbound.test_physical_review import PhysicalReviewFixture
from allapp.tasking.models import TaskAssignment, TaskScanLog, WmsTask

ROOT = "/api/tasking/tasks/"


class OutboundWorkFixture(PhysicalReviewFixture):
    pack_required = True

    def prepared(self, **kwargs):
        order = super().prepared(**kwargs)
        if self.pack_required:
            order.lines.update(pack_requirement="BOX")
        return order

    def released(self):
        pick = self.ready_pick()
        result = self.post_review(pick)
        self.assertEqual(result.status_code, 200, result.data)
        self.operator_user = self.operator("shipping-operator")
        self.client.force_authenticate(self.operator_user)
        self.ship_order = OutboundOrder.objects.get(pk=pick.source_pk)
        self.initial_tx_count = InventoryTransaction.objects.count()
        return WmsTask.objects.get(task_type="PACK" if self.pack_required else "DISPATCH")

    def queue_work(self, kind):
        return self.client.get(ROOT + "outbound-work/", {"task_type": kind})

    def post_work(self, task, action, **data):
        return self.client.post(f"{ROOT}{task.pk}/{action}/", data, format="json")

    def split_work(self):
        # Part of the reviewed order travels directly, the rest goes via PACK.
        pack = self.released()
        pack.lines.update(qty_plan=Decimal("1.125"))
        line = pack.lines.get()
        direct = outbound_services._create_workflow_task(
            task_type="DISPATCH",
            order=self.ship_order,
            group_no=self.review.task_no,
            payload=[
                dict(
                    order_line_id=line.src_id,
                    product_id=line.product_id,
                    from_location_id=line.from_location_id,
                    qty=1,
                )
            ],
            by_user=self.reviewer,
        )
        return pack, direct

    def fill(self, task):
        self.assertEqual(self.post_work(task, "claim").status_code, 200)
        line = task.lines.get()
        saved = self.post_work(
            task, "scan", line_id=line.pk, qty=format(line.qty_plan, ".3f"), client_seq="entry"
        )
        self.assertEqual(saved.status_code, 200, saved.data)

    def unchanged_stock(self):
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.onhand_qty, Decimal("7.875"))
        self.assertEqual(InventoryTransaction.objects.count(), self.initial_tx_count)


class OutboundWorkTests(OutboundWorkFixture, TestCase):
    def test_operator_claim_scan_complete_and_close_without_second_issue(self):
        task = self.released()
        for kind in ("PACK", "DISPATCH"):
            if kind == "DISPATCH":
                task = WmsTask.objects.get(task_type=kind)
            queue = self.queue_work(kind)
            self.assertEqual(queue.status_code, 200, queue.data)
            self.assertEqual(queue.data["count"], 1)
            row = queue.data["results"][0]
            self.assertEqual(row["id"], task.pk)
            self.assertEqual(row["ref_no"], self.ship_order.order_no)
            self.assertFalse(row["is_mine"])
            url = f"{ROOT}{task.pk}/outbound-work/"
            detail = self.client.get(url)
            self.assertEqual(detail.status_code, 200, detail.data)
            self.assertTrue(detail.data["can_claim"])
            self.assertEqual(detail.data["lines"][0]["product_code"], self.product.code)
            self.assertEqual(detail.data["lines"][0]["unit"], self.uom.name)
            scan = dict(barcode=self.product.sku, qty="2.125", client_seq=f"scan-{kind}")
            self.assertEqual(self.post_work(task, "scan", **scan).status_code, 403)
            for _ in range(2):
                claimed = self.post_work(task, "claim")
                self.assertEqual(claimed.status_code, 200, claimed.data)
                self.assertEqual(claimed.data["status"], "IN_PROGRESS")
                self.assertTrue(claimed.data["is_mine"])
            self.assertEqual(task.assignments.count(), 1)
            self.assertEqual(self.post_work(task, "complete").status_code, 400)
            for repeat in (False, True):
                recorded = self.post_work(task, "scan", **scan)
                self.assertEqual(recorded.status_code, 200, recorded.data)
                self.assertEqual(recorded.data["idempotent"], repeat)
            self.assertEqual(task.lines.get().qty_done, Decimal("2.125"))
            self.assertEqual(task.scan_logs.count(), 1)
            for _ in range(2):
                done = self.post_work(task, "complete")
                self.assertEqual(done.status_code, 200, done.data)
                self.assertEqual(done.data["status"], "COMPLETED")
            self.assertFalse(task.assignments.filter(finished_at=None).exists())
            self.assertEqual(self.queue_work(kind).data["count"], 0)
            self.ship_order.refresh_from_db()
            self.assertEqual(self.ship_order.is_closed, kind == "DISPATCH")
            return_line = allowance(self.ship_order)[0][0]
            self.assertEqual(return_line["can_apply"], kind == "DISPATCH")
            self.assertEqual(
                Decimal(return_line["available_qty"]), Decimal("2.125") if kind == "DISPATCH" else 0
            )
            self.unchanged_stock()

    def test_dispatch_accepts_empty_tracking_and_replays_like_omitted_fields(self):
        self.pack_required = False
        task = self.released()
        self.assertEqual(self.post_work(task, "claim").status_code, 200)
        for entry in (
            {"line_id": task.lines.get().pk, "qty": "1.125", "client_seq": "manual"},
            {"barcode": self.product.code, "qty": "1", "client_seq": "scan"},
        ):
            result = self.post_work(
                task, "scan", **entry, lot_no=None, serial_no=" \t", expiry_date=""
            )
            self.assertEqual(result.status_code, 200, result.data)
            replay = self.post_work(task, "scan", **entry)
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertTrue(replay.data["idempotent"])
        self.assertEqual(task.scan_logs.count(), 2)
        self.assertEqual(self.post_work(task, "complete").status_code, 200)
        self.unchanged_stock()

    def test_no_pack_manual_entry_is_exact_and_rejects_bad_scans(self):
        self.pack_required = False
        task = self.released()
        self.assertEqual(self.queue_work("PACK").data["count"], 0)
        self.assertEqual(self.post_work(task, "claim").status_code, 200)
        line = task.lines.get()
        for changes in [
            {"qty": "0"},
            {"qty": "-1"},
            {"qty": "NaN"},
            {"qty": "0.00001"},
            {"qty": 3},
            {"line_id": self.review.lines.get().pk},
            {"location_id": self.loc.pk + 100},
        ]:
            data = {"line_id": line.pk, "qty": "1", "client_seq": "invalid", **changes}
            response = self.post_work(task, "scan", **data)
            self.assertEqual(response.status_code, 400, response.data)
        for code in ("UNKNOWN-SKU", self.product.code + "*0"):
            result = self.post_work(task, "scan", barcode=code, qty="1", client_seq="unknown")
            self.assertEqual(result.status_code, 400, result.data)
        self.assertFalse(task.scan_logs.exists())
        self.assertEqual(task.lines.get().qty_done, 0)
        for qty, key in (("1.125", "a"), ("1.125", "a"), ("1", "b")):
            result = self.post_work(task, "scan", line_id=line.pk, qty=qty, client_seq=key)
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(task.scan_logs.filter(method="MANUAL", source="PDA").count(), 2)
        changed = self.post_work(task, "scan", line_id=line.pk, qty="0.5", client_seq="a")
        self.assertEqual(changed.status_code, 400)
        self.assertEqual(self.post_work(task, "complete").status_code, 200)
        self.ship_order.refresh_from_db()
        self.assertTrue(self.ship_order.is_closed)
        self.unchanged_stock()

    def test_mixed_order_can_dispatch_direct_goods_before_packing_other_goods(self):
        pack, direct = self.split_work()
        self.fill(direct)
        completed = self.post_work(direct, "complete")
        self.assertEqual(completed.status_code, 200, completed.data)
        self.ship_order.refresh_from_db()
        self.assertFalse(self.ship_order.is_closed)
        self.fill(pack)
        self.assertEqual(self.post_work(pack, "complete").status_code, 200)
        last = WmsTask.objects.get(task_type="DISPATCH", task_group_no=pack.task_no)
        self.fill(last)
        self.assertEqual(self.post_work(last, "complete").status_code, 200)
        self.ship_order.refresh_from_db()
        self.assertTrue(self.ship_order.is_closed)
        self.unchanged_stock()

    def test_board_links_to_work_and_cannot_issue_reviewed_stock_again(self):
        self.pack_required = False
        task = self.released()
        line = task.lines.get()
        client = Client()
        client.force_login(self.operator_user)
        url = reverse("op:task_detail", args=[task.pk])
        detail = client.get(reverse("tasking_console:task_detail", args=[task.pk]))
        self.assertContains(detail, url)
        for name in ["tasking_console:task_line_work", "op:line_detail"]:
            response = client.get(reverse(name, args=[line.pk]))
            self.assertRedirects(response, f"{url}?line={line.pk}")
        self.assertFalse(task.assignments.exists())
        claim = client.post(reverse("tasking_console:task_claim", args=[task.pk]))
        self.assertEqual(claim.status_code, 200)
        self.assertTrue(claim.json()["ok"])
        self.assertEqual(claim.json()["data"]["status"], "IN_PROGRESS")
        self.assertEqual(
            client.post(
                reverse("op:line_detail", args=[line.pk]), {"line-qty_done": "2.125"}
            ).status_code,
            403,
        )
        self.assertEqual(task.lines.get().qty_done, 0)
        self.fill(task)
        old_post = client.post(reverse("tasking_console:task_post", args=[task.pk]))
        self.assertEqual(old_post.status_code, 400)
        self.assertFalse(
            PostingJournal.objects.filter(src_model="WmsTask", src_id=task.pk).exists()
        )
        done = client.post(url + "post/", {"confirm": "on"}, follow=True)
        self.assertContains(done, "发运已完成")
        self.ship_order.refresh_from_db()
        self.assertTrue(self.ship_order.is_closed)
        # Even an approved but unposted standard DISPATCH must not go through ISSUE.
        WmsTask.objects.filter(pk=task.pk).update(
            posting_status="PENDING", posted_at=None, posted_by=None
        )
        task.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, "发运"):
            post_task(task=task, user=self.operator_user, scans=list(task.scan_logs.all()))
        self.unchanged_stock()

    def test_legacy_barcode_defaults_to_one_and_replays_are_not_new_scans(self):
        task = self.released()
        self.assertEqual(self.post_work(task, "claim").status_code, 200)
        for count in (None, "1.0"):
            data = {"barcode": self.product.sku}
            if count is not None:
                data["qty"] = count
            result = self.post_work(task, "scan", **data)
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(task.lines.get().qty_done, 1)
        self.assertEqual(task.scan_logs.count(), 1)
        self.unchanged_stock()

    def test_existing_assignments_without_acceptance_time_can_be_finished(self):
        pack = self.released()
        for kind in ("PACK", "DISPATCH"):
            task = pack if kind == "PACK" else WmsTask.objects.get(task_type=kind)
            assignment = TaskAssignment.objects.create(
                task=task,
                assignee=self.operator_user,
                line=task.lines.get() if kind == "DISPATCH" else None,
            )
            row = self.queue_work(kind).data["results"][0]
            self.assertTrue(row["is_mine"])
            self.assertFalse(row["can_claim"])
            self.fill(task)
            self.assertEqual(self.post_work(task, "complete").status_code, 200)
            assignment.refresh_from_db()
            self.assertIsNotNone(assignment.accepted_at)
            self.assertGreaterEqual(assignment.finished_at, assignment.accepted_at)
        self.unchanged_stock()

    def test_partial_or_shared_line_assignment_is_not_permission_for_whole_task(self):
        task = self.released()
        first = task.lines.get()
        task.lines.update(qty_plan=Decimal("1.125"))
        second = task.lines.create(
            product=first.product,
            from_location=first.from_location,
            qty_plan=1,
            status="RELEASED",
            src_model=first.src_model,
            src_id=first.src_id,
        )
        TaskAssignment.objects.create(task=task, line=first, assignee=self.operator_user)
        for shared in (False, True):
            if shared:
                TaskAssignment.objects.create(
                    task=task, line=second, assignee=self.operator("worker-other-line")
                )
            self.assertEqual(self.queue_work("PACK").data["count"], 0)
            self.assertEqual(self.post_work(task, "claim").status_code, 403)
            self.assertEqual(
                self.post_work(task, "scan", barcode=self.product.sku).status_code, 403
            )
            self.assertEqual(self.post_work(task, "complete").status_code, 403)
        self.assertFalse(task.scan_logs.exists())
        self.unchanged_stock()

    def test_foreign_or_taken_task_is_not_a_work_item(self):
        task = self.released()
        self.assertEqual(self.post_work(self.review, "claim").status_code, 404)
        self.assertEqual(self.queue_work("PICK").status_code, 400)
        self.assertEqual(self.post_work(task, "claim").status_code, 200)
        other_wh = Warehouse.objects.create(code="SHIP-OTHER", name="异地仓")
        for operator in [self.operator("other-worker"), self.operator("foreign", other_wh)]:
            self.client.force_authenticate(operator)
            self.assertEqual(self.queue_work("PACK").data["count"], 0)
            for action in ("claim", "scan", "complete"):
                self.assertEqual(self.post_work(task, action).status_code, 404)
        self.client.force_authenticate(self.sales)
        self.assertEqual(self.queue_work("PACK").status_code, 403)
        self.assertEqual(self.post_work(task, "claim").status_code, 403)
        self.assertFalse(task.scan_logs.exists())
        self.unchanged_stock()

    def test_console_stages_exact_values_saves_once_and_completes_both_tasks(self):
        task = self.released()
        client = Client()
        client.force_login(self.operator_user)
        for kind in ("PACK", "DISPATCH"):
            if kind == "DISPATCH":
                task = WmsTask.objects.get(task_type=kind)
            line = task.lines.get()
            url = f"/console/op/tasks/{task.pk}/"

            def post(action, **payload):
                response = client.post(url + action + "/", payload, HTTP_HX_REQUEST="true")
                self.assertEqual(response.status_code, 200)
                return response

            self.assertContains(client.get(url), 'step="0.0001"')
            post("manual", line_id=line.pk, qty="1.0255", expiry_date="20270101")
            post("scan", payload=f"L{line.pk};Q1.0995;EXP:20270101")
            entry = client.session["operator_sessions"][str(task.pk)][str(line.pk)]
            self.assertEqual((entry["qty"], entry["expiry_date"]), ("2.125", "2027-01-01"))
            self.assertContains(client.get(url), "2.125")
            post("post", confirm="on")
            self.assertEqual(task.lines.get().qty_done, 0)
            post("save", confirm="on")
            post("save", confirm="on")
            self.assertEqual(task.lines.get().qty_done, Decimal("2.125"))
            saved = TaskScanLog.objects.get(task=task, source="WEB")
            self.assertEqual(saved.exp_date.isoformat(), "2027-01-01")
            self.assertFalse(client.session["operator_sessions"].get(str(task.pk)))
            post("post", confirm="on")
            task.refresh_from_db()
            self.assertEqual(task.status, "COMPLETED")
            self.ship_order.refresh_from_db()
            self.assertEqual(self.ship_order.is_closed, kind == "DISPATCH")
            return_line = allowance(self.ship_order)[0][0]
            self.assertEqual(return_line["can_apply"], kind == "DISPATCH")
            self.assertEqual(
                Decimal(return_line["available_qty"]), Decimal("2.125") if kind == "DISPATCH" else 0
            )
            self.unchanged_stock()

    def test_multi_line_console_draft_rolls_back_and_saved_request_cannot_be_reapplied(self):
        task = self.released()
        first = task.lines.get()
        task.lines.update(qty_plan=Decimal("1.125"))
        second = task.lines.create(
            product=first.product,
            from_location=first.from_location,
            qty_plan=1,
            status="RELEASED",
            src_model=first.src_model,
            src_id=first.src_id,
        )
        client = Client()
        client.force_login(self.operator_user)
        url = reverse("op:task_detail", args=[task.pk])
        saved = {"confirm": "on"}
        for line, amount in [(first, "1"), (second, "1.5")]:
            client.post(url + "manual/", {"line_id": line.pk, "qty": amount})
        response = client.post(url + "save/", saved, follow=True)
        self.assertContains(response, "超过待完成数量")
        self.assertFalse(task.assignments.exists())
        self.assertFalse(task.scan_logs.exists())
        self.assertEqual(task.lines.filter(qty_done=0).count(), 2)
        self.assertEqual(len(client.session["operator_sessions"][str(task.pk)]), 2)
        client.post(url + "clear/")
        client.post(url + "manual/", {"line_id": first.pk, "qty": "0.5"})
        draft = client.session["operator_sessions"]
        for _ in range(2):
            session = client.session
            session["operator_sessions"] = draft
            session.save()
            response = client.post(url + "save/", saved, follow=True)
            self.assertContains(response, "已保存 1 行")
        first.refresh_from_db()
        self.assertEqual(first.qty_done, Decimal("0.5"))
        self.assertEqual(task.scan_logs.count(), 1)
        self.unchanged_stock()

    def test_console_invalid_or_excess_quantity_does_not_commit_or_clear_draft(self):
        task = self.released()
        client = Client()
        client.force_login(self.operator_user)
        line = task.lines.get()
        url = f"/console/op/tasks/{task.pk}/"
        for qty in ("0", "-1", "NaN", "bad", "1.00001", "1e99999"):
            result = client.post(
                url + "scan/", {"payload": f"L{line.pk};Q{qty}"}, HTTP_HX_REQUEST="true"
            )
            self.assertEqual(result.status_code, 200)
            self.assertFalse(client.session.get("operator_sessions", {}).get(str(task.pk)))
        client.post(url + "manual/", {"line_id": line.pk, "qty": "3"})
        client.post(url + "save/", {"confirm": "on"})
        self.assertFalse(task.assignments.exists())
        self.assertFalse(task.scan_logs.exists())
        self.assertEqual(task.lines.get().qty_done, 0)
        self.assertTrue(client.session["operator_sessions"][str(task.pk)])
        self.unchanged_stock()


class OutboundWorkConcurrencyTests(OutboundWorkFixture, TransactionTestCase):
    def test_only_one_worker_can_start_the_same_task(self):
        task = self.released()
        users = [self.operator_user, self.operator("worker-two")]
        barrier = Barrier(2)

        def claim(user):
            close_old_connections()
            try:
                api = APIClient()
                api.force_authenticate(user)
                barrier.wait(timeout=10)
                return api.post(f"{ROOT}{task.pk}/claim/").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, users))
        self.assertEqual(results.count(200), 1, results)
        self.assertTrue(set(results) <= {200, 400, 403, 404, 409}, results)
        self.assertEqual(TaskAssignment.objects.filter(task=task, finished_at=None).count(), 1)
        self.unchanged_stock()

    def test_parallel_dispatch_completions_close_one_order_without_double_issue(self):
        pack, direct = self.split_work()
        self.fill(pack)
        self.assertEqual(self.post_work(pack, "complete").status_code, 200)
        last = WmsTask.objects.get(task_type="DISPATCH", task_group_no=pack.task_no)
        for task in (direct, last):
            self.fill(task)
        barrier = Barrier(2)

        def complete(task):
            close_old_connections()
            try:
                api = APIClient()
                api.force_authenticate(self.operator_user)
                barrier.wait(timeout=10)
                return api.post(f"{ROOT}{task.pk}/complete/").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(complete, [direct, last]))
        self.assertEqual(results, [200, 200])
        self.ship_order.refresh_from_db()
        self.assertTrue(self.ship_order.is_closed)
        self.unchanged_stock()

    def test_concurrent_retry_only_applies_scan_once(self):
        task = self.released()
        self.assertEqual(self.post_work(task, "claim").status_code, 200)
        barrier = Barrier(2)

        def scan(_):
            close_old_connections()
            try:
                api = APIClient()
                api.force_authenticate(self.operator_user)
                barrier.wait(timeout=10)
                result = api.post(
                    f"{ROOT}{task.pk}/scan/",
                    {"barcode": self.product.sku, "qty": "1", "client_seq": "same-request"},
                    format="json",
                )
                self.assertEqual(result.status_code, 200, result.data)
                return result.data["idempotent"]
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(scan, range(2))), [False, True])
        self.assertEqual(task.scan_logs.count(), 1)
        self.assertEqual(task.lines.get().qty_done, 1)
        self.unchanged_stock()
