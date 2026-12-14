from __future__ import annotations

import io
from dataclasses import dataclass

from django.db.models import Prefetch, Q
from rest_framework.exceptions import PermissionDenied

from allapp.accounts.access import AccessScope
from allapp.baseinfo.models import Owner, OwnerWarehouseBinding

from .excel_import import (
    IMPORT_SHEET_NAME,
    PACKAGE_HEADERS,
    PACKAGE_SHEET_NAME,
    PRODUCT_HEADERS,
    _add_template_validations,
    _match_package_uom,
    _write_import_sheet,
    _write_instruction_sheet,
    _write_meta_sheet,
    _write_package_sheet,
    _write_reference_sheet,
)
from .models import Brand, Product, ProductCategory, ProductPackage, ProductUom
from .permissions import can_view_all_owner_products

MISSING_GTIN_SHEET_NAME = "无标准条码商品"
MISSING_GTIN_HEADERS = (
    "商品名称",
    "商品编码",
    "规格",
    "品牌",
    "基本单位",
    "默认价格",
    "材质",
    "厂家",
    "原产国",
    "货主名称",
)


@dataclass(frozen=True)
class ProductExportAccess:
    allowed_owner_ids: frozenset[int] | None


def resolve_product_export_access(user) -> ProductExportAccess:
    if not user or not getattr(user, "is_authenticated", False):
        raise PermissionDenied("请先登录。")
    if not (getattr(user, "is_superuser", False) or user.has_perm("products.view_product")):
        raise PermissionDenied("当前账号没有商品查看权限。")
    if can_view_all_owner_products(user):
        return ProductExportAccess(allowed_owner_ids=None)

    scope = AccessScope.for_user(user)
    if not scope.is_valid:
        raise PermissionDenied("当前账号没有有效的角色数据范围。")
    owner_ids = set(scope.owner_ids)
    if scope.warehouse_ids:
        owner_ids.update(
            OwnerWarehouseBinding.objects.filter(
                warehouse_id__in=scope.warehouse_ids,
                is_active=True,
                owner__is_active=True,
            ).values_list("owner_id", flat=True)
        )
    if not owner_ids:
        raise PermissionDenied("当前账号没有可导出的货主范围。")
    return ProductExportAccess(allowed_owner_ids=frozenset(owner_ids))


def can_export_products(user) -> bool:
    try:
        resolve_product_export_access(user)
    except PermissionDenied:
        return False
    return True


def export_owner_queryset(user, *, search=""):
    access = resolve_product_export_access(user)
    queryset = Owner.objects.filter(is_active=True).order_by("code", "id")
    if access.allowed_owner_ids is not None:
        queryset = queryset.filter(pk__in=access.allowed_owner_ids)
    search = (search or "").strip()
    if search:
        queryset = queryset.filter(Q(code__icontains=search) | Q(name__icontains=search))
    return queryset


def resolve_export_owner(user, owner_id) -> Owner:
    try:
        owner_id = int(owner_id)
    except (TypeError, ValueError) as exc:
        raise PermissionDenied("请选择有效货主。") from exc
    owner = export_owner_queryset(user).filter(pk=owner_id).first()
    if owner is None:
        raise PermissionDenied("当前账号无权导出该货主的商品。")
    return owner


def missing_gtin_product_queryset(user):
    """Return visible, non-deleted products whose standard trade barcode is blank."""

    access = resolve_product_export_access(user)
    queryset = (
        Product.objects.filter(owner__is_active=True, owner__is_deleted=False)
        .filter(Q(gtin__isnull=True) | Q(gtin=""))
        .select_related("owner", "brand", "base_uom")
        .order_by("owner__name", "code", "id")
    )
    if access.allowed_owner_ids is not None:
        queryset = queryset.filter(owner_id__in=access.allowed_owner_ids)
    return queryset


def build_missing_gtin_export_workbook(user) -> tuple[bytes, int]:
    """Build the scoped label-data workbook used by the PDA home-page export."""

    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = MISSING_GTIN_SHEET_NAME
    sheet.freeze_panes = "A2"

    for column, header in enumerate(MISSING_GTIN_HEADERS, start=1):
        cell = sheet.cell(row=1, column=column, value=header)
        cell.data_type = "s"
        cell.number_format = "@"
        cell.font = Font(bold=True)

    product_count = 0
    queryset = missing_gtin_product_queryset(user)
    for row_number, product in enumerate(queryset.iterator(chunk_size=2000), start=2):
        values = (
            product.name,
            product.code,
            product.spec,
            product.brand.name if product.brand_id else None,
            product.base_uom.name,
            product.price,
            product.material_quality,
            product.vender,
            product.origin_country,
            product.owner.name,
        )
        for column, value in enumerate(values, start=1):
            if column == 6:
                cell = sheet.cell(row=row_number, column=column, value=value)
                cell.number_format = "0.00"
                continue
            cell = sheet.cell(row=row_number, column=column, value=str(value or ""))
            # Force strings so leading zeroes survive and formula-looking values stay inert.
            cell.data_type = "s"
            cell.number_format = "@"
        product_count += 1

    sheet.auto_filter.ref = f"A1:{get_column_letter(len(MISSING_GTIN_HEADERS))}{product_count + 1}"
    for column, width in enumerate((40, 24, 30, 24, 14, 16, 20, 36, 14, 24), start=1):
        sheet.column_dimensions[get_column_letter(column)].width = width

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue(), product_count


def build_product_export_workbook(owner: Owner) -> tuple[bytes, int, int]:
    return _build_product_export_workbook(
        [(owner.code, owner.name)], Product.objects.filter(owner=owner)
    )


def build_all_product_export_workbook(user) -> tuple[bytes, int, int]:
    """Export all non-deleted product archives in the user's permitted owner scope."""

    owners = list(export_owner_queryset(user).values_list("id", "code", "name"))
    return _build_product_export_workbook(
        [(code, name) for _owner_id, code, name in owners],
        Product.objects.filter(owner_id__in=[owner_id for owner_id, _code, _name in owners]),
    )


def _build_product_export_workbook(owners, products) -> tuple[bytes, int, int]:
    from openpyxl import Workbook

    uoms = list(
        ProductUom.objects.filter(is_active=True)
        .order_by("code")
        .values_list("code", "name", "kind", "decimal_places")
    )
    categories = [
        (category.code, category.full_path)
        for category in ProductCategory.objects.filter(is_active=True)
        .select_related("parent__parent")
        .order_by("code")
        if category.has_active_path()
    ]
    brands = list(Brand.objects.filter(is_active=True).order_by("code").values_list("code", "name"))

    workbook = Workbook()
    instructions = workbook.active
    instructions.title = "填写说明"
    product_sheet = workbook.create_sheet(IMPORT_SHEET_NAME)
    package_sheet = workbook.create_sheet(PACKAGE_SHEET_NAME)
    refs = workbook.create_sheet("基础资料")
    meta = workbook.create_sheet("_meta")
    _write_instruction_sheet(instructions)
    _write_import_sheet(product_sheet)
    _write_package_sheet(package_sheet)
    _write_reference_sheet(refs, owners, uoms, categories, brands)
    _write_meta_sheet(meta)
    _add_template_validations(
        workbook, product_sheet, package_sheet, owners, uoms, categories, brands
    )

    products = (
        products.select_related(
            "owner", "category__parent__parent", "brand", "base_uom", "carton_package__uom"
        )
        .prefetch_related(
            Prefetch(
                "packages",
                queryset=ProductPackage.objects.select_related("uom").order_by(
                    "sort_order", "uom__code", "id"
                ),
                to_attr="export_packages",
            )
        )
        .order_by("owner__code", "code", "id")
    )
    product_count = 0
    package_count = 0
    package_unit_labels = {}
    package_row_number = 2
    for product_row_number, product in enumerate(products.iterator(chunk_size=2000), start=2):
        _write_safe_row(
            product_sheet,
            product_row_number,
            PRODUCT_HEADERS,
            _product_values(product),
        )
        product_count += 1
        for package in product.export_packages:
            if package.uom_id not in package_unit_labels:
                name = package.uom.name.strip()
                matched, error = _match_package_uom(name, allow_name=True)
                package_unit_labels[package.uom_id] = (
                    name
                    if name and not error and matched.pk == package.uom_id
                    else package.uom.code
                )
            _write_safe_row(
                package_sheet,
                package_row_number,
                PACKAGE_HEADERS,
                _package_values(product, package, unit_label=package_unit_labels[package.uom_id]),
            )
            package_row_number += 1
            package_count += 1

    if product_count > 1000:
        instructions.append(
            [
                "回导限制",
                f"本档案包含 {product_count} 条商品；系统单次最多导入 1000 条，请拆分后回导。",
            ]
        )
    meta.sheet_state = "hidden"
    workbook.active = workbook.sheetnames.index(IMPORT_SHEET_NAME)
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue(), product_count, package_count


def _write_safe_row(sheet, row_number, headers, values):
    for column, header in enumerate(headers, start=1):
        value = values.get(header)
        cell = sheet.cell(row=row_number, column=column, value=value)
        if isinstance(value, str):
            cell.data_type = "s"
        if header in {
            "货主编码",
            "货主商品编码",
            "分类",
            "品牌编码",
            "基本单位",
            "标准贸易条码",
            "零码",
            "箱码",
            "箱码对应包装单位编码",
            "外部系统商品编码",
            "包装单位",
            "包装条码",
        }:
            cell.number_format = "@"


def _yes_no(value):
    if value is None:
        return None
    return "是" if value else "否"


def _product_values(product):
    return {
        "货主编码": product.owner.code,
        "货主商品编码": product.code,
        "标准贸易条码": product.gtin,
        "商品名称": product.name,
        "分类": product.category.full_path if product.category_id else None,
        "基本单位": product.base_uom.name,
        "基本单位数量": None,
        "规格": product.spec,
        "型号": product.model,
        "品牌": product.brand.name if product.brand_id else "",
        "品牌型号": product.brand_model,
        "品牌编码": product.brand.code if product.brand_id else None,
        "零码": product.unit_barcode,
        "箱码": product.carton_barcode,
        "箱码对应包装单位编码": (
            product.carton_package.uom.code if product.carton_package_id else None
        ),
        "外部系统商品编码": product.external_code,
        "默认价格": product.price,
        "进价": product.purchase_price,
        "最低价格": product.min_price,
        "最高折扣%": product.max_discount,
        "重量kg": product.weight,
        "体积m³": product.volume,
        "净含量g": product.net_content,
        "厂家": product.vender,
        "材质": product.material_quality,
        "描述": product.description,
        "最低库存": product.min_stock,
        "最高库存": product.max_stock,
        "序列号管理": _yes_no(product.serial_control),
        "批次管理": _yes_no(product.batch_control),
        "启用": _yes_no(product.is_active),
        "保质期管理": _yes_no(product.requires_expiry_dates),
        "效期基准": product.expiry_basis,
        "保质期天数": product.shelf_life_days,
        "入库有效天数": product.inbound_valid_days,
        "效期预警天数": product.expiry_warning_days,
        "FEFO": _yes_no(product.fefo_required),
    }


def _package_values(product, package, *, unit_label):
    return {
        "货主编码": product.owner.code,
        "货主商品编码": product.code,
        "包装单位": unit_label,
        "包装换算数量": package.qty_in_base,
        "包装条码": package.barcode,
        "长cm": package.length_cm,
        "宽cm": package.width_cm,
        "高cm": package.height_cm,
        "毛重kg": package.gross_weight_kg,
        "体积m³": package.volume_m3,
        "体积自动计算": _yes_no(package.volume_auto),
        "可直接拣配": _yes_no(package.is_pickable),
        "采购默认": _yes_no(package.is_purchase_default),
        "销售默认": _yes_no(package.is_sales_default),
        "启用": _yes_no(package.is_active),
        "排序": package.sort_order,
    }
