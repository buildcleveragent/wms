from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase

from allapp.core.data_accuracy import reconcile_inventory_accuracy
from allapp.inventory.models import InventoryDetail, InventoryTransaction
from allapp.inventory.sale_eligibility import require_sale_layers, sale_layers
from allapp.locations.models import Location
from allapp.outbound.test_reorder import ReorderFixture


class SaleEligibilityTests(ReorderFixture, TestCase):
    def test_serial_write_guard_covers_stock_holds_and_ledger(self):
        self.product.serial_control = True
        self.product.save()
        self.stock.product = self.product
        self.stock.serial_no = "UNSPLIT"
        self.stock.onhand_qty = 1
        self.stock.locked_qty = self.stock.allocated_qty = self.stock.damaged_qty = 0
        self.stock.save()
        scope = InventoryDetail.objects.filter(pk=self.stock.pk)
        half = Decimal("0.5000")
        for field in ("onhand_qty", "allocated_qty", "locked_qty", "damaged_qty"):
            with self.subTest(field=field):
                stock = scope.get()
                setattr(stock, field, half)
                with self.assertRaisesMessage(ValidationError, "序列号"):
                    stock.save()
                with self.assertRaisesMessage(ValidationError, "序列号"), transaction.atomic():
                    scope.update(**{field: half}, available_qty=half)
                self.assertEqual(scope.get().available_qty, 1)
        for delta in (half, -half, 2, -2):
            with self.subTest(delta=delta), self.assertRaisesMessage(ValidationError, "序列号"):
                InventoryTransaction.objects.create(
                    product=self.product,
                    owner=self.owner,
                    warehouse=self.stock.warehouse,
                    location=self.stock.location,
                    serial_no=self.stock.serial_no,
                    qty_delta=delta,
                    tx_type="RECEIVE" if delta > 0 else "ISSUE",
                    src_model="InventoryDetail",
                    src_id=self.stock.pk,
                )

    def test_legacy_fractional_serial_is_excluded_and_reported_even_with_stale_flag(self):
        self.product.serial_control = True
        self.product.save()
        scope = InventoryDetail.objects.filter(pk=self.stock.pk)
        scope.update(
            serial_no="LEGACY",
            serial_no_norm="LEGACY",
            product_serial_control=False,
            onhand_qty=1,
            allocated_qty=Decimal("0.5"),
            damaged_qty=0,
            locked_qty=0,
            available_qty=Decimal("0.5"),
        )
        self.assertFalse(sale_layers(scope).exists())
        result = reconcile_inventory_accuracy(owner_id=self.owner.pk)
        check = next(
            row for row in result["checks"] if row["name"] == "inventory_serial_tracking_integrity"
        )
        self.assertEqual(check["issue_count"], 1)
        self.assertIn("allocated_qty_not_whole", check["samples"][0]["problems"])

    def test_only_owner_requires_a_nonblank_lot_and_previously_reserved_stock_is_rechecked(self):
        scope = InventoryDetail.objects.filter(pk=self.stock.pk)
        for collect in (True, False):
            self.product.batch_control = collect
            self.product.save()
            for required in (False, True):
                self.owner.require_batch_traceability = required
                self.owner.save()
                for lot in ("", "  ", "\t", "\u3000", "0001"):
                    with self.subTest(collect=collect, required=required, lot=lot):
                        scope.update(batch_no=lot)
                        allowed = not required or bool(lot.strip())
                        self.assertEqual(sale_layers(scope).exists(), allowed)
                        if allowed:
                            require_sale_layers([self.stock])
                        else:
                            with self.assertRaisesMessage(ValidationError, "批次号"):
                                require_sale_layers([self.stock])

    def test_invalid_known_dates_are_excluded_even_without_expiry_management(self):
        today = date(2026, 12, 13)
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        scope = InventoryDetail.objects.filter(pk=self.stock.pk)
        self.assertFalse(self.product.expiry_control)
        for production, expiry, expected in [
            (None, None, True),
            (yesterday, None, True),
            (None, yesterday, False),
            (yesterday, today, True),
            (today, today, True),
            (tomorrow, today, False),
            (tomorrow + timedelta(days=1), tomorrow, False),
        ]:
            with self.subTest(production=production, expiry=expiry):
                scope.update(production_date=production, expiry_date=expiry)
                self.assertEqual(
                    sale_layers(scope, now=datetime(2026, 12, 13, 12)).exists(), expected
                )

    def test_serial_must_match_the_unique_key_even_after_reservation(self):
        scope = InventoryDetail.objects.filter(pk=self.stock.pk)
        self.product.serial_control = True
        self.product.save()
        scope.update(
            onhand_qty=1,
            allocated_qty=1,
            locked_qty=0,
            damaged_qty=0,
            available_qty=0,
            product_serial_control=True,
            serial_no="SN1",
            serial_no_norm="SN1",
        )
        self.stock.refresh_from_db()
        require_sale_layers([self.stock])
        for raw, normalized in [
            ("", None),
            ("", "SN1"),
            ("  ", "  "),
            ("\t", "\t"),
            ("SN1", None),
            ("SN1", "SN2"),
            ("ŚN1", "SN1"),
        ]:
            with self.subTest(raw=raw, normalized=normalized):
                scope.update(serial_no=raw, serial_no_norm=normalized)
                self.assertFalse(sale_layers(scope).exists())
                with self.assertRaisesMessage(ValidationError, "序列号"):
                    require_sale_layers([self.stock])
        scope.update(
            serial_no="SN1",
            serial_no_norm="SN1",
            product_serial_control=False,
            onhand_qty=2,
            available_qty=1,
        )
        self.assertFalse(sale_layers(scope).exists())

    def test_shanghai_midnight_inclusive_expiry_and_controlled_source_requirements(self):
        monday = date(2026, 11, 16)
        self.stock.expiry_date = monday
        self.stock.production_date = monday - timedelta(days=3)
        self.stock.save()
        self.product.expiry_control = True
        self.product.expiry_basis = "MFG"
        self.product.shelf_life_days = 3
        self.product.expiry_warning_days = 1
        self.product.save()
        scope = InventoryDetail.objects.filter(pk=self.stock.pk)
        before_midnight = datetime(2026, 11, 16, 15, 59, tzinfo=timezone.utc)
        at_midnight = datetime(2026, 11, 16, 16, 0, tzinfo=timezone.utc)
        self.assertTrue(sale_layers(scope, now=before_midnight).exists())
        self.assertFalse(sale_layers(scope, now=at_midnight).exists())
        scope.update(production_date=None)
        self.assertFalse(sale_layers(scope, now=before_midnight).exists())
        self.product.expiry_basis = "INBOUND"
        self.product.inbound_valid_days = 3
        self.product.shelf_life_days = None
        self.product.save()
        self.assertTrue(sale_layers(scope, now=before_midnight).exists())
        scope.update(expiry_date=None)
        self.assertFalse(sale_layers(scope, now=before_midnight).exists())
        self.product.expiry_control = False
        self.product.save()
        self.assertTrue(sale_layers(scope, now=at_midnight).exists())
        for field, value in [
            ("is_frozen", True),
            ("is_disabled", True),
            ("is_active", False),
            ("is_deleted", True),
        ]:
            with self.subTest(field=field):
                Location.all_objects.filter(pk=self.loc.pk).update(**{field: value})
                self.assertFalse(sale_layers(scope).exists())
                Location.all_objects.filter(pk=self.loc.pk).update(**{field: not value})

    def test_owner_approve_reserves_only_valid_fefo_stock(self):
        from django.utils import timezone as django_timezone

        from allapp.tasking.models import WmsTaskLine

        today = django_timezone.now().date()
        self.product.expiry_control = True
        self.product.expiry_basis = "MFG"
        self.product.shelf_life_days = 100
        self.product.expiry_warning_days = 5
        self.product.save()
        self.stock.production_date = today - timedelta(days=101)
        self.stock.expiry_date = today - timedelta(days=1)
        self.stock.save()
        valid = InventoryDetail.objects.create(
            owner=self.owner,
            warehouse=self.wh,
            product=self.product,
            location=self.loc,
            production_date=today - timedelta(days=95),
            expiry_date=today + timedelta(days=5),
            onhand_qty=7,
        )
        order = self.make_order(approval_status="OWNER_PENDING")
        item = order.lines.create(product=self.product, base_qty=3, base_price=10)
        order.owner_approve(by_user=self.manager, allow_backorder=False)
        self.stock.refresh_from_db()
        valid.refresh_from_db()
        self.assertEqual(self.stock.allocated_qty, 1)
        self.assertEqual(valid.allocated_qty, 3)
        pick = WmsTaskLine.objects.get(src_model="OutboundOrderLine", src_id=item.pk)
        self.assertEqual(pick.plan_meta["inventory_detail_id"], valid.pk)
        self.assertEqual(pick.qty_plan, 3)
