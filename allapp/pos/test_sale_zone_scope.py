from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings

from allapp.baseinfo.models import OwnerWarehouseBinding
from allapp.core.choices import InvTxType, ZoneType
from allapp.inventory.models import InventoryDetail, InventoryTransaction
from allapp.locations.models import Location, Warehouse
from allapp.tasking.models import WmsTaskLine

from . import tests as pos_fixtures
from .models import PosSale
from .serializers import PosProductSerializer


class PosSaleZoneScopeTests(TestCase):
    open_shift = pos_fixtures.PosApiTests.open_shift

    def setUp(self):
        pos_fixtures.PosApiTests.setUp(self)
        self.storage = InventoryDetail.objects.get(product=self.product)
        self.storage.onhand_qty = Decimal("6")
        self.storage.batch_no = "STORAGE"
        self.storage.expiry_date = date(2031, 1, 1)
        self.storage.save()
        self.pick = self._stock_layer(ZoneType.PICK, "4", date(2030, 1, 1))
        self.returns = self._stock_layer(ZoneType.RETURN, "3", date(2029, 1, 1))

    def _stock_layer(self, zone_type, qty, expiry):
        location = Location.objects.create(
            warehouse=self.warehouse,
            code=f"SWPOS-02-01-{zone_type:02d}",
            zone_type=zone_type,
        )
        return InventoryDetail.objects.create(
            owner=self.owner,
            warehouse=self.warehouse,
            product=self.product,
            location=location,
            zone_type=zone_type,
            batch_no=zone_type.name,
            expiry_date=expiry,
            onhand_qty=Decimal(qty),
            base_unit=self.uom.code,
        )

    def _checkout(self, qty=1, **fields):
        return self.client.post(
            "/api/pos/checkout/",
            {
                "payment": {"method": "CASH", "amount_received": str(qty * 10)},
                "items": [{"product_id": self.product.pk, "qty": str(qty), "price": "10"}],
                **fields,
            },
            format="json",
        )

    def _lookup(self, **params):
        return self.client.get("/api/pos/products/", {"barcode": "POS-UNIT-BAR", **params})

    def _balances(self):
        return dict(
            InventoryDetail.objects.filter(product=self.product).values_list("id", "onhand_qty")
        )

    def test_optional_stock_with_no_dates_sells_after_dated_stock_and_void_restores_both(self):
        self.assertFalse(self.product.batch_control)
        self.assertFalse(self.product.expiry_control)
        self.pick.batch_no = ""
        self.pick.production_date = self.pick.expiry_date = None
        self.pick.save()
        self.storage.batch_no = ""
        self.storage.production_date = None
        self.storage.expiry_date = date.today() + timedelta(days=3)
        self.storage.save()
        sold = self._checkout(7)
        self.assertEqual(sold.status_code, 201, sold.data)
        self.assertEqual(
            (self._balances()[self.storage.pk], self._balances()[self.pick.pk]), (0, 3)
        )
        undated = InventoryTransaction.objects.get(tx_type=InvTxType.ISSUE, expiry_date=None)
        self.assertEqual(
            (undated.batch_no, undated.production_date, undated.qty_delta), ("", None, -1)
        )
        voided = self.client.post(
            f"/api/pos/sales/{sold.data['sale']['id']}/void/", {"reason": "撤销"}, format="json"
        )
        self.assertEqual(voided.status_code, 200, voided.data)
        self.assertEqual(
            (self._balances()[self.storage.pk], self._balances()[self.pick.pk]), (6, 4)
        )

    def test_legacy_whitespace_only_batch_without_dates_can_sell_and_void(self):
        InventoryDetail.objects.filter(pk=self.pick.pk).update(
            batch_no="   ", production_date=None, expiry_date=None
        )
        sold = self._checkout(1, stock_zone_type=ZoneType.PICK)
        self.assertEqual(sold.status_code, 201, sold.data)
        voided = self.client.post(
            f"/api/pos/sales/{sold.data['sale']['id']}/void/", {"reason": "撤销"}, format="json"
        )
        self.assertEqual(voided.status_code, 200, voided.data)
        self.assertEqual(self._balances()[self.pick.pk], 4)

    @override_settings(INVENTORY_FIFO_ENABLED=True)
    def test_untracked_stock_in_a_container_stays_on_its_original_balance(self):
        from allapp.inventory.fifo import create_receipt_layer
        from allapp.locations.models import Container

        # A loose unit at the same location has identical empty tracking fields.
        loose = InventoryDetail.objects.create(
            owner=self.owner,
            warehouse=self.warehouse,
            product=self.product,
            location=self.pick.location,
            onhand_qty=1,
        )
        loose_cost, _ = create_receipt_layer(
            owner_id=self.owner.pk,
            warehouse_id=self.warehouse.pk,
            product_id=self.product.pk,
            location_id=self.pick.location_id,
            source_type="OPENING",
            source_id=loose.pk,
            quantity=1,
            received_date=date.today() - timedelta(days=1),
        )
        self.pick.container = Container.objects.create(
            warehouse=self.warehouse,
            owner=self.owner,
            location=self.pick.location,
            container_no="POS-UNTRACKED",
        )
        self.pick.expiry_date = None
        layer = self._legacy_cost()
        sold = self._checkout(1, stock_zone_type=ZoneType.PICK)
        self.assertEqual(sold.status_code, 201, sold.data)
        self.assertEqual(
            (self._balances()[self.pick.pk], layer.positions.get().remaining_qty), (3, 3)
        )
        voided = self.client.post(
            f"/api/pos/sales/{sold.data['sale']['id']}/void/", {"reason": "撤销"}, format="json"
        )
        self.assertEqual(voided.status_code, 200, voided.data)
        self.assertEqual(
            (self._balances()[self.pick.pk], layer.positions.get().remaining_qty), (4, 4)
        )
        resold = self._checkout(2, stock_zone_type=ZoneType.PICK)
        self.assertEqual(resold.status_code, 201, resold.data)
        sale = resold.data["sale"]
        result = self.client.post(
            "/api/pos/returns/",
            {
                "sale_id": sale["id"],
                "idempotency_key": "untracked-container-return",
                "reason": "退一件",
                "lines": [{"sale_line_id": sale["lines"][0]["id"], "qty": "1"}],
                "refunds": [{"method": "CASH", "amount": "10"}],
            },
            format="json",
        )
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(
            (self._balances()[self.pick.pk], layer.positions.get().remaining_qty), (3, 3)
        )
        self.assertEqual(
            (self._balances()[loose.pk], loose_cost.positions.get().remaining_qty), (1, 1)
        )
        transactions = InventoryTransaction.objects.filter(product=self.product)
        self.assertEqual(
            list(transactions.values_list("container_id", flat=True)), [self.pick.container_id] * 4
        )

    def _legacy_cost(self, expiry_date=None, qty=None):
        from allapp.inventory.fifo import create_receipt_layer

        self.pick.batch_no = ""
        self.pick.production_date = None
        self.pick.save()
        layer, _ = create_receipt_layer(
            owner_id=self.owner.pk,
            warehouse_id=self.warehouse.pk,
            product_id=self.product.pk,
            location_id=self.pick.location_id,
            container_id=self.pick.container_id,
            source_type="LEGACY_OPENING",
            source_id=self.pick.pk,
            quantity=self.pick.onhand_qty if qty is None else qty,
            expiry_date=expiry_date,
        )
        return layer

    @override_settings(INVENTORY_FIFO_ENABLED=True)
    def test_unmanaged_sale_and_void_can_use_an_unambiguous_legacy_undated_cost(self):
        layer = self._legacy_cost()
        sold = self._checkout(1, stock_zone_type=ZoneType.PICK)
        self.assertEqual(sold.status_code, 201, sold.data)
        self.assertEqual(layer.positions.get().remaining_qty, 3)
        voided = self.client.post(
            f"/api/pos/sales/{sold.data['sale']['id']}/void/", {"reason": "撤销"}, format="json"
        )
        self.assertEqual(voided.status_code, 200, voided.data)
        self.assertEqual(layer.positions.get().remaining_qty, 4)
        layer.refresh_from_db()
        self.assertIsNone(layer.expiry_date)
        self.pick.refresh_from_db()
        self.assertIsNotNone(self.pick.expiry_date)

    @override_settings(INVENTORY_FIFO_ENABLED=True)
    def test_undated_stock_can_sell_out_and_reverse_a_dated_legacy_cost(self):
        from allapp.inventory.models import InventoryLayerMovement

        self.pick.expiry_date = None
        layer = self._legacy_cost(date.today() + timedelta(days=20))
        sold = self._checkout(4, stock_zone_type=ZoneType.PICK)
        self.assertEqual(sold.status_code, 201, sold.data)
        self.assertEqual(layer.positions.get().remaining_qty, 0)
        issue = InventoryLayerMovement.objects.get(layer=layer, movement_type="ISSUE")
        self.assertTrue(issue.detail["legacy_missing_expiry"])
        self.assertIsNone(issue.inventory_transaction.expiry_date)
        # A sale issued on the prior version has no marker but identifies the same layer.
        issue.detail = {}
        issue.save(update_fields=["detail"])
        voided = self.client.post(
            f"/api/pos/sales/{sold.data['sale']['id']}/void/", {"reason": "撤销"}, format="json"
        )
        self.assertEqual(voided.status_code, 200, voided.data)
        self.pick.refresh_from_db()
        self.assertEqual((self.pick.onhand_qty, self.pick.expiry_date), (4, None))
        self.assertEqual(layer.positions.get().remaining_qty, 4)

    def _assert_cost_refused(self, layer):
        before = self._balances()
        cost_before = layer.positions.get().remaining_qty
        response = self._checkout(1, stock_zone_type=ZoneType.PICK)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("成本层", str(response.data))
        self.assertEqual(self._balances(), before)
        self.assertEqual(layer.positions.get().remaining_qty, cost_before)
        self.assertFalse(InventoryTransaction.objects.filter(tx_type=InvTxType.ISSUE).exists())
        self.assertFalse(PosSale.objects.exists())

    @override_settings(INVENTORY_FIFO_ENABLED=True)
    def test_legacy_cost_does_not_cover_expired_or_conflicting_dates(self):
        self.pick.expiry_date = None
        layer = self._legacy_cost(date.today() - timedelta(days=1))
        self._assert_cost_refused(layer)
        layer.expiry_date = date.today() + timedelta(days=5)
        layer.save(update_fields=["expiry_date"])
        self.pick.expiry_date = layer.expiry_date + timedelta(days=1)
        self.pick.save()
        self._assert_cost_refused(layer)

    @override_settings(INVENTORY_FIFO_ENABLED=True)
    def test_legacy_cost_must_cover_the_same_physical_balance_without_competing_dates(self):
        layer = self._legacy_cost(qty=5)
        self._assert_cost_refused(layer)
        InventoryDetail.objects.create(
            owner=self.owner,
            warehouse=self.warehouse,
            product=self.product,
            location=self.pick.location,
            zone_type=ZoneType.PICK,
            expiry_date=self.pick.expiry_date + timedelta(days=30),
            onhand_qty=1,
            base_unit=self.uom.code,
        )
        self._assert_cost_refused(layer)

    @override_settings(INVENTORY_FIFO_ENABLED=True)
    def test_configured_expiry_cannot_substitute_an_undated_cost(self):
        layer = self._legacy_cost()
        self.pick.production_date = self.pick.expiry_date - timedelta(days=180)
        self.pick.save()
        self.product.expiry_control = True
        self.product.shelf_life_days = 180
        self.product.save()
        self._assert_cost_refused(layer)

    def test_optional_lot_uses_expiry_first_and_owner_rule_switches_remaining_stock(self):
        OwnerWarehouseBinding.objects.get_or_create(owner=self.owner, warehouse=self.warehouse)
        self.product.batch_control = True
        self.product.expiry_control = True
        self.product.expiry_basis = "MFG"
        self.product.shelf_life_days = 100
        self.product.expiry_warning_days = 5
        self.product.save()
        self.pick.batch_no = ""
        for layer, days in [(self.pick, 3), (self.storage, 15)]:
            layer.expiry_date = date.today() + timedelta(days=days)
            layer.production_date = layer.expiry_date - timedelta(days=100)
            layer.save()
        self.assertEqual(Decimal(self._lookup().data["results"][0]["available_qty"]), 10)
        first = self._checkout(1)
        self.assertEqual(first.status_code, 201, first.data)
        issued = InventoryTransaction.objects.get(product=self.product, tx_type="ISSUE")
        self.assertEqual((issued.batch_no, issued.expiry_date), ("", self.pick.expiry_date))
        self.owner.require_batch_traceability = True
        self.owner.save()
        self.assertEqual(Decimal(self._lookup().data["results"][0]["available_qty"]), 6)
        refused = self._checkout(7)
        self.assertEqual(refused.status_code, 400, refused.data)
        self.assertIn("强制批次追溯", str(refused.data))
        self.assertEqual(PosSale.objects.count(), 1)
        second = self._checkout(2)
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(
            self._balances(), {self.pick.pk: 3, self.storage.pk: 4, self.returns.pk: 3}
        )

    def test_invalid_dates_and_missing_serial_do_not_contribute_to_pos_checkout(self):
        OwnerWarehouseBinding.objects.get_or_create(owner=self.owner, warehouse=self.warehouse)
        self.product.expiry_control = False
        self.product.save()
        today = date.today()
        InventoryDetail.objects.filter(pk=self.storage.pk).update(
            expiry_date=today - timedelta(days=2)
        )
        InventoryDetail.objects.filter(pk=self.pick.pk).update(
            expiry_date=today + timedelta(days=1), production_date=today + timedelta(days=2)
        )
        for serial in (False, True):
            if serial:
                self.product.serial_control = True
                self.product.save()
                InventoryDetail.objects.filter(product=self.product).update(
                    expiry_date=None,
                    production_date=None,
                    available_qty=1,
                    onhand_qty=1,
                )
            result = self._lookup(include_out_of_stock=1)
            self.assertEqual(Decimal(result.data["results"][0]["available_qty"]), 0)
            self.assertEqual(self._checkout().status_code, 400)
            self.assertFalse(PosSale.objects.exists())
            self.assertFalse(InventoryTransaction.objects.exists())

    @override_settings(INVENTORY_FIFO_ENABLED=True)
    def test_unbatched_fefo_keeps_cost_with_selected_expiry_at_the_same_location(self):
        from allapp.inventory.fifo import create_receipt_layer
        from allapp.inventory.models import InventoryLayerMovement, InventoryLayerPosition

        OwnerWarehouseBinding.objects.get_or_create(owner=self.owner, warehouse=self.warehouse)
        today = date.today()
        self.pick.batch_no = ""
        self.pick.production_date = today - timedelta(days=10)
        self.pick.expiry_date = today + timedelta(days=3)
        self.pick.save()
        later = InventoryDetail.objects.create(
            owner=self.owner,
            warehouse=self.warehouse,
            product=self.product,
            location=self.pick.location,
            batch_no="",
            onhand_qty=5,
            production_date=today - timedelta(days=20),
            expiry_date=today + timedelta(days=30),
        )
        # The first delivery expires last. FIFO must not consume its cost for the FEFO sale.
        for layer, days in ((later, 8), (self.pick, 2)):
            create_receipt_layer(
                owner_id=self.owner.pk,
                warehouse_id=self.warehouse.pk,
                product_id=self.product.pk,
                location_id=layer.location_id,
                quantity=layer.onhand_qty,
                source_type="TEST",
                source_id=layer.pk,
                expiry_date=layer.expiry_date,
                received_date=today - timedelta(days=days),
            )
        response = self._checkout(2, stock_zone_type=ZoneType.PICK)
        self.assertEqual(response.status_code, 201, response.data)
        movement = InventoryLayerMovement.objects.get(movement_type="ISSUE")
        self.assertEqual(movement.inventory_transaction.expiry_date, self.pick.expiry_date)
        self.assertEqual(movement.layer.expiry_date, self.pick.expiry_date)
        self.assertEqual(
            dict(InventoryLayerPosition.objects.values_list("layer__expiry_date", "remaining_qty")),
            {later.expiry_date: 5, self.pick.expiry_date: 2},
        )
        voided = self.client.post(
            f"/api/pos/sales/{response.data['sale']['id']}/void/", {"reason": "撤销"}, format="json"
        )
        self.assertEqual(voided.status_code, 200, voided.data)
        self.assertEqual(
            dict(InventoryLayerPosition.objects.values_list("layer__expiry_date", "remaining_qty")),
            {later.expiry_date: 5, self.pick.expiry_date: 4},
        )
        resold = self._checkout(4, stock_zone_type=ZoneType.PICK)
        self.assertEqual(resold.status_code, 201, resold.data)
        self.assertEqual(InventoryLayerPosition.objects.get(layer=movement.layer).remaining_qty, 0)

    @override_settings(INVENTORY_FIFO_ENABLED=True)
    def test_unbatched_partial_returns_restore_original_fifo_splits_exactly_once(self):
        from allapp.inventory.fifo import create_receipt_layer
        from allapp.inventory.models import InventoryLayerPosition

        self.pick.batch_no = ""
        self.pick.save()
        for index, qty in enumerate((1, 3)):
            create_receipt_layer(
                owner_id=self.owner.pk,
                warehouse_id=self.warehouse.pk,
                product_id=self.product.pk,
                location_id=self.pick.location_id,
                source_type="TEST",
                source_id=index,
                quantity=qty,
                expiry_date=self.pick.expiry_date,
                received_date=date.today() - timedelta(days=2 - index),
            )
        response = self._checkout(4, stock_zone_type=ZoneType.PICK)
        self.assertEqual(response.status_code, 201, response.data)
        sale = response.data["sale"]
        for step, (qty, expected) in enumerate(((1, [1, 0]), (3, [1, 3]))):
            data = {
                "sale_id": sale["id"],
                "idempotency_key": f"unbatched-return-{step}",
                "reason": "退回原库存",
                "lines": [{"sale_line_id": sale["lines"][0]["id"], "qty": str(qty)}],
                "refunds": [{"method": "CASH", "amount": str(qty * 10)}],
            }
            for _ in range(2):
                result = self.client.post("/api/pos/returns/", data, format="json")
                self.assertIn(result.status_code, (200, 201), result.data)
                self.assertEqual(
                    list(
                        InventoryLayerPosition.objects.order_by("layer_id").values_list(
                            "remaining_qty", flat=True
                        )
                    ),
                    expected,
                )
        resold = self._checkout(4, stock_zone_type=ZoneType.PICK)
        self.assertEqual(resold.status_code, 201, resold.data)

    @override_settings(INVENTORY_FIFO_ENABLED=True)
    def test_void_with_mismatched_cost_expiry_rolls_back_stock_and_sale(self):
        from allapp.inventory.fifo import create_receipt_layer

        self.pick.batch_no = ""
        self.pick.save()
        layer, _ = create_receipt_layer(
            owner_id=self.owner.pk,
            warehouse_id=self.warehouse.pk,
            product_id=self.product.pk,
            location_id=self.pick.location_id,
            source_type="TEST",
            source_id=self.pick.pk,
            quantity=self.pick.onhand_qty,
            expiry_date=self.pick.expiry_date,
        )
        sold = self._checkout(1, stock_zone_type=ZoneType.PICK)
        self.assertEqual(sold.status_code, 201, sold.data)
        layer.expiry_date += timedelta(days=1)
        layer.save(update_fields=["expiry_date"])
        sale_id = sold.data["sale"]["id"]
        voided = self.client.post(
            f"/api/pos/sales/{sale_id}/void/", {"reason": "撤销"}, format="json"
        )
        self.assertEqual(voided.status_code, 400, voided.data)
        self.assertIn("成本层", str(voided.data))
        self.assertEqual(PosSale.objects.get(pk=sale_id).status, PosSale.Status.COMPLETED)
        self.assertEqual(self._balances()[self.pick.pk], 3)
        self.assertEqual(layer.positions.get().remaining_qty, 3)
        self.assertFalse(InventoryTransaction.objects.filter(tx_type=InvTxType.RECEIVE).exists())

    def test_sale_before_fifo_enabled_returns_as_unverified_cost_at_original_expiry(self):
        from allapp.inventory.models import InventoryCostLayer

        self.pick.batch_no = ""
        self.pick.save()
        with self.settings(INVENTORY_FIFO_ENABLED=False):
            sold = self._checkout(4, stock_zone_type=ZoneType.PICK)
            self.assertEqual(sold.status_code, 201, sold.data)
        with self.settings(INVENTORY_FIFO_ENABLED=True):
            voided = self.client.post(
                f"/api/pos/sales/{sold.data['sale']['id']}/void/", {"reason": "撤销"}, format="json"
            )
            self.assertEqual(voided.status_code, 200, voided.data)
            layer = InventoryCostLayer.objects.get()
            self.assertEqual(layer.cost_quality, InventoryCostLayer.CostQuality.COST_MISSING)
            self.assertIsNone(layer.unit_cost)
            self.assertEqual((layer.batch_no, layer.expiry_date), ("", self.pick.expiry_date))
            self.assertEqual(layer.positions.get().remaining_qty, 4)

    def test_catalog_and_serializer_share_default_and_explicit_scopes(self):
        OwnerWarehouseBinding.objects.get_or_create(owner=self.owner, warehouse=self.warehouse)
        for zone, expected in [(None, 10), (ZoneType.PICK, 4), (ZoneType.STORAGE, 6)]:
            with self.subTest(zone=zone):
                params = {} if zone is None else {"zone_type": zone}
                for lookup in (params, {**params, "include_out_of_stock": 1}):
                    found = self._lookup(**lookup)
                    self.assertEqual(found.status_code, 200, found.data)
                    self.assertEqual(Decimal(found.data["results"][0]["available_qty"]), expected)
                fallback = PosProductSerializer(
                    self.product, context={"warehouse_id": self.warehouse.pk, **params}
                )
                self.assertEqual(Decimal(fallback.data["available_qty"]), expected)

    def test_expiry_day_and_frozen_location_apply_to_catalog_and_checkout(self):
        from django.utils import timezone

        OwnerWarehouseBinding.objects.get_or_create(owner=self.owner, warehouse=self.warehouse)
        today = timezone.now().date()
        self.product.expiry_control = True
        self.product.expiry_basis = "MFG"
        self.product.shelf_life_days = 100
        self.product.expiry_warning_days = 5
        self.product.save()
        for layer, expiry in [(self.pick, today - timedelta(days=1)), (self.storage, today)]:
            layer.expiry_date = expiry
            layer.production_date = expiry - timedelta(days=100)
            layer.save()
        result = self._lookup(include_out_of_stock=1)
        self.assertEqual(Decimal(result.data["results"][0]["available_qty"]), 6)
        self.storage.location.is_frozen = True
        self.storage.location.save(update_fields=["is_frozen"])
        result = self._lookup(include_out_of_stock=1)
        self.assertEqual(Decimal(result.data["results"][0]["available_qty"]), 0)
        self.assertEqual(self._checkout().status_code, 400)
        self.assertFalse(
            InventoryTransaction.objects.filter(product=self.product, tx_type="ISSUE").exists()
        )
        self.storage.location.is_frozen = False
        self.storage.location.save(update_fields=["is_frozen"])
        result = self._checkout()
        self.assertEqual(result.status_code, 201, result.data)
        issued = InventoryTransaction.objects.get(product=self.product, tx_type="ISSUE")
        self.assertEqual(
            (issued.location_id, issued.expiry_date), (self.storage.location_id, today)
        )

    def test_checkout_splits_by_fefo_and_returns_to_original_layers(self):
        refused = self._checkout(11)
        self.assertEqual(refused.status_code, 400, refused.data)
        self.assertFalse(PosSale.objects.exists())
        self.assertFalse(InventoryTransaction.objects.exists())

        created = self._checkout(8, idempotency_key="two-zones")
        self.assertEqual(created.status_code, 201, created.data)
        sale = created.data["sale"]
        replay = self._checkout(8, idempotency_key="two-zones")
        self.assertEqual(replay.status_code, 201, replay.data)
        self.assertEqual(replay.data["sale"]["id"], sale["id"])
        self.assertEqual(
            self._balances(), {self.pick.pk: 0, self.storage.pk: 2, self.returns.pk: 3}
        )
        issued = InventoryTransaction.objects.filter(product=self.product, tx_type=InvTxType.ISSUE)
        self.assertCountEqual(
            issued.values_list("location_id", "batch_no", "qty_delta"),
            [
                (self.pick.location_id, "PICK", Decimal("-4")),
                (self.storage.location_id, "STORAGE", Decimal("-4")),
            ],
        )

        Location.objects.filter(pk__in=[self.pick.location_id, self.storage.location_id]).update(
            is_frozen=True
        )
        returned = self.client.post(
            "/api/pos/returns/",
            {
                "sale_id": sale["id"],
                "idempotency_key": "two-zones-return",
                "reason": "退回原销售批次",
                "lines": [{"sale_line_id": sale["lines"][0]["id"], "qty": "8"}],
                "refunds": [{"method": "CASH", "amount": "80"}],
            },
            format="json",
        )
        self.assertEqual(returned.status_code, 201, returned.data)
        self.assertEqual(
            self._balances(), {self.pick.pk: 4, self.storage.pk: 6, self.returns.pk: 3}
        )

    def test_earlier_storage_expiry_is_picked_first_and_void_restores_both_layers(self):
        self.storage.expiry_date = date(2029, 12, 1)
        self.storage.save()
        created = self._checkout(8)
        self.assertEqual(created.status_code, 201, created.data)
        sale = created.data["sale"]
        self.assertEqual(
            self._balances(), {self.pick.pk: 2, self.storage.pk: 0, self.returns.pk: 3}
        )
        lines = WmsTaskLine.objects.filter(task__source_app="pos", task__ref_no=sale["sale_no"])
        self.assertEqual(lines.count(), 2)
        for layer, qty in [(self.storage, Decimal("6")), (self.pick, Decimal("2"))]:
            with self.subTest(zone=layer.zone_type):
                line = lines.get(from_location_id=layer.location_id)
                self.assertEqual(line.qty_done, qty)
                self.assertEqual(line.plan_meta["source_inventory_detail_id"], layer.pk)
                tx = InventoryTransaction.objects.get(
                    src_model="WmsTask",
                    src_id=line.task_id,
                    src_line_id=line.pk,
                    tx_type=InvTxType.ISSUE,
                )
                self.assertEqual(tx.qty_delta, -qty)
                self.assertEqual(tx.location_id, layer.location_id)
                self.assertEqual(tx.batch_no, layer.batch_no)
                self.assertEqual(tx.expiry_date, layer.expiry_date)

        Location.objects.filter(pk__in=[self.pick.location_id, self.storage.location_id]).update(
            is_frozen=True
        )
        voided = self.client.post(
            f"/api/pos/sales/{sale['id']}/void/", {"reason": "撤销"}, format="json"
        )
        self.assertEqual(voided.status_code, 200, voided.data)
        self.assertEqual(
            self._balances(), {self.pick.pk: 4, self.storage.pk: 6, self.returns.pk: 3}
        )

    def test_excluded_zones_cannot_be_selected_for_new_sales(self):
        for zone in ZoneType:
            if zone in (ZoneType.PICK, ZoneType.STORAGE):
                continue
            with self.subTest(zone=zone):
                lookup = self._lookup(zone_type=zone)
                self.assertEqual(lookup.status_code, 400)
                self.assertIn("拣货区和存储区", lookup.data["detail"])
                failed = self._checkout(stock_zone_type=zone)
                self.assertEqual(failed.status_code, 400, failed.data)
                self.assertIn("stock_zone_type", failed.data)
        self.assertFalse(PosSale.objects.exists())
        self.assertFalse(InventoryTransaction.objects.exists())

    def test_historical_single_zone_sale_can_replay_and_void(self):
        request = {"stock_zone_type": ZoneType.RETURN, "idempotency_key": "pre-upgrade-sale"}
        # Before the dual-zone rule any valid zone could be passed at checkout.
        with patch("allapp.pos.services.POS_SALE_ZONE_TYPES", tuple(ZoneType)):
            created = self._checkout(**request)
        self.assertEqual(created.status_code, 201, created.data)
        sale_id = created.data["sale"]["id"]
        replay = self._checkout(**request)
        self.assertEqual(replay.status_code, 201, replay.data)
        self.assertEqual(replay.data["sale"]["id"], sale_id)
        changed = self._checkout(2, **request)
        self.assertEqual(changed.status_code, 400, changed.data)
        self.assertEqual(
            self._balances(), {self.pick.pk: 4, self.storage.pk: 6, self.returns.pk: 2}
        )
        voided = self.client.post(
            f"/api/pos/sales/{sale_id}/void/", {"reason": "撤销"}, format="json"
        )
        self.assertEqual(voided.status_code, 200, voided.data)
        self.assertEqual(
            self._balances(), {self.pick.pk: 4, self.storage.pk: 6, self.returns.pk: 3}
        )

    def test_legacy_request_key_cannot_be_replayed_by_another_cashier_or_warehouse(self):
        request = {"idempotency_key": "shared-terminal-key"}
        created = self._checkout(**request)
        self.assertEqual(created.status_code, 201, created.data)
        sale = PosSale.objects.get()
        other_cashier = get_user_model().objects.create_user(
            username="other-zone-cashier", warehouse=self.warehouse
        )
        other_cashier.user_permissions.add(Permission.objects.get(codename="add_possale"))
        self.open_shift(other_cashier)
        self.client.force_authenticate(other_cashier)
        for fingerprint in (sale.idempotency_fingerprint, ""):
            with self.subTest(fingerprint_exists=bool(fingerprint)):
                PosSale.objects.filter(pk=sale.pk).update(idempotency_fingerprint=fingerprint)
                rejected = self._checkout(**request)
                self.assertEqual(rejected.status_code, 400, rejected.data)
                self.assertIn("idempotency_key", rejected.data)

        self.user.warehouse = Warehouse.objects.create(code="POS-MOVED", name="Other Warehouse")
        self.user.save(update_fields=["warehouse"])
        self.client.force_authenticate(self.user)
        rejected = self._checkout(**request)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertIn("idempotency_key", rejected.data)
        self.assertEqual(PosSale.objects.count(), 1)
        self.assertEqual(
            self._balances(), {self.pick.pk: 3, self.storage.pk: 6, self.returns.pk: 3}
        )
