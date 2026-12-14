"""Check physical units, retail prices and reservations at the sale-mini boundary."""

import json
from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase

from allapp.inventory.models import InventoryDetail
from allapp.outbound.models import OutboundOrder
from allapp.outbound.serializers import OutboundOrderReadSerializer
from allapp.outbound.services import confirm_warehouse_order
from allapp.products.models import ProductPackage, ProductUom
from allapp.tasking.models import WmsTask

from . import tests as sale
from .models import SaleMiniCartItem, SaleMiniOrderMapping, SaleMiniPayment, SaleProductConfig


class RetailCheckoutTests(TestCase):
    checkout_payload = sale.SaleMiniApiTests.checkout_payload
    _create_discount_step = sale.SaleMiniApiTests._create_discount_step

    def setUp(self):
        sale.SaleMiniApiTests.setUp(self)
        self.config = SaleProductConfig.objects.get(product=self.product)
        self.stock = InventoryDetail.objects.get(product=self.product)

    def quote(self, qty, uom="EA-MINI"):
        data = self.checkout_payload()
        data["lines"][0].update(qty=qty, order_uom=uom)
        response = self.client.post("/api/sale-mini/orders/preview/", data, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def buy(self, qty, uom="EA-MINI", method="OFFLINE"):
        data = self.checkout_payload()
        data["lines"][0].update(qty=qty, order_uom=uom)
        data["payment_method"] = method
        return self.client.post(
            "/api/sale-mini/orders/", data, format="json", HTTP_IDEMPOTENCY_KEY=uuid4().hex
        )

    def add(self, qty, uom):
        return self.client.post(
            "/api/sale-mini/cart/add/",
            {"product_id": self.product.pk, "qty": qty, "order_uom": uom},
            format="json",
        )

    def assert_rejected(self, qty, uom):
        self.assertFalse(self.quote(qty, uom)["ok"])
        self.assertEqual(self.add(qty, uom).status_code, 400)
        self.assertEqual(self.buy(qty, uom, method="WECHAT").status_code, 400)
        self.assertFalse(SaleMiniCartItem.objects.exists())
        self.assertFalse(OutboundOrder.objects.exists())
        self.assertFalse(SaleMiniOrderMapping.objects.exists())
        self.assertFalse(SaleMiniPayment.objects.exists())
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.allocated_qty, 0)

    def test_weight_minimum_increment_and_limit_below_one(self):
        self.config.enable_qty_rules = True
        self.config.min_order_qty = Decimal("0.500")
        self.config.multiple_qty = Decimal("0.500")
        self.config.max_order_qty = Decimal("0.500")
        self.config.save()
        detail = self.client.get(f"/api/sale-mini/products/{self.product.pk}/")
        self.assertEqual(detail.status_code, 200)
        for key in ("min_order_qty", "multiple_qty", "max_order_qty"):
            self.assertEqual(detail.data["rules"][key], "0.500")
        for qty in ("0.250", "0.750", "1.000"):
            self.assertFalse(self.quote(qty)["ok"])
            self.assertEqual(self.buy(qty).status_code, 400)
        cart = self.add("0.500", "EA-MINI")
        self.assertTrue(cart.data["ok"])
        self.assertEqual(cart.data["lines"][0]["rules"]["max_order_qty"], "0.500")
        self.assertTrue(self.quote("0.500")["ok"])
        self.assertEqual(self.buy("0.500").status_code, 201)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.allocated_qty, Decimal("0.5000"))

    def test_retail_half_cent_survives_approval_discounts_and_readback(self):
        self.config.sale_price = Decimal("10.0750")
        self.config.save()
        self._create_discount_step(threshold="30.23", discount="3.00")
        quote = self.quote("3")
        self.assertEqual(quote["goods_amount"], "30.23")
        response = self.buy("3", method="WECHAT")
        self.assertEqual(response.status_code, 201, response.data)
        mapping = SaleMiniOrderMapping.objects.get(pk=response.data["mapping_id"])
        self.assertEqual(mapping.goods_amount, Decimal("30.23"))
        self.assertEqual(mapping.payable_amount, Decimal("27.23"))
        order = mapping.outbound_order
        self.assertEqual(order.final_order_amount, mapping.goods_amount)
        self.assertEqual(order.lines.get().final_line_amount, mapping.goods_amount)
        detail = self.client.get(f"/api/sale-mini/orders/{response.data['id']}/")
        self.assertEqual(detail.data["lines"][0]["line_amount"], "30.23")
        self.assertEqual(detail.data["payable_amount"], "27.23")
        order.auto_confirm_pricing()
        order.refresh_from_db()
        warehouse = OutboundOrderReadSerializer(order).data
        self.assertEqual(warehouse["total_amount"], mapping.goods_amount)
        self.assertEqual(warehouse["lines"][0]["amount"], mapping.goods_amount)
        call_command("validate_sale_mini_data_accuracy", "--fail-on-issues", stdout=StringIO())

    def carton(self):
        ProductPackage.objects.create(
            product=self.product,
            uom=ProductUom.objects.create(code="BOX", name="箱"),
            qty_in_base=6,
            is_sales_default=True,
        )

    def test_whole_boxes_even_when_optional_retail_rules_are_disabled(self):
        self.carton()
        self.product.break_box_allowed = False
        self.product.pick_policy = "AUX_ONLY"
        self.product.save()
        self.assertFalse(self.config.enable_qty_rules)
        for qty, uom in (("9", "EA-MINI"), ("1.5", "BOX"), ("0.5", "箱")):
            self.assert_rejected(qty, uom)
        detail = self.client.get(f"/api/sale-mini/products/{self.product.pk}/")
        self.assertEqual([row["code"] for row in detail.data["uom_options"]], ["BOX"])
        cart = self.add("1", "BOX")
        self.assertEqual(cart.status_code, 200, cart.data)
        change = self.client.post(
            "/api/sale-mini/cart/update/",
            {"item_id": cart.data["items"][0]["item_id"], "qty": "1.5"},
            format="json",
        )
        self.assertEqual(change.status_code, 400)
        self.assertEqual(SaleMiniCartItem.objects.get().qty, 1)
        self.assertEqual(self.buy("1", "BOX").status_code, 201)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.allocated_qty, 6)

    def test_fractional_carton_is_allowed_when_breaking_boxes_is_enabled(self):
        self.carton()
        self.assertTrue(self.quote("1.5", "BOX")["ok"])
        response = self.buy("1.5", "BOX")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["goods_amount"], "85.50")
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.allocated_qty, 9)

    def test_paid_order_with_a_partial_case_cannot_release_the_pick_task(self):
        self.carton()
        response = self.buy("1.5", "BOX", method="WECHAT")
        self.assertEqual(response.status_code, 201, response.data)
        mapping = SaleMiniOrderMapping.objects.get(pk=response.data["mapping_id"])
        mapping.payment_status = SaleMiniOrderMapping.PaymentStatus.PAID
        mapping.save(update_fields=["payment_status"])
        # Reproduce a paid order reserved before whole-box enforcement.
        self.product.break_box_allowed = False
        self.product.save()
        self.assert_release_blocked(mapping, "整箱", 9)
        self.assertEqual(mapping.payable_amount, Decimal("85.50"))

    def test_different_frozen_total_blocks_warehouse_release(self):
        self.config.sale_price = Decimal("10.0750")
        self.config.save()
        response = self.buy("3")
        self.assertEqual(response.status_code, 201, response.data)
        mapping = SaleMiniOrderMapping.objects.get(pk=response.data["mapping_id"])
        OutboundOrder.objects.filter(pk=mapping.outbound_order_id).update(
            final_order_amount=Decimal("30.22")
        )
        self.assert_release_blocked(mapping, "金额", 3)
        self.assertEqual(mapping.outbound_order.final_order_amount, Decimal("30.22"))
        self.assertEqual(mapping.payable_amount, Decimal("30.23"))

    def assert_release_blocked(self, mapping, reason, quantity):
        status = mapping.payment_status
        with self.assertRaisesMessage(ValidationError, reason):
            confirm_warehouse_order(mapping.outbound_order, by_user=self.user)
        mapping.refresh_from_db()
        self.assertEqual(mapping.payment_status, status)
        self.assertEqual(mapping.outbound_order.approval_status, "OWNER_APPROVED")
        task = WmsTask.objects.get(
            task_type=WmsTask.TaskType.PICK, source_pk=str(mapping.outbound_order_id)
        )
        self.assertEqual(task.status, WmsTask.Status.RESERVED)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.allocated_qty, quantity)
        self.assertEqual(self.stock.onhand_qty, 10)

    @patch("allapp.salesapp.salemini_api.create_jsapi_prepay")
    def test_existing_unpaid_order_cannot_bypass_whole_box_policy(self, prepay):
        self.carton()
        self.buyer.openid = "whole-package-test"
        self.buyer.save(update_fields=["openid"])
        order = self.buy("1.5", "BOX", method="WECHAT")
        self.assertEqual(order.status_code, 201, order.data)
        self.product.break_box_allowed = False
        self.product.save()
        response = self.client.post(
            "/api/sale-mini/payments/wechat/prepay/", {"order_id": order.data["id"]}, format="json"
        )
        self.assertEqual(response.status_code, 400, response.data)
        prepay.assert_not_called()
        self.assertFalse(SaleMiniPayment.objects.exists())

    @patch("allapp.salesapp.salemini_api.create_jsapi_prepay")
    def test_prepay_refuses_an_out_of_balance_order_without_changing_its_amount(self, prepay):
        self.config.sale_price = Decimal("10.0750")
        self.config.save()
        self.buyer.openid = "half-cent-test"
        self.buyer.save(update_fields=["openid"])
        order = self.buy("3", method="WECHAT")
        self.assertEqual(order.status_code, 201, order.data)
        mapping = SaleMiniOrderMapping.objects.get(pk=order.data["mapping_id"])
        OutboundOrder.objects.filter(pk=mapping.outbound_order_id).update(
            final_order_amount=Decimal("30.22")
        )
        response = self.client.post(
            "/api/sale-mini/payments/wechat/prepay/", {"order_id": order.data["id"]}, format="json"
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("金额", str(response.data))
        prepay.assert_not_called()
        self.assertFalse(SaleMiniPayment.objects.exists())
        mapping.refresh_from_db()
        self.assertEqual(mapping.payable_amount, Decimal("30.23"))
        self.assertEqual(mapping.outbound_order.final_order_amount, Decimal("30.22"))
        report = StringIO()
        call_command("validate_sale_mini_data_accuracy", "--json", stdout=report)
        self.assertEqual(
            json.loads(report.getvalue())["issue_count_by_code"]["goods_amount_mismatch"], 1
        )

    @patch("allapp.salesapp.salemini_api.create_jsapi_prepay")
    def test_prepay_refuses_a_mismatch_in_the_frozen_lines(self, prepay):
        self.buyer.openid = "line-total-test"
        self.buyer.save(update_fields=["openid"])
        order = self.buy("1", method="WECHAT")
        self.assertEqual(order.status_code, 201, order.data)
        mapping = SaleMiniOrderMapping.objects.get(pk=order.data["mapping_id"])
        mapping.outbound_order.lines.update(final_line_amount=Decimal("9.49"))
        response = self.client.post(
            "/api/sale-mini/payments/wechat/prepay/", {"order_id": order.data["id"]}, format="json"
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("金额", str(response.data))
        prepay.assert_not_called()
        self.assertFalse(SaleMiniPayment.objects.exists())

    def test_serial_quantity_is_whole_in_base_units(self):
        self.product.serial_control = True
        self.product.save()
        self.stock.serial_no = "S-01"
        self.stock.onhand_qty = Decimal("1")
        self.stock.save()
        self.assert_rejected("0.5", "EA-MINI")
        self.assertEqual(self.buy("1").status_code, 201)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.allocated_qty, 1)
