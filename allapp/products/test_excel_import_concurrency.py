import io
import threading
from concurrent.futures import ThreadPoolExecutor

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections
from django.test import TransactionTestCase
from openpyxl import Workbook
from rest_framework.test import APIClient

from allapp.baseinfo.models import Owner, OwnerWarehouseBinding
from allapp.inventory.models import InventoryDetail
from allapp.locations.models import Location, Subwarehouse, Warehouse

from .excel_import import IMPORT_SHEET_NAME, OWNER_NAME_PRODUCT_HEADERS, PRODUCT_HEADERS
from .models import Brand, Product, ProductCategory, ProductImportBatch, ProductUom


class ProductImportConcurrencyTests(TransactionTestCase):
    def test_concurrent_unidentified_receipts_share_one_archive(self):
        self._assert_concurrent_receipts_share_one_archive(use_owner_names=False)

    def test_concurrent_owner_name_receipts_share_one_archive(self):
        self._assert_concurrent_receipts_share_one_archive(use_owner_names=True)

    def test_concurrent_retries_share_one_receipt(self):
        self._assert_concurrent_receipts_share_one_archive(use_owner_names=True, retry=True)

    def test_concurrent_empty_batch_numbers_on_two_devices_share_one_receipt(self):
        self._assert_concurrent_receipts_share_one_archive(use_owner_names=True, auto=True)

    def _assert_concurrent_receipts_share_one_archive(
        self, *, use_owner_names, retry=False, auto=False
    ):
        owner = Owner.objects.create(code="IMP-CON", name="并发导入货主")
        uom = ProductUom.objects.create(code="IMP-EA", name="件")
        brand = Brand.objects.create(code="IMP-BRAND", name="并发品牌")
        category = ProductCategory.objects.create(code="IMP-CAT", name="并发分类")
        user = get_user_model().objects.create_superuser(username="import-concurrency")
        warehouse = Warehouse.objects.create(code="IMP-WH", name="并发仓库")
        subwarehouse = Subwarehouse.objects.create(warehouse=warehouse, code="IMPSW", name="子仓")
        location = Location.objects.create(
            warehouse=warehouse, subwarehouse=subwarehouse, code="IMPSW-01-01-01", name="收货位"
        )
        warehouse.default_receive_location = location
        warehouse.save(update_fields=["default_receive_location"])
        OwnerWarehouseBinding.objects.create(owner=owner, warehouse=warehouse)
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = IMPORT_SHEET_NAME
        headers = OWNER_NAME_PRODUCT_HEADERS if use_owner_names else PRODUCT_HEADERS
        sheet.append(list(headers))
        row = {
            "货主编码": owner.code,
            "货主名称": owner.name,
            "商品名称": "并发无码商品",
            "品牌编码": brand.code,
            "型号": "原味",
            "规格": "500g",
            "基本单位": uom.name,
            "分类": category.name,
            "基本单位数量": 2,
        }
        sheet.append([row.get(header) for header in headers])
        output = io.BytesIO()
        workbook.save(output)
        content = output.getvalue()
        barrier = threading.Barrier(2)

        def upload(key):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(get_user_model().objects.get(pk=user.pk))
                barrier.wait(timeout=10)
                response = client.post(
                    "/api/products/import-excel/",
                    {
                        "file": SimpleUploadedFile("products.xlsx", content),
                        "warehouse_id": warehouse.pk,
                        "request_id": key,
                        "auto_batch": "1" if auto else "0",
                    },
                    format="multipart",
                )
                return response.status_code, response.data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            keys = ["delivery-1", "delivery-1" if retry else "delivery-2"]
            futures = [executor.submit(upload, key) for key in keys]
            responses = [future.result(timeout=30) for future in futures]

        self.assertEqual([status for status, _ in responses], [200, 200], responses)
        if retry or auto:
            self.assertEqual(sum(data["idempotent"] for _, data in responses), 1)
            self.assertEqual(responses[0][1]["receipts"], responses[1][1]["receipts"])
            self.assertEqual(responses[0][1]["request_id"], responses[1][1]["request_id"])
        else:
            self.assertEqual(sum(data["created_count"] for _, data in responses), 1)
            self.assertEqual(sum(data["reused_count"] for _, data in responses), 1)
        self.assertEqual(ProductImportBatch.objects.count(), 1 if retry or auto else 2)
        product = Product.objects.get(owner=owner)
        self.assertEqual(
            InventoryDetail.objects.get(product=product).onhand_qty, 2 if retry or auto else 4
        )
        owner.refresh_from_db()
        self.assertEqual(owner.next_sku_sequence, 2)
