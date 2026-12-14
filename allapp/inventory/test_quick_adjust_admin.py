from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from allapp.baseinfo.models import Owner, OwnerWarehouseBinding
from allapp.core.choices import InvTxType
from allapp.locations.models import Location, Subwarehouse, Warehouse
from allapp.products.models import Product, ProductPackage, ProductUom
from allapp.tasking.counting import cancel_count_task, create_count_task, release_count_task
from allapp.tasking.models import WmsTask

from .models import InventoryDetail, InventorySummary, InventoryTransaction


class QuickAdjustAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = Owner.objects.create(code="ADJ", name="快调货主")
        warehouse = Warehouse.objects.create(code="ADJ-WH", name="快调仓")
        OwnerWarehouseBinding.objects.create(owner=cls.owner, warehouse=warehouse)
        sub = Subwarehouse.objects.create(warehouse=warehouse, code="ADJSW", name="快调子仓")
        cls.location = Location.objects.create(
            warehouse=warehouse, subwarehouse=sub, code="ADJSW-01-01-01", name="快调库位"
        )
        unit = ProductUom.objects.create(code="ADJ-EA", name="瓶")
        cls.box = ProductUom.objects.create(code="ADJ-BOX", name="箱")
        cls.product = Product.objects.create(
            owner=cls.owner,
            code="ADJ-SKU",
            name="快调商品",
            base_uom=unit,
            batch_control=False,
            expiry_control=False,
        )
        cls.admin = get_user_model().objects.create_superuser(
            username="adjust-admin", warehouse=warehouse
        )

    def setUp(self):
        self.client.force_login(self.admin)
        self.enterContext(self.settings(DEFAULT_ADJUST_LOCATION_ID=self.location.pk))
        self.inbound = reverse("admin:inventory_inventoryquickinboundadjust_quick_adjust")
        self.outbound = reverse("admin:inventory_inventoryquickoutboundadjust_quick_adjust")
        self.data = {"owner": self.owner.pk, "product": self.product.pk, "remark": "快调测试"}

    def assert_stock(self, expected, movements):
        detail = InventoryDetail.objects.get(product=self.product, location=self.location)
        summary = InventorySummary.objects.get(product=self.product, owner=self.owner)
        for stock in (detail, summary):
            self.assertEqual(stock.onhand_qty, expected)
            self.assertEqual(stock.available_qty, expected)
        self.assertEqual(
            list(
                InventoryTransaction.objects.filter(product=self.product, location=self.location)
                .order_by("pk")
                .values_list("tx_type", "qty_delta")
            ),
            movements,
        )
        self.assertEqual(
            WmsTask.objects.filter(task_type="ADJUST", posting_status="POSTED").count(),
            len(movements),
        )

    def test_visible_fields_post_one_box_and_one_unit_then_one_unit_out(self):
        package = ProductPackage.objects.create(product=self.product, uom=self.box, qty_in_base=6)
        response = self.client.post(
            self.inbound,
            {
                **self.data,
                "package_id": package.pk,
                "box_qty": 1,
                "base_qty": 1,
                "total_qty": "7.000",
            },
            follow=True,
        )
        self.assertContains(response, "入库快调已过账")
        self.assertEqual(response.context["form"]["owner"].value(), str(self.owner.pk))
        gain = (InvTxType.ADJ_GAIN, 7)
        self.assert_stock(7, [gain])

        response = self.client.post(self.outbound, {**self.data, "qty_out": "1"}, follow=True)
        self.assertContains(response, "出库快调已过账")
        self.assert_stock(6, [gain, (InvTxType.ADJ_LOSS, -1)])

    def test_frozen_count_blocks_both_directions_until_cancelled(self):
        self.client.post(self.inbound, {**self.data, "base_qty": 7})
        gain = (InvTxType.ADJ_GAIN, 7)
        task, _, _ = create_count_task(
            created_by=self.admin,
            owner_id=self.owner.pk,
            warehouse_id=self.location.warehouse_id,
            blind=True,
        )
        release_count_task(task.pk, by_user=self.admin)
        for url, field in ((self.inbound, "base_qty"), (self.outbound, "qty_out")):
            response = self.client.post(url, {**self.data, field: 1})
            self.assertContains(response, "盘点冻结")
            self.assert_stock(7, [gain])
            self.assertEqual(WmsTask.objects.filter(task_type="ADJUST").count(), 1)

        cancel_count_task(task.pk, by_user=self.admin)
        self.client.post(self.outbound, {**self.data, "qty_out": 1})
        self.assert_stock(6, [gain, (InvTxType.ADJ_LOSS, -1)])

    def test_package_selection_uses_product_package_identity_even_with_duplicate_unit_names(self):
        small = ProductPackage.objects.create(product=self.product, uom=self.box, qty_in_base=6)
        carton = ProductUom.objects.create(code="ADJ-LARGE", name="箱")
        large = ProductPackage.objects.create(product=self.product, uom=carton, qty_in_base=12)
        options = self.client.get(reverse("get_product_details", args=[self.product.pk]))
        self.assertEqual(
            {row["package_id"]: row["pack_qty"] for row in options.json()["pack_uoms"]},
            {small.pk: 6, large.pk: 12},
        )
        self.client.post(self.inbound, {**self.data, "package_id": large.pk, "box_qty": 1})
        self.assert_stock(12, [(InvTxType.ADJ_GAIN, 12)])
        response = self.client.post(self.inbound, {**self.data, "pack_uom": "箱", "box_qty": 1})
        self.assertContains(response, "请选择该商品的有效包装单位")
        self.assert_stock(12, [(InvTxType.ADJ_GAIN, 12)])

    def test_legacy_factor_must_match_an_active_product_package(self):
        ProductPackage.objects.create(product=self.product, uom=self.box, qty_in_base=6)
        fields = {**self.data, "box_qty": 1, "base_qty": 1}
        response = self.client.post(self.inbound, {**fields, "qty_in": 51, "pack_qty": 50})
        self.assertContains(response, "请选择该商品的有效包装单位")
        self.assertFalse(WmsTask.objects.exists())
        response = self.client.post(self.inbound, {**fields, "qty_in": 7, "pack_qty": 6})
        self.assertEqual(response.status_code, 302)
        self.assert_stock(7, [(InvTxType.ADJ_GAIN, 7)])

    def test_loose_units_do_not_need_a_package_or_hidden_quantity(self):
        response = self.client.post(self.inbound, {**self.data, "base_qty": 1})
        self.assertRedirects(response, f"{self.inbound}?owner={self.owner.pk}")
        self.assert_stock(1, [(InvTxType.ADJ_GAIN, 1)])

    def test_serial_adjustment_requires_one_named_unit_in_either_direction(self):
        self.product.serial_control = True
        self.product.save()
        for url in (self.inbound, self.outbound):
            self.assertContains(self.client.get(url), 'name="serial_no"')
        response = self.client.post(self.inbound, {**self.data, "base_qty": 1})
        self.assertContains(response, "必须指定序列号")
        self.assertFalse(WmsTask.objects.exists())
        data = {**self.data, "serial_no": "unit-1"}
        self.client.post(self.inbound, {**data, "base_qty": 1})
        gain = (InvTxType.ADJ_GAIN, 1)
        self.assert_stock(1, [gain])
        rejected = self.client.post(self.outbound, {**data, "qty_out": "0.5"})
        self.assertContains(rejected, "每次只能增加或减少 1 件")
        self.assert_stock(1, [gain])
        self.client.post(self.outbound, {**data, "qty_out": "1"})
        self.assert_stock(0, [gain, (InvTxType.ADJ_LOSS, -1)])
        self.assertEqual(
            list(InventoryTransaction.objects.values_list("serial_no", flat=True)),
            ["UNIT-1", "UNIT-1"],
        )

    def test_outbound_preserves_inventory_precision(self):
        self.client.post(self.inbound, {**self.data, "base_qty": 1})
        response = self.client.post(self.outbound, {**self.data, "qty_out": "0.1234"})
        self.assertRedirects(response, f"{self.outbound}?owner={self.owner.pk}")
        self.assert_stock(
            Decimal("0.8766"),
            [(InvTxType.ADJ_GAIN, 1), (InvTxType.ADJ_LOSS, Decimal("-0.1234"))],
        )

    def test_stale_package_conversion_needs_confirmation_before_posting(self):
        ProductPackage.objects.create(product=self.product, uom=self.box, qty_in_base=8)
        data = {**self.data, "pack_uom": "箱", "box_qty": 1, "base_qty": 1}
        response = self.client.post(self.inbound, {**data, "total_qty": "7.000"})
        self.assertContains(response, "请核对总入库数量")
        self.assertFalse(InventoryTransaction.objects.exists())
        self.assertFalse(WmsTask.objects.exists())
        response = self.client.post(self.inbound, {**data, "total_qty": "9.000"})
        self.assertEqual(response.status_code, 302)
        self.assert_stock(9, [(InvTxType.ADJ_GAIN, 9)])

    def test_missing_default_location_is_explained(self):
        with self.settings(DEFAULT_ADJUST_LOCATION_ID=None):
            response = self.client.post(self.inbound, {**self.data, "base_qty": 1})
        self.assertContains(response, "默认调整库位不存在")
        self.assertFalse(WmsTask.objects.exists())

    def test_staff_without_superuser_rights_cannot_post_or_load_product_options(self):
        user = get_user_model().objects.create_user(username="adjust-staff", is_staff=True)
        self.client.force_login(user)
        for url in (self.inbound, self.outbound):
            options = url.replace("/quick-adjust/", "/product-options/")
            self.assertEqual(self.client.get(options, {"owner": self.owner.pk}).status_code, 403)
            response = self.client.post(url, {**self.data, "base_qty": 1, "qty_out": "1"})
            self.assertEqual(response.status_code, 403)
        self.assertFalse(WmsTask.objects.exists())

    def test_outbound_without_stock_shows_reason_without_writing_anything(self):
        response = self.client.post(self.outbound, {**self.data, "qty_out": "2"})
        self.assertContains(response, "库存不足")
        self.assertEqual(response.context["form"]["qty_out"].value(), "2")
        self.assertFalse(InventoryDetail.objects.exists())
        self.assertFalse(InventoryTransaction.objects.exists())
        self.assertFalse(WmsTask.objects.exists())

    def test_only_the_selected_products_active_package_can_set_the_multiplier(self):
        package = ProductPackage.objects.create(product=self.product, uom=self.box, qty_in_base=6)
        data = {**self.data, "package_id": package.pk, "box_qty": 1, "base_qty": 1}
        response = self.client.post(self.inbound, {**data, "qty_in": 51, "pack_qty": 50})
        self.assertEqual(response.status_code, 302)
        self.assert_stock(7, [(InvTxType.ADJ_GAIN, 7)])
        other = Product.objects.create(
            owner=self.owner, code="ADJ-OTHER", name="其他商品", base_uom=self.product.base_uom
        )
        response = self.client.post(self.inbound, {**data, "product": other.pk})
        self.assertContains(response, "请选择该商品的有效包装单位")
        self.assertFalse(InventoryTransaction.objects.filter(product=other).exists())
        package.is_active = False
        package.save()
        response = self.client.post(self.inbound, data)
        self.assertContains(response, "请选择该商品的有效包装单位")
        self.assert_stock(7, [(InvTxType.ADJ_GAIN, 7)])

    def test_invalid_quantities_show_errors_and_create_no_task(self):
        for url, fields in [
            (self.inbound, {"box_qty": 0, "base_qty": 0}),
            (self.inbound, {"box_qty": -1, "base_qty": 3}),
            (self.inbound, {"box_qty": 1, "base_qty": -1}),
            (self.inbound, {"box_qty": 1, "package_id": ""}),
            (self.inbound, {"box_qty": 1, "base_qty": 0, "pack_uom": "未知"}),
            (self.inbound, {"base_qty": 10**14}),
            (self.outbound, {"qty_out": 0}),
            (self.outbound, {"qty_out": -2}),
            (self.outbound, {"qty_out": "0.00001"}),
        ]:
            with self.subTest(fields=fields):
                response = self.client.post(url, {**self.data, **fields})
                errors = response.context["form"].errors
                self.assertTrue(errors)
                for messages in errors.values():
                    for message in messages:
                        self.assertContains(response, message)
                self.assertContains(response, self.data["remark"])
        self.assertFalse(InventoryTransaction.objects.exists())
        self.assertFalse(WmsTask.objects.exists())

    def test_rejects_product_belonging_to_different_owner(self):
        other = Owner.objects.create(code="ADJ-2", name="另一货主")
        response = self.client.post(self.inbound, {**self.data, "owner": other.pk, "base_qty": 1})
        self.assertContains(response, response.context["form"].errors["product"][0])
        self.assertFalse(InventoryTransaction.objects.exists())
        self.assertFalse(WmsTask.objects.exists())
