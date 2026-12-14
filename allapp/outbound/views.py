# allapp/outbound/views.py  或  allapp/outbound/api_views.py
import hashlib
import json
import logging
import re
from datetime import datetime
from datetime import timezone as datetime_timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import (
    DecimalField,
    Exists,
    F,
    Max,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from allapp.accounts.access import AccessScope
from allapp.accounts.audit import record_audit_event
from allapp.accounts.models import UserRoleScope
from allapp.baseinfo.customer_access import active_bindings, customer_code, customers_for_owner
from allapp.baseinfo.owner_warehouse_access import owner_ids_for_warehouses
from allapp.billing.enums import PeriodStatus
from allapp.billing.models import BillingPeriod
from allapp.core.utils.log_context import build_log_payload
from allapp.inventory.locking import (
    lock_warehouses_for_inventory_write,
    run_inventory_write_with_retry,
)
from allapp.inventory.models import PostingJournal
from allapp.inventory.sale_eligibility import sale_layers
from allapp.outbound import services as outbound_services
from allapp.outbound.amounts import line_amount as calculate_line_amount
from allapp.outbound.assisted_history import (
    assisted_history_queryset,
)
from allapp.outbound.assisted_history import build_stats as build_assisted_outbound_stats
from allapp.outbound.assisted_history import (
    filter_history_queryset,
)
from allapp.outbound.assisted_history import history_options as assisted_history_options
from allapp.outbound.assisted_history import (
    serialize_history_order,
)
from allapp.outbound.authz import (
    apply_legacy_scope,
    assisted_task_queryset,
    can_review_task_actions,
    can_self_review_assisted_task,
    can_use_task_actions,
    get_assisted_order_for_task,
    is_assisted_operator,
    require_assisted_operator,
    require_legacy_action,
    strict_order_queryset,
    strict_pick_queryset,
)
from allapp.outbound.drop_ship_import import (
    DropShipImportFileError,
    import_drop_ship_workbook,
)
from allapp.outbound.enums import PricingStatus
from allapp.outbound.models import OutboundOrderLine
from allapp.outbound.ownership import transfer_for_order, transfer_summary
from allapp.outbound.serializers import (
    AssistedOutboundOrderCreateSerializer,
    ConfirmPricingSerializer,
    OutboundOrderCreateSerializer,
    OutboundOrderDraftUpdateSerializer,
    OutboundOrderReadSerializer,
)
from allapp.outbound.warehouse_access import (
    owner_can_use_warehouse,
    owner_warehouse_ids,
    owner_warehouse_queryset,
)
from allapp.products.identifier_lookup import filter_by_product_search
from allapp.products.pricing import InvalidSalePriceRule
from allapp.tasking import services as task_services
from allapp.tasking.models import WmsTask, WmsTaskLine
from allapp.tasking.serializers import PickQuantityField
from allapp.tasking.services import _run_posting_handler, adjust_pick_line_qty

from ..products.models import ProductPackage
from .models import OutboundOrder
from .pricing import has_reference_price, pricing_applies, sale_minimum, saved_pricing_lines

logger = logging.getLogger(__name__)


# 放到 OutboundOrderViewSet 类中
@action(detail=True, methods=["post"], url_path="confirm-pricing")
@transaction.atomic
def confirm_pricing(self, request, pk=None):
    order = self.get_object()

    locked_period_exists = BillingPeriod.objects.filter(
        owner_id=order.owner_id,
        warehouse_id=order.warehouse_id,
        start_date__lte=order.biz_date,
        end_date__gte=order.biz_date,
        status__in=[PeriodStatus.CLOSED, PeriodStatus.INVOICED],
    ).exists()
    if locked_period_exists:
        return Response(
            {"detail": "该订单所属账期已关账或已开票，禁止确认/修改价格。"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    serializer = ConfirmPricingSerializer(
        data=request.data,
        context={"order": order, "request": request},
    )
    serializer.is_valid(raise_exception=True)

    lines_map = {
        line.id: line
        for line in OutboundOrderLine.objects.select_for_update().filter(
            order=order,
            is_deleted=False,
        )
    }

    total_amount = Decimal("0.00")
    sale_mini = hasattr(order, "sale_mini_mapping")
    for item in serializer.validated_data["lines"]:
        line = lines_map[item["line_id"]]
        line.base_price = item["base_price"]

        line_amount = calculate_line_amount(line.base_qty, line.base_price, sale_mini=sale_mini)
        line.final_line_amount = line_amount
        line.save(update_fields=["base_price", "final_line_amount", "updated_at"])
        total_amount += line_amount

    order.final_order_amount = total_amount.quantize(Decimal("0.01"))
    order.pricing_status = PricingStatus.CONFIRMED
    order.priced_at = timezone.now()
    order.priced_by = request.user
    order.save(
        update_fields=[
            "final_order_amount",
            "pricing_status",
            "priced_at",
            "priced_by",
            "updated_at",
        ]
    )

    return Response(
        OutboundOrderReadSerializer(order, context={"request": request}).data,
        status=status.HTTP_200_OK,
    )


class DefaultPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 100


class ReceiveProductPagination(PageNumberPagination):
    page_size = 300
    page_size_query_param = "page_size"
    max_page_size = 500


class ProductPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 100


class AssistedHistoryPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class IdempotencyConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "request_id 已用于不同的代办出库请求。"
    default_code = "idempotency_conflict"


class StandardOrderIdempotencyConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "本次幂等键已用于不同的标准订单请求，请重新开单。"
    default_code = "idempotency_conflict"


class StaleOrderEdit(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "stale_order_edit"
    default_detail = "订单已被其他会话修改，请重新加载。"

    def __init__(self, current_updated_at):
        detail = {
            "code": self.default_code,
            "detail": self.default_detail,
            "current_updated_at": serializers.DateTimeField().to_representation(current_updated_at),
        }
        super().__init__(detail=detail, code=self.default_code)


STANDARD_ORDER_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")


def _catalog_scope(request):
    scope = AccessScope.for_user(request.user)
    if not scope.is_valid:
        raise PermissionDenied("账号没有有效的角色数据范围。")
    return scope


def _warehouse_owner_ids(scope):
    """Resolve owners explicitly authorized for the scoped warehouses."""

    if not scope.is_valid or not scope.warehouse_ids:
        return frozenset()
    return owner_ids_for_warehouses(scope.warehouse_ids)


def _catalog_owner_ids(scope):
    if scope.is_global:
        return None
    if scope.owner_ids:
        return scope.owner_ids
    return _warehouse_owner_ids(scope)


def _parse_catalog_id(value, field_name):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError({field_name: "必须是有效整数。"})


def _resolve_product_owner_scope(request, *, param_name="owner", default_to_user_owner=True):
    scope = _catalog_scope(request)
    requested_owner = _parse_catalog_id(request.query_params.get(param_name), param_name)
    allowed_owner_ids = _catalog_owner_ids(scope)
    if scope.is_global:
        if requested_owner:
            return requested_owner
        return None
    if requested_owner is not None and requested_owner not in allowed_owner_ids:
        raise PermissionDenied("无权查看该货主档案或商品。")
    if requested_owner is not None:
        return requested_owner
    if scope.owner_ids:
        return next(iter(scope.owner_ids))
    return None


def _resolve_inventory_warehouse_scope(request):
    scope = _catalog_scope(request)
    requested_wh = _parse_catalog_id(request.query_params.get("warehouse_id"), "warehouse_id")
    if scope.is_global:
        return frozenset({requested_wh}) if requested_wh else None
    if scope.warehouse_ids:
        if requested_wh is not None and requested_wh not in scope.warehouse_ids:
            raise PermissionDenied("无权查看该仓库库存。")
        return frozenset({requested_wh}) if requested_wh else scope.warehouse_ids
    # Owner roles may inspect only explicitly associated warehouses.  This is
    # independent from the user's role scope: the role remains owner-bound.
    if scope.owner_ids:
        allowed_warehouses = owner_warehouse_ids(scope.single_owner_id)
        if requested_wh is not None and requested_wh not in allowed_warehouses:
            raise PermissionDenied("无权查看该仓库库存。")
        return frozenset({requested_wh}) if requested_wh else allowed_warehouses
    return frozenset()


def _product_carton_info(product):
    """Return replenish UOM code and its conversion from prefetched packages."""

    replenish_uom = getattr(product, "replenish_uom", None)
    unit_code = getattr(replenish_uom, "code", None)
    if not unit_code or not product.replenish_uom_id:
        return unit_code, None

    package = next(
        (
            candidate
            for candidate in product.packages.all()
            if candidate.uom_id == product.replenish_uom_id
        ),
        None,
    )
    return unit_code, getattr(package, "qty_in_base", None)


class WarehouseViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Warehouses explicitly enabled for the authenticated owner role."""

    permission_classes = [IsAuthenticated]
    pagination_class = None

    def list(self, request, *args, **kwargs):
        scope = _catalog_scope(request)
        owner_id = scope.single_owner_id
        if not owner_id:
            raise PermissionDenied("当前账号没有单一有效货主范围。")
        warehouses = owner_warehouse_queryset(owner_id)
        return Response(
            [
                {"id": warehouse.id, "code": warehouse.code, "name": warehouse.name}
                for warehouse in warehouses
            ]
        )


class ProductViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    pagination_class = ProductPagination

    def list(self, request, *args, **kwargs):
        Product = apps.get_model("products", "Product")
        scope = _catalog_scope(request)
        allowed_owner_ids = _catalog_owner_ids(scope)

        owner_id = _resolve_product_owner_scope(
            request,
            param_name="owner",
            default_to_user_owner=False,
        )
        if not owner_id and allowed_owner_ids is not None and not allowed_owner_ids:
            ctx, ctx_text = build_log_payload(
                user=request.user,
                warehouse_id=request.query_params.get("warehouse_id"),
            )
            logger.warning("outbound.product_list.owner_missing %s", ctx_text, extra=ctx)
            return Response([])
        ctx, ctx_text = build_log_payload(
            user=request.user,
            owner_id=owner_id,
            warehouse_id=request.query_params.get("warehouse_id"),
        )

        warehouse_ids = _resolve_inventory_warehouse_scope(request)

        # Only fetch the fields consumed below.  Including is_sales_default is
        # important: a deferred read here would otherwise produce one query per
        # package even though the relationship itself was prefetched.
        pkg_qs = ProductPackage.objects.select_related("uom").only(
            "id",
            "product_id",
            "uom_id",
            "qty_in_base",
            "barcode",
            "length_cm",
            "width_cm",
            "height_cm",
            "gross_weight_kg",
            "volume_m3",
            "is_purchase_default",
            "is_sales_default",
            "sort_order",
            "uom__name",
            "uom__code",
        )

        qs = Product.objects.all()
        if owner_id:
            qs = qs.filter(owner_id=owner_id)
        elif allowed_owner_ids is not None:
            qs = qs.filter(owner_id__in=allowed_owner_ids)
        qs = (
            qs.select_related(
                "base_uom",
                "replenish_uom",
                "brand",
            )
            .prefetch_related(Prefetch("packages", queryset=pkg_qs))
            .only(
                "id",
                "owner_id",
                "code",
                "name",
                "model",
                "brand__name",
                "sku",
                "spec",
                "product_image",
                "gtin",
                "price",
                "min_price",
                "max_discount",
                "base_uom__code",
                "base_uom__name",
                "replenish_uom__code",
                "replenish_uom__name",
                "replenish_uom_id",
            )
            .order_by("id")
        )

        q = request.query_params.get("search")
        if q:
            qs = filter_by_product_search(qs, q, product_field="pk")

        # Availability is part of the database queryset, so DRF's count and
        # slice see exactly the same set of products as the response.  This
        # avoids empty pages when early product ids have no stock.
        inventory = sale_layers().filter(product_id=OuterRef("pk"))
        if owner_id:
            inventory = inventory.filter(owner_id=owner_id)
        elif allowed_owner_ids is not None:
            inventory = inventory.filter(owner_id__in=allowed_owner_ids)
        if warehouse_ids is not None:
            inventory = inventory.filter(warehouse_id__in=warehouse_ids)
        inventory = (
            inventory.values("product_id").annotate(total=Sum("available_qty")).values("total")[:1]
        )
        qs = qs.annotate(
            available=Coalesce(
                Subquery(
                    inventory,
                    output_field=DecimalField(max_digits=18, decimal_places=4),
                ),
                Value(Decimal("0")),
                output_field=DecimalField(max_digits=18, decimal_places=4),
            )
        ).filter(available__gt=0)

        page = self.paginate_queryset(qs)
        if not page:
            return self.get_paginated_response([])

        def default_sales_uom(p):
            default_package = next(
                (pkg for pkg in p.packages.all() if pkg.is_sales_default),
                None,
            )
            if default_package:
                return default_package.uom.name, default_package.qty_in_base
            return None

        def product_packaging(p):
            """获取商品所有包装信息，使用 ProductPackage 来表示包装"""
            packaging = []
            for pkg in p.packages.all():  # 使用 p.packages 获取商品的所有包装信息
                packaging.append(
                    {
                        "id": pkg.id,  # 包装的 ID
                        "uom_type": pkg.uom.name,  # 获取包装单位名称
                        "quantity_in_base": pkg.qty_in_base,  # 获取换算数量
                        "barcode": pkg.barcode,  # 获取条码
                        "length_cm": pkg.length_cm,  # 获取包装尺寸
                        "width_cm": pkg.width_cm,
                        "height_cm": pkg.height_cm,
                        "gross_weight_kg": pkg.gross_weight_kg,  # 获取毛重
                        "volume_m3": pkg.volume_m3,  # 获取体积
                        "is_sales_default": pkg.is_sales_default,
                    }
                )
            return packaging

        # === 在服务端拼出 _unitOptions / _selectedUnitIndex（最小新增逻辑） ===
        def build_unit_options(p, packaging):
            base_name = getattr(getattr(p, "base_uom", None), "name", None) or getattr(
                getattr(p, "base_uom", None), "code", None
            )
            opts = []
            if base_name:
                opts.append(
                    {
                        "key": "BASE",
                        "kind": "base",
                        "label": base_name,
                        "multiplier": 1,
                        "package_id": None,
                        "barcode": None,
                    }
                )
            for row in packaging:
                # 跳过与基本单位 1:1 的冗余项
                if row["quantity_in_base"] == 1 and row["uom_type"] == base_name:
                    continue
                opts.append(
                    {
                        "key": row["id"],
                        "kind": "package",
                        "label": row["uom_type"],
                        "multiplier": row["quantity_in_base"],
                        "package_id": row["id"],
                        "barcode": row["barcode"],
                    }
                )
            return opts

        def default_selected_index(packaging, unit_opts):
            # 优先选择 is_sales_default 的包装；否则 0（通常为基本单位）
            sales_pkg_id = next((r["id"] for r in packaging if r.get("is_sales_default")), None)
            if sales_pkg_id is not None:
                for i, o in enumerate(unit_opts):
                    if o["package_id"] == sales_pkg_id:
                        return i
            return 0

        data = []
        for p in page:
            packaging = product_packaging(p)
            unit_opts = build_unit_options(p, packaging)  # ← 基本单位 + 包装
            sel_idx = default_selected_index(packaging, unit_opts)

            carton_unit, carton_conv = _product_carton_info(p)

            sales_uom = default_sales_uom(p)
            if sales_uom:
                aux_uom_name, aux_qty_in_base = sales_uom
            else:
                aux_uom_name = None
                aux_qty_in_base = None

            product_image_url = None
            if p.product_image:
                product_image_url = request.build_absolute_uri(p.product_image.url)
                # product_image_url = "http://192.168.1.6:8001"+p.product_image.url  # 获取图片的 URL 地址

            try:
                lowest_price = sale_minimum(p)
            except InvalidSalePriceRule as exc:
                raise ValidationError(
                    {"detail": f"商品 {p.code or p.sku or p.pk} 价格配置错误：{exc}"}
                ) from exc

            data.append(
                {
                    "id": p.id,
                    "sku": p.sku or p.code or "",
                    "name": p.name or "",
                    "model": p.model,
                    "brand_model": p.brand_model,
                    "display_name": p.display_name,
                    "spec": p.spec,
                    "base_unit": getattr(getattr(p, "base_uom", None), "code", None),
                    "base_unit_name": getattr(getattr(p, "base_uom", None), "name", None),
                    "carton_unit": carton_unit,
                    "carton_conv": carton_conv,
                    "available": p.available,
                    "is_priced": has_reference_price(p),
                    "price": p.price if has_reference_price(p) else None,
                    "product_image_url": product_image_url,
                    "gtin": p.gtin,
                    "aux_uom_name": aux_uom_name,
                    "aux_qty_in_base": aux_qty_in_base,
                    "max_discount": p.max_discount,
                    "product_min_price": p.min_price,
                    "minimum_sale_price": (
                        format(lowest_price, ".4f") if lowest_price is not None else None
                    ),
                    "unitOptions": unit_opts,
                    "selectedUnitIndex": sel_idx,
                    "base_quantity": 0,
                }
            )
        if scope.single_owner_id and warehouse_ids is not None and len(warehouse_ids) == 1:
            from .reorder import product_facts

            current = product_facts(
                scope.single_owner_id,
                next(iter(warehouse_ids)),
                [row["id"] for row in data],
                request=request,
            )
            for row in data:
                fact = current.get(row["id"])
                if fact:
                    for field in (
                        "base_uom_id",
                        "catalog_version",
                        "can_add",
                        "issues",
                        "available",
                    ):
                        row[field] = fact[field]
        if UserRoleScope.Role.OWNER_FINANCE in scope.roles:
            for row in data:
                row["can_add"] = False
        logger.debug("outbound.product_list.response %s count=%s", ctx_text, len(data), extra=ctx)
        return self.get_paginated_response(data)


class CustomerViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    pagination_class = DefaultPagination  # 你项目里已有的分页类
    filter_backends = []
    queryset = apps.get_model("baseinfo", "Customer").objects.none()

    def get_queryset(self):
        Customer = apps.get_model("baseinfo", "Customer")
        user = self.request.user
        scope = _catalog_scope(self.request)
        qs = Customer.objects.filter(is_active=True)
        if not scope.is_global:
            if scope.owner_ids:
                bindings = active_bindings().filter(owner_id__in=scope.owner_ids)
                if UserRoleScope.Role.OWNER_SALESPERSON in scope.roles:
                    bindings = bindings.filter(Q(salesperson=user) | Q(code__iexact="CASH"))
                requested_owner = self.request.query_params.get(
                    "owner_id"
                ) or self.request.query_params.get("owner")
                if requested_owner:
                    bindings = bindings.filter(
                        owner_id=_parse_catalog_id(requested_owner, "owner_id")
                    )
                qs = qs.filter(pk__in=bindings.values("customer_id")).annotate(
                    owner_customer_code=Subquery(
                        bindings.filter(customer_id=OuterRef("pk"))
                        .order_by("owner_id")
                        .values("code")[:1]
                    )
                )
            else:
                param_name = (
                    "owner_id" if self.request.query_params.get("owner_id") is not None else "owner"
                )
                owner_id = _resolve_product_owner_scope(
                    self.request,
                    param_name=param_name,
                    default_to_user_owner=False,
                )
                if not owner_id:
                    return qs.none()
                qs = customers_for_owner(owner_id)
        else:
            requested_owner = self.request.query_params.get(
                "owner_id"
            ) or self.request.query_params.get("owner")
            if requested_owner:
                qs = customers_for_owner(_parse_catalog_id(requested_owner, "owner_id"))
            else:
                bindings = active_bindings().filter(customer_id=OuterRef("pk")).order_by("owner_id")
                qs = qs.annotate(owner_customer_code=Subquery(bindings.values("code")[:1]))

        q = self.request.query_params.get("search")
        if q:
            qs = qs.filter(Q(owner_customer_code__icontains=q) | Q(name__icontains=q))

        return qs.order_by("id")

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        data = [{"id": c.id, "code": c.owner_customer_code, "name": c.name} for c in page]
        return self.get_paginated_response(data)


class OwnerViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    pagination_class = DefaultPagination  # 你项目里已有的分页类
    filter_backends = []
    queryset = apps.get_model("baseinfo", "Owner").objects.none()

    def get_queryset(self):
        Owner = apps.get_model("baseinfo", "Owner")
        scope = _catalog_scope(self.request)
        qs = Owner.objects.filter(is_active=True)
        allowed_owner_ids = _catalog_owner_ids(scope)
        if allowed_owner_ids is not None:
            qs = qs.filter(id__in=allowed_owner_ids)

        q = self.request.query_params.get("search")
        if q:
            qs = qs.filter(Q(code__icontains=q) | Q(name__icontains=q))

        return qs.order_by("id")

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        data = [{"id": c.id, "code": c.code, "name": c.name} for c in page]
        return self.get_paginated_response(data)


class SupplierViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    pagination_class = DefaultPagination  # 你项目里已有的分页类
    filter_backends = []
    queryset = apps.get_model("baseinfo", "Supplier").objects.none()

    def get_queryset(self):
        Supplier = apps.get_model("baseinfo", "Supplier")
        qs = Supplier.objects.all()

        q = self.request.query_params.get("search")
        o = _resolve_product_owner_scope(self.request, param_name="owner")
        if q:
            qs = qs.filter(Q(code__icontains=q) | Q(name__icontains=q))

        if o:
            qs = qs.filter(Q(owner_id=o))
        else:

            raise ValidationError({"detail": "owner 参数是必需的"})

        return qs.order_by("id")

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        data = [{"id": c.id, "code": c.code, "name": c.name} for c in page]
        return self.get_paginated_response(data)


class ReceiveProductViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    pagination_class = ReceiveProductPagination

    def list(self, request, *args, **kwargs):
        Product = apps.get_model("products", "Product")
        ProductPackage = apps.get_model("products", "ProductPackage")

        owner_id = _resolve_product_owner_scope(request, param_name="owner")
        if not owner_id:
            ctx, ctx_text = build_log_payload(user=request.user)
            logger.warning("outbound.receive_product_list.owner_missing %s", ctx_text, extra=ctx)
            return Response([])
        ctx, ctx_text = build_log_payload(user=request.user, owner_id=owner_id)

        # 预取 packages + uom，减少 N+1
        # pkg_qs = (ProductPackage.objects
        #           .select_related("uom")
        #           .only("id","product_id","uom_id","qty_in_base","barcode",
        #                 "is_sales_default","sort_order",
        #                 "uom__code","uom__name"))

        # ✅ 只预取“当前查询命中的产品”的包装，并连带 uom，限制字段，避免 N+1
        pkg_qs = ProductPackage.objects.select_related("uom").only(
            "id",
            "product_id",
            "uom_id",
            "qty_in_base",
            "barcode",
            "length_cm",
            "width_cm",
            "height_cm",
            "gross_weight_kg",
            "volume_m3",
            "is_purchase_default",
            "sort_order",
            "uom__name",
            "uom__code",
        )

        qs = (
            Product.objects.filter(owner_id=owner_id)
            .select_related("base_uom", "replenish_uom", "brand", "owner")
            .prefetch_related(Prefetch("packages", queryset=pkg_qs))
            .only(
                "id",
                "owner_id",
                "owner__require_batch_traceability",
                "code",
                "name",
                "model",
                "brand__name",
                "sku",
                "spec",
                "product_image",
                "gtin",
                "price",
                "min_price",
                "max_discount",
                "base_uom__name",
                "base_uom__code",
                "replenish_uom_id",
                "replenish_uom__name",
                "replenish_uom__code",
            )
            .order_by("id")
        )

        q = request.query_params.get("search")
        if q:
            qs = filter_by_product_search(qs, q, product_field="pk")

        page = self.paginate_queryset(qs)
        if not page:
            return self.get_paginated_response([])

        def default_sales_uom(p):
            # 查找 product 的所有 package，返回 is_sales_default 为 True 的 UOM 的名称
            default_package = p.packages.filter(is_sales_default=True).first()
            if default_package:
                return default_package.uom.name, default_package.qty_in_base
            return None

        def product_packaging(p):
            """获取商品所有包装信息，使用 ProductPackage 来表示包装"""
            packaging = []
            for pkg in p.packages.all():  # 使用 p.packages 获取商品的所有包装信息
                packaging.append(
                    {
                        "id": pkg.id,  # 包装的 ID
                        "uom_type": pkg.uom.name,  # 获取包装单位名称
                        "quantity_in_base": pkg.qty_in_base,  # 获取换算数量
                        "barcode": pkg.barcode,  # 获取条码
                        "length_cm": pkg.length_cm,  # 获取包装尺寸
                        "width_cm": pkg.width_cm,
                        "height_cm": pkg.height_cm,
                        "gross_weight_kg": pkg.gross_weight_kg,  # 获取毛重
                        "volume_m3": pkg.volume_m3,  # 获取体积
                    }
                )
            return packaging

        # === 在服务端拼出 _unitOptions / _selectedUnitIndex（最小新增逻辑） ===
        def build_unit_options(p, packaging):
            base_name = getattr(getattr(p, "base_uom", None), "name", None) or getattr(
                getattr(p, "base_uom", None), "code", None
            )
            opts = []
            if base_name:
                opts.append(
                    {
                        "key": "BASE",
                        "kind": "base",
                        "label": base_name,
                        "multiplier": 1,
                        "package_id": None,
                        "barcode": None,
                    }
                )
            for row in packaging:
                # 跳过与基本单位 1:1 的冗余项
                if row["quantity_in_base"] == 1 and row["uom_type"] == base_name:
                    continue
                opts.append(
                    {
                        "key": row["id"],
                        "kind": "package",
                        "label": row["uom_type"],
                        "multiplier": row["quantity_in_base"],
                        "package_id": row["id"],
                        "barcode": row["barcode"],
                    }
                )
            return opts

        def default_selected_index(packaging, unit_opts):
            # 优先选择 is_sales_default 的包装；否则 0（通常为基本单位）
            sales_pkg_id = next((r["id"] for r in packaging if r.get("is_sales_default")), None)
            if sales_pkg_id is not None:
                for i, o in enumerate(unit_opts):
                    if o["package_id"] == sales_pkg_id:
                        return i
            return 0

        data = []
        for p in page:
            # product_packaging_info = product_packaging(p)
            packaging = product_packaging(p)
            unit_opts = build_unit_options(p, packaging)  # ← 基本单位 + 包装
            sel_idx = default_selected_index(packaging, unit_opts)

            carton_unit, carton_conv = _product_carton_info(p)

            if default_sales_uom(p):
                aux_uom_name, aux_qty_in_base = default_sales_uom(p)
            else:
                aux_uom_name = None
                aux_qty_in_base = None

            product_image_url = None
            if p.product_image:
                product_image_url = request.build_absolute_uri(p.product_image.url)
                # product_image_url = "http://192.168.1.6:8001"+p.product_image.url  # 获取图片的 URL 地址

            try:
                lowest_price = sale_minimum(p)
            except InvalidSalePriceRule as exc:
                raise ValidationError(
                    {"detail": f"商品 {p.code or p.sku or p.pk} 价格配置错误：{exc}"}
                ) from exc

            data.append(
                {
                    "id": p.id,
                    "require_batch_traceability": p.owner.require_batch_traceability,
                    "sku": p.sku or p.code or "",
                    "name": p.name or "",
                    "model": p.model,
                    "brand_model": p.brand_model,
                    "display_name": p.display_name,
                    "spec": p.spec,
                    "base_unit": getattr(getattr(p, "base_uom", None), "code", None),
                    "base_unit_name": getattr(getattr(p, "base_uom", None), "name", None),
                    "carton_unit": carton_unit,
                    "carton_conv": carton_conv,
                    "is_priced": has_reference_price(p),
                    "price": p.price if has_reference_price(p) else None,
                    "product_image_url": product_image_url,
                    "gtin": p.gtin,
                    "aux_uom_name": aux_uom_name,
                    "aux_qty_in_base": aux_qty_in_base,
                    "max_discount": p.max_discount,
                    "product_min_price": p.min_price,
                    "minimum_sale_price": (
                        format(lowest_price, ".4f") if lowest_price is not None else None
                    ),
                    "packaging": packaging,  # 包装信息返回，包括 id
                    # === 新增：用于前端单选/回填到购物车
                    "unitOptions": unit_opts,
                    "selectedUnitIndex": sel_idx,
                    "base_quantity": 0,
                    # "selectedUnit": sel_unit,  # 若不想冗余，可不下发这个，前端用 index 取
                }
            )
        logger.debug(
            "outbound.receive_product_list.response %s count=%s",
            ctx_text,
            len(data),
            extra=ctx,
        )
        return self.get_paginated_response(data)


class AssistedOutboundOrderViewSet(viewsets.GenericViewSet):
    """Strict warehouse-assisted outbound entry and owner-scoped catalogs."""

    permission_classes = [IsAuthenticated]
    serializer_class = AssistedOutboundOrderCreateSerializer
    pagination_class = AssistedHistoryPagination

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        require_assisted_operator(request.user)

    def _enabled_owner(self, owner_id):
        Owner = apps.get_model("baseinfo", "Owner")
        try:
            owner_id = int(owner_id)
        except (TypeError, ValueError):
            raise ValidationError({"owner_id": "owner_id 必须是有效整数。"})
        scope = _catalog_scope(self.request)
        allowed_owner_ids = _warehouse_owner_ids(scope)
        if owner_id not in allowed_owner_ids:
            raise PermissionDenied("该货主未关联当前授权仓库。")
        return get_object_or_404(
            Owner.objects.filter(
                is_active=True,
                allow_warehouse_assisted_outbound=True,
                pk__in=allowed_owner_ids,
            ),
            pk=owner_id,
        )

    @action(detail=False, methods=["get"])
    def owners(self, request):
        Owner = apps.get_model("baseinfo", "Owner")
        allowed_owner_ids = _warehouse_owner_ids(_catalog_scope(request))
        qs = Owner.objects.filter(
            is_active=True,
            allow_warehouse_assisted_outbound=True,
            pk__in=allowed_owner_ids,
        ).order_by("id")
        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(code__icontains=search) | Q(name__icontains=search))
        return Response([{"id": owner.id, "code": owner.code, "name": owner.name} for owner in qs])

    @action(detail=False, methods=["get"])
    def customers(self, request):
        owner_id = request.query_params.get("owner_id")
        if not owner_id:
            raise ValidationError({"owner_id": "owner_id 参数必填。"})
        owner = self._enabled_owner(owner_id)
        qs = customers_for_owner(owner.pk).order_by("id")
        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(owner_customer_code__icontains=search) | Q(name__icontains=search))
        return Response(
            [
                {"id": customer.id, "code": customer.owner_customer_code, "name": customer.name}
                for customer in qs
            ]
        )

    @action(detail=False, methods=["get"], url_path="history-options")
    def history_options(self, request):
        return Response(assisted_history_options(request.user))

    @action(detail=False, methods=["get"])
    def history(self, request):
        qs = assisted_history_queryset(request.user)
        qs = filter_history_queryset(qs, request.query_params)
        qs = qs.order_by(F("assisted_at").desc(nulls_last=True), "-id")
        page = self.paginate_queryset(qs)
        if page is None:
            return Response([serialize_history_order(order, request.user) for order in qs])
        return self.get_paginated_response(
            [serialize_history_order(order, request.user) for order in page]
        )

    @action(detail=False, methods=["get"])
    def stats(self, request):
        return Response(build_assisted_outbound_stats(request.user, request.query_params))

    @action(detail=False, methods=["get"])
    def products(self, request):
        owner_id = request.query_params.get("owner_id")
        if not owner_id:
            raise ValidationError({"owner_id": "owner_id 参数必填。"})
        owner = self._enabled_owner(owner_id)
        scope = _catalog_scope(request)
        warehouse_ids = scope.warehouse_ids & owner_warehouse_ids(owner.pk)
        target_id = _parse_catalog_id(request.query_params.get("new_owner_id"), "new_owner_id")
        if target_id is not None:
            target = self._enabled_owner(target_id)
            if target.pk == owner.pk:
                raise ValidationError({"new_owner_id": "新货主不能与原货主相同。"})
            warehouse_ids &= owner_warehouse_ids(target.pk)
            if not warehouse_ids:
                raise PermissionDenied("当前授权范围内没有双方共同关联的仓库。")
        search = (request.query_params.get("search") or "").strip()
        if not search:
            return Response([])
        Product = apps.get_model("products", "Product")
        package_qs = (
            ProductPackage.objects.filter(is_active=True, uom__is_active=True)
            .select_related("uom")
            .order_by("sort_order", "id")
        )
        qs = (
            Product.objects.filter(owner=owner, is_active=True)
            .select_related("base_uom")
            .prefetch_related(Prefetch("packages", queryset=package_qs))
        )
        qs = filter_by_product_search(qs, search, product_field="pk")
        qs = qs.order_by("id")
        product_ids = list(qs.values_list("id", flat=True))
        available = {
            row["product_id"]: row["available"] or Decimal("0")
            for row in (
                sale_layers(target_owner_id=target_id)
                .filter(
                    owner=owner,
                    warehouse_id__in=warehouse_ids,
                    product_id__in=product_ids,
                    is_active=True,
                )
                .values("product_id")
                .annotate(available=Sum("available_qty"))
            )
        }
        data = []
        for product in qs:
            price = outbound_services.get_default_product_price(product)
            available_qty = available.get(product.id, Decimal("0"))
            base_label = (
                getattr(product.base_uom, "name", None)
                or getattr(product.base_uom, "code", None)
                or "基本单位"
            )
            unit_options = [
                {
                    "key": "BASE",
                    "kind": "base",
                    "label": base_label,
                    "multiplier": 1,
                    "package_id": None,
                    "barcode": getattr(product, "unit_barcode", None),
                }
            ]
            default_package_id = None
            for package in product.packages.all():
                package_label = package.uom.name or package.uom.code
                if package.qty_in_base == 1 and package_label == base_label:
                    continue
                unit_options.append(
                    {
                        "key": package.id,
                        "kind": "package",
                        "label": package_label,
                        "multiplier": package.qty_in_base,
                        "package_id": package.id,
                        "barcode": package.barcode,
                    }
                )
                if package.is_sales_default:
                    default_package_id = package.id
            selected_unit_index = next(
                (
                    index
                    for index, option in enumerate(unit_options)
                    if option["package_id"] == default_package_id
                ),
                0,
            )
            data.append(
                {
                    "id": product.id,
                    "code": product.code,
                    "sku": product.sku,
                    "gtin": product.gtin,
                    "name": product.name,
                    "model": product.model,
                    "brand_model": product.brand_model,
                    "display_name": product.display_name,
                    "spec": product.spec,
                    "base_unit": getattr(product.base_uom, "code", None),
                    "base_unit_name": getattr(product.base_uom, "name", None),
                    "default_price": price if price > 0 else None,
                    "price": price if price > 0 else None,
                    "available_qty": available_qty,
                    "available": available_qty,
                    "unitOptions": unit_options,
                    "selectedUnitIndex": selected_unit_index,
                }
            )
        return Response(data)

    def _response(self, order, task, *, idempotent, http_status):
        return Response(
            {
                "order_id": order.id,
                "order_no": order.order_no,
                "task_id": task.id,
                "task_no": task.task_no,
                "submit_status": order.submit_status,
                "approval_status": order.approval_status,
                "task_status": task.status,
                "idempotent": idempotent,
                "replayed": idempotent,
                **transfer_summary(order),
            },
            status=http_status,
        )

    @staticmethod
    def _canonical_datetime(value):
        if value in (None, ""):
            return None
        parsed = value if isinstance(value, datetime) else parse_datetime(str(value).strip())
        if parsed is None:
            return str(value).strip()
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        parsed = parsed.astimezone(datetime_timezone.utc)
        return parsed.isoformat()

    @staticmethod
    def _canonical_qty(value):
        try:
            return format(Decimal(str(value)).quantize(Decimal("0.001")), "f")
        except (ArithmeticError, InvalidOperation, TypeError, ValueError):
            return "__invalid__"

    @classmethod
    def _canonical_optional_qty(cls, value):
        if value in (None, ""):
            return None
        return cls._canonical_qty(value)

    def _request_fingerprint(self, payload):
        raw_items = payload.get("items")
        if not isinstance(raw_items, (list, tuple)):
            items = "__invalid__"
        else:
            items = sorted(
                (
                    str(item.get("product_id")),
                    self._canonical_qty(item.get("qty")),
                    (
                        str(item.get("package_id"))
                        if item.get("package_id") not in (None, "")
                        else None
                    ),
                    self._canonical_optional_qty(item.get("package_qty")),
                )
                for item in raw_items
                if isinstance(item, dict)
            )
            if len(items) != len(raw_items):
                items = "__invalid__"
        return {
            "owner_id": str(payload.get("owner_id")),
            "new_owner_id": str(payload["new_owner_id"]) if payload.get("new_owner_id") else None,
            "customer_id": str(payload.get("customer_id")),
            "items": items,
            "src_bill_no": (payload.get("src_bill_no") or "").strip(),
            "delivery_method": payload.get("delivery_method") or None,
            "etd": self._canonical_datetime(payload.get("etd")),
            "contact": (payload.get("contact") or "").strip(),
            "contact_phone": (payload.get("contact_phone") or "").strip(),
            "ship_to": (payload.get("ship_to") or "").strip(),
            "remark": (payload.get("remark") or "").strip(),
            "assistance_reason": (payload.get("assistance_reason") or "").strip(),
        }

    def _persisted_fingerprint(self, order):
        transfer = transfer_for_order(order)
        lines = order.lines.filter(is_deleted=False)
        if transfer:
            items = sorted(
                (
                    str(line.source_product_id),
                    self._canonical_qty(line.quantity),
                    str(line.source_package_id) if line.source_package_id else None,
                    self._canonical_optional_qty(line.package_qty),
                )
                for line in transfer.lines.all()
            )
        else:
            items = sorted(
                (
                    str(line.product_id),
                    self._canonical_qty(line.base_qty),
                    (
                        str(getattr(line, "aux_uom_id", None))
                        if getattr(line, "aux_uom_id", None)
                        else None
                    ),
                    self._canonical_optional_qty(getattr(line, "aux_qty", None)),
                )
                for line in lines
            )
        return {
            "owner_id": str(transfer.source_owner_id if transfer else order.owner_id),
            "new_owner_id": str(order.owner_id) if transfer else None,
            "customer_id": str(order.customer_id),
            "items": items,
            "src_bill_no": (order.src_bill_no or "").strip(),
            "delivery_method": order.delivery_method or None,
            "etd": self._canonical_datetime(order.etd),
            "contact": (order.contact or "").strip(),
            "contact_phone": (order.contact_phone or "").strip(),
            "ship_to": (order.ship_to or "").strip(),
            "remark": (order.memo or "").strip(),
            "assistance_reason": (order.assistance_reason or "").strip(),
        }

    @staticmethod
    def _supplied_prices_match(payload, order):
        """Compare prices only when the retry explicitly supplies one.

        An omitted price means "use the server default (or zero)", so the raw
        request cannot reliably reconstruct whether the original request also
        omitted it.  Explicit prices, however, must always match the persisted
        order line for the request id to be considered the same business call.
        """

        supplied_items = [
            item
            for item in (payload.get("items") or [])
            if isinstance(item, dict)
            and (
                item.get("price") not in (None, "") or item.get("transfer_price") not in (None, "")
            )
        ]
        if not supplied_items:
            return True

        lines = {
            line.product_id: Decimal(line.base_price or 0)
            for line in order.lines.filter(is_deleted=False)
        }
        transfer = transfer_for_order(order)
        transfer_prices = {}
        if transfer:
            transfer_lines = list(transfer.lines.select_related("sales_line"))
            lines = {line.source_product_id: line.sales_line.base_price for line in transfer_lines}
            transfer_prices = {
                line.source_product_id: line.transfer_price for line in transfer_lines
            }
        for item in supplied_items:
            try:
                product_id = int(item.get("product_id"))
                for field, prices in (("price", lines), ("transfer_price", transfer_prices)):
                    if item.get(field) not in (None, ""):
                        supplied = Decimal(str(item[field])).quantize(Decimal("0.0001"))
                        if supplied != prices[product_id].quantize(Decimal("0.0001")):
                            return False
            except (ArithmeticError, InvalidOperation, KeyError, TypeError, ValueError):
                return False
        return True

    def _idempotent_result(self, payload, user):
        request_id = payload.get("request_id")
        try:
            request_uuid = UUID(str(request_id))
        except (TypeError, ValueError, AttributeError):
            return None
        order = OutboundOrder.objects.filter(assistance_request_id=request_uuid).first()
        if order is None:
            return None
        scope = AccessScope.for_user(user)
        warehouse_id = (
            next(iter(scope.warehouse_ids))
            if scope.is_valid and len(scope.warehouse_ids) == 1
            else None
        )
        if (
            order.assisted_by_id != user.id
            or warehouse_id is None
            or order.warehouse_id != warehouse_id
            or self._request_fingerprint(payload) != self._persisted_fingerprint(order)
            or not self._supplied_prices_match(payload, order)
        ):
            raise IdempotencyConflict()
        outbound_services.require_assisted_owner_warehouse(order.owner, warehouse_id)
        transfer = transfer_for_order(order)
        if transfer:
            outbound_services.require_assisted_owner_warehouse(transfer.source_owner, warehouse_id)
        task = (
            WmsTask.objects.filter(task_type=WmsTask.TaskType.PICK)
            .filter(outbound_services._task_source_q(order))
            .order_by("id")
            .first()
        )
        if task is None:
            raise ValidationError("幂等订单缺少关联拣货任务，请联系管理员。")
        return order, task

    def create(self, request, *args, **kwargs):
        existing = self._idempotent_result(request.data, request.user)
        if existing:
            return self._response(*existing, idempotent=True, http_status=status.HTTP_200_OK)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        @transaction.atomic
        def create_and_audit():
            # Keep the audit insert under the warehouse lock too. Its owner and
            # warehouse foreign keys otherwise acquire shared locks in reverse
            # order to the next transfer's warehouse -> owner write locks.
            order, task = outbound_services.create_warehouse_assisted_order(
                validated_data=serializer.validated_data,
                by_user=request.user,
            )
            record_audit_event(
                action="outbound.assisted.create_release",
                module="outbound",
                request=request,
                obj=order,
                after={
                    "submit_status": order.submit_status,
                    "approval_status": order.approval_status,
                    "task_id": task.id,
                    "task_status": task.status,
                },
            )
            return order, task

        try:
            order, task = run_inventory_write_with_retry(
                create_and_audit, operation_name="outbound.assisted.create"
            )
        except (IntegrityError, DjangoValidationError) as exc:
            existing = self._idempotent_result(request.data, request.user)
            if existing:
                return self._response(
                    *existing,
                    idempotent=True,
                    http_status=status.HTTP_200_OK,
                )
            if isinstance(exc, DjangoValidationError):
                raise ValidationError(
                    exc.message_dict if hasattr(exc, "message_dict") else exc.messages
                ) from exc
            raise
        return self._response(
            order,
            task,
            idempotent=False,
            http_status=status.HTTP_201_CREATED,
        )


class OutboundOrderViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = OutboundOrder.objects.all().order_by("-biz_date", "-id")
    permission_classes = [IsAuthenticated]
    pagination_class = DefaultPagination

    def _access_scope(self):
        if not hasattr(self, "_resolved_access_scope"):
            self._resolved_access_scope = AccessScope.for_user(self.request.user)
        return self._resolved_access_scope

    @staticmethod
    def _optimized_order_queryset():
        from allapp.pos.models import PosSaleLine, PosSaleOrder

        line_qs = OutboundOrderLine.objects.select_related(
            "product",
            "product__base_uom",
            "base_uom",
            "aux_uom",
        ).order_by("line_no", "id")
        return (
            OutboundOrder.objects.select_related(
                "owner",
                "warehouse",
                "customer",
                "supplier",
                "created_by",
                "priced_by",
                "approved_by_warehouse",
                "assisted_by",
            )
            .prefetch_related(Prefetch("lines", queryset=line_qs))
            .annotate(
                owner_pos_link=Exists(
                    PosSaleOrder.objects.filter(outbound_order_id=OuterRef("pk"))
                ),
                owner_pos_line=Exists(
                    PosSaleLine.objects.filter(outbound_order_line__order_id=OuterRef("pk"))
                ),
                catalog_total_qty=Coalesce(
                    Sum(
                        "lines__base_qty",
                        filter=Q(lines__is_deleted=False),
                    ),
                    Value(Decimal("0")),
                    output_field=DecimalField(max_digits=20, decimal_places=4),
                ),
            )
        )

    def get_queryset(self):
        base = self._optimized_order_queryset().order_by("-biz_date", "-id")
        scope = self._access_scope()
        scoped = strict_order_queryset(base, self.request.user, scope=scope)
        if self.request.query_params.get("owner_portal") == "1":
            from allapp.core.owner_exports import owner_scope

            owner_scope(self.request.user)
            return scoped
        # Assisted operators are newly introduced, tightly scoped identities;
        # never grant them historical fail-open visibility in shadow mode.
        if is_assisted_operator(self.request.user):
            return scoped
        # Compatibility applies only to historical STANDARD records.  Newly
        # introduced assisted data is always visible through the strict scope,
        # even while the broader legacy rollout remains in shadow mode.
        permitted_assisted = strict_order_queryset(
            base.filter(processing_mode="WAREHOUSE_ASSISTED"),
            self.request.user,
            scope=scope,
        )
        shadow_base = base.filter(
            Q(processing_mode="STANDARD") | Q(pk__in=permitted_assisted.values("pk"))
        )
        return apply_legacy_scope(
            base_qs=shadow_base,
            scoped_qs=scoped,
            user=self.request.user,
            endpoint=f"outbound.orders.{getattr(self, 'action', 'unknown')}",
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["access_scope"] = self._access_scope()
        return context

    def _require_owner_buyer(self, endpoint):
        user = self.request.user
        scope = AccessScope.for_user(user)
        allowed = bool(
            user.is_superuser
            or (
                user.has_perm("outbound.submit_outbound_as_owner_buyers")
                and scope.is_valid
                and scope.owner_ids
                and UserRoleScope.Role.OWNER_SALESPERSON in scope.roles
            )
        )
        require_legacy_action(
            user=user,
            allowed=allowed,
            endpoint=endpoint,
            reason="需要单一有效货主范围的货主业务员权限。",
        )

    def _require_owner_manager(self, order, endpoint):
        user = self.request.user
        scope = AccessScope.for_user(user)
        allowed = bool(
            user.is_superuser
            or (
                user.has_perm("outbound.approve_outbound_as_owner_manager")
                and scope.owner_ids
                and scope.allows(
                    owner_id=order.owner_id,
                    warehouse_id=order.warehouse_id,
                )
            )
        )
        require_legacy_action(
            user=user,
            allowed=allowed,
            endpoint=endpoint,
            reason="需要当前货主的出库审核权限。",
        )

    def _require_warehouse_manager(self, order, endpoint):
        user = self.request.user
        scope = AccessScope.for_user(user)
        allowed = bool(
            user.is_superuser
            or (
                user.has_perm("outbound.approve_outbound_as_wh_manager")
                and scope.is_valid
                and UserRoleScope.Role.WAREHOUSE_MANAGER in scope.roles
                and scope.allows(
                    owner_id=order.owner_id,
                    warehouse_id=order.warehouse_id,
                )
            )
        )
        require_legacy_action(
            user=user,
            allowed=allowed,
            endpoint=endpoint,
            reason="需要当前仓库的仓库管理员权限。",
        )

    def get_serializer_class(self):
        if self.action == "create":
            return OutboundOrderCreateSerializer
        if self.action == "update":
            return OutboundOrderDraftUpdateSerializer
        return OutboundOrderReadSerializer

    @action(detail=False, methods=["get"], url_path="owner-export")
    def owner_export(self, request):
        from .owner_export import export_orders

        return export_orders(request)

    @action(detail=True, methods=["get"], url_path="progress")
    def progress(self, request, pk=None):
        """Expose fulfilment facts only through the strict order read scope."""
        from allapp.outbound.progress import build_order_progress

        queryset = strict_order_queryset(
            OutboundOrder.objects.all(), request.user, scope=self._access_scope()
        )
        order = get_object_or_404(queryset, pk=pk)
        response = Response(build_order_progress(order))
        response["Cache-Control"] = "no-store"
        return response

    @action(detail=True, methods=["get"], url_path="reorder-context")
    def reorder_context(self, request, pk=None):
        from .reorder import reorder_context

        options = {}
        for field in ("warehouse_id", "customer_id"):
            if request.query_params.get(field):
                value = serializers.IntegerField(min_value=1).run_validation(
                    request.query_params[field]
                )
                options[field] = value
        response = Response(reorder_context(request.user, pk, request, **options))
        response["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def _editable_order_error(order, user):
        if order.created_by_id != user.id:
            raise PermissionDenied("仅订单原创建业务员可以修改该订单。")
        if order.processing_mode != "STANDARD":
            raise ValidationError({"detail": "仓库代办订单不支持货主端修改。"})
        if order.is_closed:
            raise ValidationError({"detail": "已关闭订单不能修改。"})
        if order.submit_status != "DRAFT" or order.approval_status not in {
            "OWNER_PENDING",
            "OWNER_REJECTED",
        }:
            raise ValidationError({"detail": "当前订单状态不允许修改。"})

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        """Atomically replace the business content of an editable owner draft."""

        current = self.get_object()
        self._require_owner_buyer("outbound.orders.update")
        self._editable_order_error(current, request.user)

        serializer = OutboundOrderDraftUpdateSerializer(
            data=request.data,
            context={
                "request": request,
                "allow_problem_draft": True,
                "saved_pricing_lines": saved_pricing_lines(current),
            },
        )
        serializer.is_valid(raise_exception=True)
        fingerprint = self._standard_order_fingerprint(serializer.validated_data)

        order = (
            OutboundOrder.objects.select_for_update()
            .select_related("owner", "warehouse", "customer")
            .get(pk=current.pk)
        )
        self._editable_order_error(order, request.user)
        expected_updated_at = serializer.validated_data["expected_updated_at"]
        if expected_updated_at != order.updated_at:
            raise StaleOrderEdit(order.updated_at)

        src_bill_no = serializer.validated_data.get("src_bill_no")
        duplicate = (
            OutboundOrder.all_objects.filter(
                owner_id=order.owner_id,
                src_bill_no=src_bill_no,
            )
            .exclude(pk=order.pk)
            .order_by("id")
            .first()
            if src_bill_no
            else None
        )
        if duplicate:
            raise self._duplicate_source_error(duplicate)

        saved_states = list(
            order.lines.order_by("line_no", "pk").values_list("is_priced", flat=True)
        )
        incoming_states = [
            item.get("is_priced", True) for item in serializer.validated_data["items"]
        ]
        if order.idempotency_fingerprint == fingerprint and saved_states == incoming_states:
            data = dict(OutboundOrderReadSerializer(order, context={"request": request}).data)
            data["changed"] = False
            return Response(data)

        before = {
            "warehouse_id": order.warehouse_id,
            "customer_id": order.customer_id,
            "src_bill_no": order.src_bill_no,
            "active_line_ids": list(order.lines.values_list("id", flat=True)),
        }
        validated = serializer.validated_data
        order.warehouse_id = validated["warehouse_id__from_user"]
        order.customer_id = validated.get("customer_id")
        order.supplier_id = validated.get("supplier_id")
        order.outbound_type = validated.get("outbound_type", "SALES")
        order.delivery_method = validated.get("delivery_method")
        order.etd = validated.get("etd")
        order.memo = validated.get("remark", "")
        order.src_bill_no = src_bill_no
        order.contact = validated.get("contact", "")
        order.contact_phone = validated.get("contact_phone", "")
        order.ship_to = validated.get("ship_to", "")
        order.idempotency_fingerprint = fingerprint
        order.pricing_status = PricingStatus.PENDING
        order.priced_at = None
        order.priced_by = None
        order.final_order_amount = Decimal("0.00")
        order.updated_by = request.user
        # Legacy headers can have a stale counter. Deleted revisions still
        # occupy their original line numbers, so allocate beyond all revisions.
        last_line_no = (
            OutboundOrderLine.all_objects.filter(order=order).aggregate(highest=Max("line_no"))[
                "highest"
            ]
            or 0
        )
        order.next_line_no = max(order.next_line_no or 10, (last_line_no // 10 + 1) * 10)
        order.save(
            update_fields=[
                "warehouse",
                "customer",
                "supplier",
                "outbound_type",
                "delivery_method",
                "etd",
                "memo",
                "src_bill_no",
                "contact",
                "contact_phone",
                "ship_to",
                "idempotency_fingerprint",
                "pricing_status",
                "priced_at",
                "priced_by",
                "final_order_amount",
                "updated_by",
                "updated_at",
                "next_line_no",
            ]
        )

        identity_sources = {f"edit-{line.pk}": line for line in order.lines.all()}
        order.lines.update(
            is_deleted=True,
            deleted_at=timezone.now(),
            deleted_by=request.user,
        )
        for index, item in enumerate(validated["items"]):
            try:
                if item.get("unit_unverified"):
                    raise DjangoValidationError(
                        {"base_uom": "历史单位未记录，请重新选品并确认数量后保存。"}
                    )
                source = identity_sources.get(item.get("line_key"))
                snapshot = (
                    dict(source.product_snapshot)
                    if source and source.product_id == item["product_id"]
                    else {}
                )
                OutboundOrderLine.objects.create(
                    order=order,
                    product_snapshot=snapshot,
                    product_id=item["product_id"],
                    base_uom_id=item.get("base_uom_id"),
                    base_qty=item["qty"],
                    base_price=item.get("price") or Decimal("0.0000"),
                    is_priced=item.get("is_priced", True),
                    created_by=request.user,
                )
            except DjangoValidationError as exc:
                errors = [{} for _ in validated["items"]]
                errors[index] = OutboundOrderCreateSerializer._line_model_validation_detail(exc)
                raise ValidationError({"items": errors}) from exc

        record_audit_event(
            action="outbound.order.update_draft",
            module="outbound",
            request=request,
            obj=order,
            before=before,
            after={
                "warehouse_id": order.warehouse_id,
                "customer_id": order.customer_id,
                "src_bill_no": order.src_bill_no,
                "active_line_count": len(validated["items"]),
            },
        )
        order.refresh_from_db()
        data = dict(OutboundOrderReadSerializer(order, context={"request": request}).data)
        data["changed"] = True
        return Response(data)

    @action(detail=True, methods=["get"], url_path="edit-context")
    def edit_context(self, request, pk=None):
        order = self.get_object()
        self._require_owner_buyer("outbound.orders.edit_context")
        self._editable_order_error(order, request.user)

        lines = list(order.lines.select_related("product", "product__base_uom").order_by("line_no"))
        product_ids = [line.product_id for line in lines]
        available = {
            row["product_id"]: row["available"] or Decimal("0")
            for row in sale_layers()
            .filter(
                owner_id=order.owner_id,
                warehouse_id=order.warehouse_id,
                product_id__in=product_ids,
            )
            .values("product_id")
            .annotate(available=Sum("available_qty"))
        }
        items = []
        for line in lines:
            product = line.product
            try:
                lowest_price = sale_minimum(product) if pricing_applies(product, line) else None
            except InvalidSalePriceRule as exc:
                raise ValidationError(
                    {
                        "detail": (
                            f"商品 {product.code or product.sku or product.pk} "
                            f"价格配置错误：{exc}"
                        )
                    }
                ) from exc
            image_url = None
            if getattr(product, "product_image", None):
                image_url = request.build_absolute_uri(product.product_image.url)
            base_name = (
                getattr(product.base_uom, "name", None)
                or getattr(product.base_uom, "code", None)
                or "基本单位"
            )
            items.append(
                {
                    "id": product.id,
                    "product_id": product.id,
                    "line_key": f"edit-{line.pk}",
                    "base_uom_id": line.base_uom_id,
                    "unit_unverified": not line.base_uom_id,
                    "sku": product.sku or product.code or "",
                    "name": line.frozen_product_name,
                    "model": product.model,
                    "brand_model": line.frozen_brand_model,
                    "display_name": line.product_display_name,
                    "spec": line.frozen_product_spec,
                    "is_priced": pricing_applies(product, line),
                    "price": line.base_price if pricing_applies(product, line) else None,
                    "orig_price": product.price,
                    "min_price": product.min_price,
                    "product_min_price": product.min_price,
                    "minimum_sale_price": (
                        format(lowest_price, ".4f") if lowest_price is not None else None
                    ),
                    "max_discount": product.max_discount,
                    "qty": line.base_qty,
                    "available": available.get(product.id, Decimal("0")),
                    "product_image_url": image_url,
                    "gtin": product.gtin,
                    "base_unit_name": base_name,
                    "unitOptions": [
                        {
                            "key": "BASE",
                            "kind": "base",
                            "label": base_name,
                            "multiplier": 1,
                            "package_id": None,
                            "barcode": None,
                        }
                    ],
                    "selectedUnitIndex": 0,
                }
            )
        return Response(
            {
                "id": order.id,
                "updated_at": order.updated_at,
                "owner_reject_reason": order.owner_reject_reason,
                "warehouse": {
                    "id": order.warehouse_id,
                    "code": order.warehouse.code,
                    "name": order.warehouse.name,
                },
                "customer": (
                    {
                        "id": order.customer_id,
                        "code": customer_code(order.customer, order.owner_id),
                        "name": order.customer.name,
                    }
                    if order.customer_id
                    else None
                ),
                "header": {
                    "outbound_type": order.outbound_type,
                    "delivery_method": order.delivery_method,
                    "etd": order.etd,
                    "remark": order.memo,
                    "src_bill_no": order.src_bill_no or "",
                    "contact": order.contact or "",
                    "contact_phone": order.contact_phone or "",
                    "ship_to": order.ship_to or "",
                },
                "items": items,
            }
        )

    def list(self, request, *args, **kwargs):
        from .order_filters import filter_orders

        qs = filter_orders(self.get_queryset(), request.query_params)
        page = self.paginate_queryset(qs.distinct())
        ser = OutboundOrderReadSerializer(page, many=True, context={"request": request})
        return self.get_paginated_response(ser.data)

    @staticmethod
    def _standard_order_idempotency_key(request):
        key = request.headers.get("Idempotency-Key") or ""
        if not key:
            raise ValidationError({"idempotency_key": "请提供 Idempotency-Key。"})
        if not STANDARD_ORDER_IDEMPOTENCY_KEY_RE.fullmatch(key):
            raise ValidationError(
                {
                    "idempotency_key": (
                        "Idempotency-Key 仅允许字母、数字及 . _ : -，长度为 8-64 位。"
                    )
                }
            )
        return key

    @staticmethod
    def _standard_order_fingerprint(validated):
        def decimal_text(value, places):
            if value is None:
                return None
            return format(Decimal(value).quantize(Decimal(places)), "f")

        etd = validated.get("etd")
        canonical = {
            "owner_id": int(validated["owner_id__from_user"]),
            "warehouse_id": int(validated["warehouse_id__from_user"]),
            "customer_id": validated.get("customer_id"),
            "supplier_id": validated.get("supplier_id"),
            "outbound_type": validated.get("outbound_type", "SALES"),
            "delivery_method": validated.get("delivery_method") or None,
            "etd": etd.isoformat() if etd is not None else None,
            "remark": (validated.get("remark") or "").strip(),
            "src_bill_no": validated.get("src_bill_no") or None,
            "contact": (validated.get("contact") or "").strip(),
            "contact_phone": (validated.get("contact_phone") or "").strip(),
            "ship_to": (validated.get("ship_to") or "").strip(),
            "items": [
                {
                    "product_id": int(item["product_id"]),
                    "qty": decimal_text(item["qty"], "0.001"),
                    "price": decimal_text(item.get("price"), "0.0001"),
                }
                for item in validated["items"]
            ],
        }
        if validated.get("reorder_source_id"):
            canonical["reorder_source_id"] = validated["reorder_source_id"]
        for original, item in zip(validated["items"], canonical["items"]):
            if original.get("base_uom_id"):
                item["base_uom_id"] = original["base_uom_id"]
        encoded = json.dumps(
            canonical,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _duplicate_source_error(existing):
        return ValidationError(
            {
                "src_bill_no": f"平台单号重复，已存在订单 {existing.order_no}",
                "existing_order_id": str(existing.id),
                "existing_order_no": existing.order_no or "",
                "existing_approval_status": existing.approval_status or "",
                "existing_submit_status": existing.submit_status or "",
            }
        )

    @staticmethod
    def _standard_order_response(order, request, *, replayed, http_status):
        data = dict(OutboundOrderReadSerializer(order, context={"request": request}).data)
        data["idempotent"] = replayed
        data["replayed"] = replayed
        return Response(data, status=http_status)

    def _existing_idempotent_order(self, *, owner_id, user_id, key, fingerprint):
        existing = (
            OutboundOrder.all_objects.filter(
                owner_id=owner_id,
                created_by_id=user_id,
                idempotency_key=key,
            )
            .order_by("id")
            .first()
        )
        if existing:
            from allapp.accounts.models import AuditEvent

            # Draft edits update the model fingerprint. Match retries to the original creation.
            metadata = (
                AuditEvent.objects.filter(
                    action="outbound.order.create",
                    object_type="outbound.outboundorder",
                    object_id=str(existing.pk),
                    actor_id=user_id,
                    succeeded=True,
                )
                .values_list("metadata", flat=True)
                .first()
                or {}
            )
            if metadata.get(
                "creation_fingerprint", existing.idempotency_fingerprint
            ) != fingerprint or metadata.get("created_as_draft", False) != (
                self.action == "drafts"
            ):
                raise StandardOrderIdempotencyConflict()
        return existing

    @transaction.atomic
    def _persist_standard_order(self, *, serializer, request, key, fingerprint):
        from allapp.inventory.locking import lock_warehouses_for_inventory_write

        from .reorder import validate_order_context, validate_submission

        owner_id = serializer.validated_data["owner_id__from_user"]
        if not owner_can_use_warehouse(owner_id, serializer.validated_data["warehouse_id"]):
            raise ValidationError({"warehouse_id": ["仓库不可用或未关联当前货主。"]})
        lock_warehouses_for_inventory_write(serializer.validated_data["warehouse_id"])
        existing = self._existing_idempotent_order(
            owner_id=owner_id, user_id=request.user.id, key=key, fingerprint=fingerprint
        )
        if existing:
            existing._owner_replayed = True
            return existing
        # The first pass only normalizes a replay's immutable business payload.
        # Fresh requests revalidate all mutable facts inside the write transaction.
        draft = self.action == "drafts"
        serializer = OutboundOrderCreateSerializer(
            data=request.data, context={"request": request, "allow_problem_draft": draft}
        )
        serializer.is_valid(raise_exception=True)
        if draft:
            validate_order_context(request.user, serializer.validated_data, lock=True)
        elif serializer.validated_data.get("outbound_type", "SALES") == "SALES":
            report = validate_submission(
                request.user, serializer.validated_data, request=request, lock=True
            )
            for item, row in zip(serializer.validated_data["items"], report["items"]):
                item["is_priced"] = row["is_priced"]
                if not row["is_priced"]:
                    item["price"] = Decimal("0")
        src_bill_no = serializer.validated_data.get("src_bill_no")
        if src_bill_no:
            duplicate = (
                OutboundOrder.all_objects.filter(
                    owner_id=owner_id,
                    src_bill_no=src_bill_no,
                )
                .order_by("id")
                .first()
            )
            if duplicate:
                raise self._duplicate_source_error(duplicate)

        order = serializer.save(
            submit_status="DRAFT" if draft else "SUBMITTED",
            idempotency_key=key,
            idempotency_fingerprint=fingerprint,
        )
        record_audit_event(
            action="outbound.order.create",
            module="outbound",
            request=request,
            obj=order,
            metadata={"creation_fingerprint": fingerprint, "created_as_draft": draft},
            after={
                "submit_status": order.submit_status,
                "approval_status": order.approval_status,
                "reorder_source_id": serializer.validated_data.get("reorder_source_id"),
            },
        )
        return order

    @action(detail=False, methods=["post"])
    def drafts(self, request):
        """Save an editable sales order without submitting it for approval."""
        return self.create(request)

    def create(self, request, *args, **kwargs):
        self._require_owner_buyer("outbound.orders.create")
        key = self._standard_order_idempotency_key(request)
        ser = OutboundOrderCreateSerializer(
            data=request.data, context={"request": request, "structural_only": True}
        )
        ser.is_valid(raise_exception=True)
        if self.action == "drafts" and ser.validated_data.get("outbound_type", "SALES") != "SALES":
            raise ValidationError({"outbound_type": "货主草稿仅支持销售订单。"})
        fingerprint = self._standard_order_fingerprint(ser.validated_data)
        owner_id = ser.validated_data["owner_id__from_user"]
        user_id = request.user.id

        existing = self._existing_idempotent_order(
            owner_id=owner_id,
            user_id=user_id,
            key=key,
            fingerprint=fingerprint,
        )
        if existing:
            return self._standard_order_response(
                existing,
                request,
                replayed=True,
                http_status=status.HTTP_200_OK,
            )

        try:
            order = self._persist_standard_order(
                serializer=ser,
                request=request,
                key=key,
                fingerprint=fingerprint,
            )
        except (IntegrityError, DjangoValidationError) as exc:
            existing = self._existing_idempotent_order(
                owner_id=owner_id,
                user_id=user_id,
                key=key,
                fingerprint=fingerprint,
            )
            if existing:
                return self._standard_order_response(
                    existing,
                    request,
                    replayed=True,
                    http_status=status.HTTP_200_OK,
                )
            src_bill_no = ser.validated_data.get("src_bill_no")
            duplicate = (
                OutboundOrder.all_objects.filter(
                    owner_id=owner_id,
                    src_bill_no=src_bill_no,
                )
                .order_by("id")
                .first()
                if src_bill_no
                else None
            )
            if duplicate:
                raise self._duplicate_source_error(duplicate)
            if isinstance(exc, DjangoValidationError):
                raise ValidationError(
                    exc.message_dict if hasattr(exc, "message_dict") else exc.messages
                ) from exc
            raise

        return self._standard_order_response(
            order,
            request,
            replayed=getattr(order, "_owner_replayed", False),
            http_status=(
                status.HTTP_200_OK
                if getattr(order, "_owner_replayed", False)
                else status.HTTP_201_CREATED
            ),
        )

    # 提交：DRAFT -> SUBMITTED
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def submit(self, request, pk=None):
        order = self.get_object()
        self._require_owner_buyer("outbound.orders.submit")
        if order.created_by_id != request.user.pk:
            raise PermissionDenied("仅订单原创建业务员可以重新提交该订单。")
        # Keep the inventory -> order lock order shared by approvals and posting.
        from allapp.accounts.models import AuditEvent
        from allapp.inventory.locking import lock_warehouses_for_inventory_write

        warehouse_id = order.warehouse_id
        lock_warehouses_for_inventory_write(warehouse_id)
        order = OutboundOrder.objects.select_for_update().get(pk=order.pk)
        if order.warehouse_id != warehouse_id:
            raise StaleOrderEdit(order.updated_at)
        key = (
            self._standard_order_idempotency_key(request)
            if request.headers.get("Idempotency-Key")
            else None
        )
        fingerprint = hashlib.sha256(
            json.dumps(request.data, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        if key:
            completed = AuditEvent.objects.filter(
                action="outbound.order.submit",
                object_type="outbound.outboundorder",
                object_id=str(order.pk),
                actor=request.user,
                succeeded=True,
                metadata__submit_request_key=key,
            ).first()
            if completed:
                if completed.metadata.get("submit_fingerprint") != fingerprint:
                    raise StandardOrderIdempotencyConflict()
                return self._standard_order_response(
                    order, request, replayed=True, http_status=status.HTTP_200_OK
                )
        self._editable_order_error(order, request.user)
        if "expected_updated_at" in request.data:
            expected = serializers.DateTimeField().run_validation(
                request.data["expected_updated_at"]
            )
            if expected != order.updated_at:
                raise StaleOrderEdit(order.updated_at)
        before = {
            "submit_status": order.submit_status,
            "approval_status": order.approval_status,
        }
        try:
            validation_items = None
            if "items" in request.data:
                from .serializers import OutboundOrderLineCreateSerializer

                inputs = OutboundOrderLineCreateSerializer(data=request.data["items"], many=True)
                inputs.is_valid(raise_exception=True)
                validation_items = inputs.validated_data
            order = outbound_services.submit_owner_draft(
                order, by_user=request.user, validation_items=validation_items
            )
        except DjangoValidationError as exc:
            raise ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        record_audit_event(
            action="outbound.order.submit",
            module="outbound",
            request=request,
            obj=order,
            before=before,
            after={
                "submit_status": order.submit_status,
                "approval_status": order.approval_status,
            },
            metadata=(
                {
                    "submit_request_key": key,
                    "submit_fingerprint": fingerprint,
                }
                if key
                else {}
            ),
        )
        return Response(OutboundOrderReadSerializer(order, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="owner-approve")
    @transaction.atomic
    def owner_approve(self, request, pk=None):
        order = self.get_object()
        self._require_owner_manager(order, "outbound.orders.owner_approve")

        before = {
            "submit_status": order.submit_status,
            "approval_status": order.approval_status,
        }
        try:
            order = outbound_services.approve_owner_order(
                order, by_user=request.user, allow_backorder=True
            )
        except DjangoValidationError as e:
            raise ValidationError(
                e.message_dict if hasattr(e, "message_dict") else e.messages
            ) from e
        record_audit_event(
            action="outbound.order.owner_approve",
            module="outbound",
            request=request,
            obj=order,
            before=before,
            after={"approval_status": order.approval_status},
        )
        return Response(OutboundOrderReadSerializer(order, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="owner-reject")
    @transaction.atomic
    def owner_reject(self, request, pk=None):
        order = self.get_object()
        self._require_owner_manager(order, "outbound.orders.owner_reject")
        reason = str((request.data or {}).get("reason") or "").strip()
        before = {
            "submit_status": order.submit_status,
            "approval_status": order.approval_status,
        }
        try:
            order = outbound_services.reject_owner_order(
                order,
                by_user=request.user,
                reason=reason,
            )
        except DjangoValidationError as e:
            raise ValidationError(
                e.message_dict if hasattr(e, "message_dict") else e.messages
            ) from e

        record_audit_event(
            action="outbound.order.owner_reject",
            module="outbound",
            request=request,
            obj=order,
            before=before,
            after={
                "submit_status": order.submit_status,
                "approval_status": order.approval_status,
                "owner_reject_reason": order.owner_reject_reason,
            },
            metadata={"reason": reason},
        )
        return Response(
            OutboundOrderReadSerializer(order, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="warehouse-confirm")
    @transaction.atomic
    def warehouse_confirm(self, request, pk=None):
        """Confirm a fully allocated standard order and release its PICK task."""
        from .warehouse_review import scoped_review_orders

        order = get_object_or_404(
            scoped_review_orders(self._optimized_order_queryset(), request.user), pk=pk
        )
        expected = None
        if "expected_updated_at" in request.data:
            expected = serializers.DateTimeField().run_validation(
                request.data["expected_updated_at"]
            )
        before = {"approval_status": order.approval_status}
        try:
            order, task = outbound_services.confirm_warehouse_order(
                order,
                by_user=request.user,
                expected_updated_at=expected,
            )
        except DjangoValidationError as exc:
            raise ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        record_audit_event(
            action="outbound.order.warehouse_confirm",
            module="outbound",
            request=request,
            obj=order,
            before=before,
            after={"approval_status": order.approval_status},
            metadata={"pick_task_id": getattr(task, "pk", None)},
        )
        data = OutboundOrderReadSerializer(order, context={"request": request}).data
        if order.approval_status == "WHS_PENDING":
            data["replenishment_wait"] = outbound_services.replenishment_waiting_detail(order)
        return Response(data)

    @action(detail=True, methods=["post"], url_path="warehouse-reject")
    @transaction.atomic
    def warehouse_reject(self, request, pk=None):
        from .warehouse_review import scoped_review_orders

        order = get_object_or_404(
            scoped_review_orders(self._optimized_order_queryset(), request.user), pk=pk
        )
        reason = serializers.CharField(max_length=500, allow_blank=False).run_validation(
            request.data.get("reason", "")
        )
        expected = serializers.DateTimeField().run_validation(
            request.data.get("expected_updated_at")
        )
        before = {"approval_status": order.approval_status}
        try:
            order = outbound_services.reject_warehouse_order(
                order, by_user=request.user, reason=reason, expected_updated_at=expected
            )
        except DjangoValidationError as exc:
            raise ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        record_audit_event(
            action="outbound.order.warehouse_reject",
            module="outbound",
            request=request,
            obj=order,
            before=before,
            after={"approval_status": order.approval_status},
            metadata={"reason": reason},
        )
        return Response(OutboundOrderReadSerializer(order, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="withdraw")
    @transaction.atomic
    def withdraw(self, request, pk=None):
        order = self.get_object()
        self._require_owner_buyer("outbound.orders.withdraw")
        if order.created_by_id != request.user.id:
            raise PermissionDenied("仅订单原创建业务员可以撤回该订单。")
        before = {
            "submit_status": order.submit_status,
            "approval_status": order.approval_status,
        }
        try:
            order = outbound_services.withdraw_order(
                order,
                by_user=request.user,
                reason=(request.data or {}).get("reason") or "货主业务员撤销提交",
            )
        except DjangoValidationError as exc:
            raise ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        record_audit_event(
            action="outbound.order.withdraw",
            module="outbound",
            request=request,
            obj=order,
            before=before,
            after={
                "submit_status": order.submit_status,
                "approval_status": order.approval_status,
            },
        )
        return Response(OutboundOrderReadSerializer(order, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="cancel")
    @transaction.atomic
    def cancel(self, request, pk=None):
        order = self.get_object()
        self._require_owner_manager(order, "outbound.orders.cancel")
        before = {"approval_status": order.approval_status}
        try:
            order = outbound_services.cancel_order(
                order,
                by_user=request.user,
                reason=(request.data or {}).get("reason") or "货主管理员取消订单",
            )
        except DjangoValidationError as e:
            raise ValidationError(
                e.message_dict if hasattr(e, "message_dict") else e.messages
            ) from e
        record_audit_event(
            action="outbound.order.cancel",
            module="outbound",
            request=request,
            obj=order,
            before=before,
            after={"approval_status": order.approval_status},
        )
        return Response(
            OutboundOrderReadSerializer(order, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )

    def _excel_str(self, v):
        return "" if v is None else str(v).strip()

    def _excel_decimal(self, v):
        if v in (None, ""):
            raise ValueError("数量不能为空")
        try:
            d = Decimal(str(v).strip())
        except (InvalidOperation, ValueError):
            raise ValueError("数量格式不正确")
        if d <= 0:
            raise ValueError("数量必须大于 0")
        return d

    def _build_ship_to(self, row_dict):
        parts = [
            self._excel_str(row_dict.get("收件人省")),
            self._excel_str(row_dict.get("收件人市")),
            self._excel_str(row_dict.get("收件人区")),
            self._excel_str(row_dict.get("收件人详细地址")),
        ]
        return "".join([p for p in parts if p])

    def _build_remark(self, row_dict):
        parts = []

        remark = self._excel_str(row_dict.get("备注"))
        if remark:
            parts.append(f"备注:{remark}")

        express_no = self._excel_str(row_dict.get("物流单号"))
        if express_no:
            parts.append(f"物流单号:{express_no}")

        sale_attr = self._excel_str(row_dict.get("销售属性"))
        if sale_attr:
            parts.append(f"销售属性:{sale_attr}")

        goods_name = self._excel_str(row_dict.get("商品名称"))
        if goods_name:
            parts.append(f"商品名称:{goods_name}")

        sender_name = self._excel_str(row_dict.get("发货人姓名"))
        sender_phone = self._excel_str(row_dict.get("发货人手机/电话"))
        sender_addr = "".join(
            [
                self._excel_str(row_dict.get("发货人省")),
                self._excel_str(row_dict.get("发货人市")),
                self._excel_str(row_dict.get("发货人区")),
                self._excel_str(row_dict.get("发货人详细地址")),
            ]
        )
        if sender_name or sender_phone or sender_addr:
            parts.append(f"发货人:{sender_name} {sender_phone} {sender_addr}".strip())

        return " | ".join(parts)

    def _get_default_price(self, product):
        """Compatibility wrapper for callers outside the importer."""
        return outbound_services.get_default_product_price(product)

    @action(
        detail=False,
        methods=["post"],
        url_path="import-drop-ship-excel",
        parser_classes=[MultiPartParser, FormParser],
    )
    def import_drop_ship_excel(self, request):
        """
        上传一件代发 Excel，按行生成 OutboundOrder。
        每行 1 单、每单 1 条明细。
        """
        self._require_owner_buyer("outbound.orders.import_drop_ship_excel")
        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response(
                {"code": "invalid_excel", "detail": "请上传 Excel 文件，字段名 file。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user
        scope = AccessScope.for_user(user)
        owner_id = scope.single_owner_id
        raw_warehouse_id = request.data.get("warehouse_id")
        try:
            warehouse_id = int(raw_warehouse_id) if raw_warehouse_id else None
        except (TypeError, ValueError):
            warehouse_id = None

        if not owner_id:
            return Response(
                {"detail": "当前用户没有单一有效货主角色范围"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not warehouse_id:
            return Response(
                {"warehouse_id": "请选择出库仓库。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not owner_can_use_warehouse(owner_id, warehouse_id):
            return Response(
                {"warehouse_id": "仓库不可用或未关联当前货主。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cash_customer = (
            customers_for_owner(owner_id).filter(owner_customer_code="CASH").order_by("id").first()
        )
        if not cash_customer:
            return Response(
                {"detail": f"当前货主[{owner_id}]下不存在 code=CASH 的散客客户，请先创建"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            result = import_drop_ship_workbook(
                uploaded_file=file_obj,
                request=request,
                owner_id=owner_id,
                warehouse_id=warehouse_id,
                cash_customer=cash_customer,
            )
        except DropShipImportFileError as exc:
            return Response(
                {"code": "invalid_excel", "detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(result, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=["get"],
        url_path="import-drop-ship-template",
    )
    def import_drop_ship_template(self, request):
        template_path = (
            Path(settings.BASE_DIR)
            / "allapp"
            / "outbound"
            / "resources"
            / "yi-jian-dai-fa-mo-ban.xlsx"
        )

        if not template_path.exists():
            raise Http404("模板文件不存在，请联系管理员。")

        filename = "一件代发模板.xlsx"
        response = FileResponse(
            open(template_path, "rb"),
            as_attachment=True,
            filename=filename,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
        return response


class PickTaskSerializer(serializers.ModelSerializer):
    owner_name = serializers.CharField(source="owner.name", read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    is_warehouse_assisted = serializers.SerializerMethodField()
    can_self_review = serializers.SerializerMethodField()

    def get_is_warehouse_assisted(self, obj):
        return get_assisted_order_for_task(obj) is not None

    def get_can_self_review(self, obj):
        request = self.context.get("request")
        return bool(request and can_self_review_assisted_task(request.user, obj))

    class Meta:
        model = WmsTask
        fields = [
            "id",
            "task_no",
            "task_type",
            "status",
            "owner_id",
            "owner_name",
            "warehouse_id",
            "warehouse_name",
            "remark",
            "review_status",
            "posting_status",
            "picked_by_id",
            "is_warehouse_assisted",
            "can_self_review",
        ]


class PickTaskLineSerializer(serializers.ModelSerializer):
    qty_plan = PickQuantityField(read_only=True)
    qty_done = PickQuantityField(read_only=True)
    source_inventory = serializers.SerializerMethodField()
    product_sku = serializers.CharField(source="product.sku", read_only=True)
    product_name = serializers.CharField(source="product.name", read_only=True)
    brand_model = serializers.CharField(source="product.brand_model", read_only=True)
    product_display_name = serializers.CharField(source="product.display_name", read_only=True)
    product_spec = serializers.CharField(source="product.spec", read_only=True)
    from_loc_code = serializers.CharField(source="from_location.code", read_only=True)
    to_loc_code = serializers.CharField(source="to_location.code", read_only=True)

    class Meta:
        model = WmsTaskLine
        fields = [
            "id",
            "task_id",
            "product_id",
            "product_sku",
            "product_name",
            "brand_model",
            "product_display_name",
            "product_spec",
            "from_location_id",
            "from_loc_code",
            "to_location_id",
            "to_loc_code",
            "qty_plan",
            "qty_done",
            "status",
            "source_inventory",
        ]

    def get_source_inventory(self, obj):
        reservation = getattr(obj, "transfer_reservation", None)
        if reservation:
            source = reservation.source_snapshot
            product = reservation.transfer_line.source_product
        else:
            raw_id = (obj.plan_meta or {}).get("inventory_detail_id")
            detail_id = int(raw_id) if str(raw_id).isdigit() else None
            source = self.context.get("allocated_layers", {}).get(detail_id)
            if (
                not source
                or source["product_id"] != obj.product_id
                or source["location_id"] != obj.from_location_id
            ):
                return None
            product = obj.product
        return {
            "product_id": product.pk,
            "code": product.code,
            "sku": product.sku,
            "ownership_transfer": bool(reservation),
            **{
                key: source.get(key)
                for key in ("batch_no", "production_date", "expiry_date", "serial_no")
            },
        }


def filter_pick_queue(qs, params, action="list"):
    """Apply the existing picking list status filters to an authorized queryset."""
    status_list = params.getlist("status")
    if status_list:
        qs = qs.filter(status__in=status_list)
    elif action == "list":
        qs = qs.filter(
            status__in=[
                WmsTask.Status.RELEASED,
                WmsTask.Status.IN_PROGRESS,
                WmsTask.Status.RESERVED,
            ]
        )

    review_status_list = params.getlist("review_status")
    if review_status_list:
        qs = qs.filter(review_status__in=review_status_list)

    return qs


class PickTaskViewSet(viewsets.ReadOnlyModelViewSet):
    """
    PDA 拣货任务接口：
      - GET  /api/outbound/pda/pick-tasks/             列表
      - GET  /api/outbound/pda/pick-tasks/<id>/        任务头
      - GET  /api/outbound/pda/pick-tasks/<id>/lines/  行
      - POST /api/outbound/pda/pick-tasks/<id>/scan/   扫码拣货
      - POST /api/outbound/pda/pick-tasks/<id>/create-review-task/ complete拣货
      - POST /api/outbound/pda/pick-tasks/<id>/post/   完成并过账
    """

    permission_classes = [IsAuthenticated]
    serializer_class = PickTaskSerializer

    def _scope_pick_queryset(self, qs):
        user = self.request.user
        if not user or not user.is_authenticated:
            return qs.none()
        strict = strict_pick_queryset(qs, user)
        # The new assisted flow is never affected by the legacy compatibility
        # mode; otherwise preserve today's PDA scope while shadowing the new one.
        if is_assisted_operator(user):
            return strict
        access_scope = AccessScope.for_user(user)
        if access_scope.is_global:
            legacy = qs
        else:
            legacy = access_scope.filter_queryset(qs)
        warehouse_id = access_scope.single_warehouse_id
        if warehouse_id:
            assisted_task_ids = assisted_task_queryset(
                qs,
                warehouse_id=warehouse_id,
            ).values("pk")
            legacy = legacy.filter(~Q(pk__in=assisted_task_ids) | Q(pk__in=strict.values("pk")))
        return apply_legacy_scope(
            base_qs=legacy,
            scoped_qs=strict,
            user=user,
            endpoint=f"outbound.pick_tasks.{getattr(self, 'action', 'unknown')}",
        )

    def _require_task_action(self, endpoint, *, manager_allowed=False):
        require_legacy_action(
            user=self.request.user,
            allowed=(
                can_review_task_actions(self.request.user)
                if manager_allowed
                else can_use_task_actions(self.request.user)
            ),
            endpoint=endpoint,
            reason="需要仓库任务操作权限。",
        )

    def _get_pick_task_for_update(self, pk):
        qs = self._scope_pick_queryset(WmsTask.objects.filter(task_type=WmsTask.TaskType.PICK))
        scoped = get_object_or_404(qs.values("warehouse_id"), pk=pk)
        lock_warehouses_for_inventory_write(scoped["warehouse_id"])
        return get_object_or_404(qs.select_for_update(), pk=pk)

    def _review_queryset(self, *, lock=False):
        from .physical_review import review_pick_queryset

        qs = WmsTask.objects.select_related("owner", "warehouse", "picked_by")
        if lock:
            qs = qs.select_for_update()
        return review_pick_queryset(qs, self.request.user)

    def list(self, request, *args, **kwargs):
        if request.query_params.get("for_review") not in ("1", "true", "True"):
            return super().list(request, *args, **kwargs)
        from .physical_review import (
            PhysicalReviewPagination,
            pending_reviews,
            review_content,
            review_order_data,
            review_summary,
        )
        from .print_documents import completed_documents, document_queryset

        stage = request.query_params.get("stage", "pending")
        if stage not in {"pending", "completed"}:
            raise ValidationError("stage 必须为 pending 或 completed。")
        if stage == "completed":
            qs = completed_documents(
                document_queryset(
                    WmsTask.objects.select_related("owner", "warehouse", "picked_by"), request.user
                )
            )
        else:
            qs = pending_reviews(self._review_queryset(), request.user)
        search = (request.query_params.get("search") or "").strip()
        if search:
            source_lines = OutboundOrderLine.objects.filter(
                Q(order__order_no__icontains=search) | Q(order__customer__name__icontains=search)
            ).values("pk")
            qs = qs.filter(lines__src_id__in=source_lines).distinct()
        qs = qs.order_by("-id")
        pagination = PhysicalReviewPagination()
        tasks = pagination.paginate_queryset(qs, request)
        rows = []
        for task in tasks:
            row = dict(self.get_serializer(task).data)
            row.update(review_summary(task, request.user))
            row["order"] = review_order_data(review_content(task))
            row["can_print_delivery"] = stage == "completed"
            rows.append(row)
        response = pagination.get_paginated_response(rows)
        response["Cache-Control"] = "no-store"
        return response

    @action(methods=["get"], detail=True, url_path="review-context")
    def review_context(self, request, pk=None):
        from .physical_review import (
            review_content,
            review_line_details,
            review_order_data,
            review_quantity_totals,
            review_summary,
        )
        from .print_documents import completed_documents, document_queryset

        qs = WmsTask.objects.select_related("owner", "warehouse", "picked_by")
        completed = completed_documents(document_queryset(qs, request.user))
        task = completed.filter(pk=pk).first()
        if task is None:
            task = get_object_or_404(
                self._review_queryset().exclude(posting_status="POSTED"), pk=pk
            )
        content = review_content(task)
        data = dict(self.get_serializer(task).data)
        data.update(review_summary(task, request.user, content=content))
        data["can_print_delivery"] = completed_documents(qs.filter(pk=task.pk)).exists()
        lines, totals = [], []
        if not content["error"]:
            details = review_line_details(task, content)
            for line in PickTaskLineSerializer(content["lines"], many=True).data:
                lines.append({**line, **details[line["id"]]})
            totals = review_quantity_totals(content, details)
        response = Response(
            {
                "task": data,
                "order": review_order_data(content),
                "lines": lines,
                "content_error": content["error"],
                "quantity_totals": totals,
            }
        )
        response["Cache-Control"] = "no-store"
        return response

    def get_queryset(self):
        qs = self._scope_pick_queryset(
            WmsTask.objects.filter(task_type=WmsTask.TaskType.PICK)
        ).order_by("-id")
        action = getattr(self, "action", None)

        # Normal lists retain their default in-progress status filter.  The
        # review queue above deliberately bypasses it.
        return filter_pick_queue(qs, self.request.query_params, action)

    @action(methods=["get"], detail=True)
    def lines(self, request, pk=None):
        task = self.get_object()
        ctx, ctx_text = build_log_payload(task_id=pk, user=request.user)
        logger.info("outbound.pick.lines.request %s", ctx_text, extra=ctx)
        lines = (
            WmsTaskLine.objects.filter(task_id=task.id)
            .exclude(status=WmsTaskLine.Status.CANCELLED)
            .select_related(
                "product",
                "from_location",
                "to_location",
                "transfer_reservation__transfer_line__source_product",
            )
            .order_by("id")
        )
        InventoryDetail = apps.get_model("inventory", "InventoryDetail")
        allocated_ids = [(line.plan_meta or {}).get("inventory_detail_id") for line in lines]
        allocated = InventoryDetail.objects.filter(
            owner_id=task.owner_id,
            warehouse_id=task.warehouse_id,
            pk__in=[int(pk) for pk in allocated_ids if str(pk).isdigit()],
        ).values(
            "id",
            "product_id",
            "location_id",
            "batch_no",
            "production_date",
            "expiry_date",
            "serial_no",
        )
        context = {"allocated_layers": {row["id"]: row for row in allocated}}
        data = PickTaskLineSerializer(lines, many=True, context=context).data
        logger.debug("outbound.pick.lines.response %s count=%s", ctx_text, len(data), extra=ctx)
        return Response(data)

    @action(methods=["post"], detail=True)
    def scan(self, request, pk=None):
        """
        请求体：
          { "barcode": "...", "qty": 1 }

        内部调用统一的 scan_task()，根据任务类型 = PICK 处理。
        """
        self._require_task_action("outbound.pick_tasks.scan")
        payload = request.data or {}
        barcode = (payload.get("barcode") or "").strip()
        qty = payload.get("qty", 1)
        location_id = payload.get("location_id") or None

        if not barcode:
            return Response({"detail": "缺少条码"}, status=400)

        task = self.get_object()
        res = task_services.scan_task(
            task_id=task.id,
            barcode=barcode,
            qty=qty,
            location_id=location_id,
            by_user=request.user,
            client_seq=payload.get("client_seq"),
        )

        # scan_task 返回里至少有 line_id / qty_done
        line_id = res.get("line_id")
        if line_id:
            line = (
                WmsTaskLine.objects.filter(id=line_id)
                .only("id", "qty_plan", "qty_done", "status")
                .first()
            )
            if line:
                res["line"] = {
                    "id": line.id,
                    "qty_plan": line.qty_plan,
                    "qty_done": line.qty_done,
                    "status": line.status,
                }

        return Response(res)

    # === 新增：拣货完成 → 提交复核 =========================================
    @action(methods=["post"], detail=True, url_path="create-review-task")
    @transaction.atomic
    def create_review_task(self, request, pk=None):
        """Complete the PICK and idempotently create a real REVIEW task."""
        self._require_task_action("outbound.pick_tasks.submit_review")
        task = self._get_pick_task_for_update(pk)
        ctx, ctx_text = build_log_payload(task=task, user=request.user)
        logger.info("outbound.pick.create_review.begin %s", ctx_text, extra=ctx)
        try:
            review_task = outbound_services.create_review_task_for_pick(
                task,
                by_user=request.user,
            )
        except DjangoValidationError as exc:
            logger.warning("outbound.pick.create_review.rejected %s", ctx_text, extra=ctx)
            raise ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        task.refresh_from_db()
        record_audit_event(
            action="outbound.pick.submit_review",
            module="outbound",
            request=request,
            obj=task,
            before={"status": WmsTask.Status.RELEASED},
            after={"status": task.status, "review_status": task.review_status},
            metadata={"review_task_id": review_task.id},
        )
        logger.info(
            "outbound.pick.create_review.completed %s review_task_id=%s status=%s",
            ctx_text,
            review_task.id,
            task.status,
            extra=ctx,
        )
        return Response(
            {
                "task_id": task.id,
                "review_task_id": review_task.id,
                "review_task_no": review_task.task_no,
                "review_task_status": review_task.status,
                "status": task.status,
                "review_status": task.review_status,
                "posting_status": task.posting_status,
                "message": "拣货已完成，已提交复核。",
            }
        )

    # === 修改：复核通过 + 过账 ==============================================
    def _finalize_review_with_audit(self, task, review_task, request):
        # Called while the source PICK is locked: retries share one success audit.
        from allapp.accounts.models import AuditEvent

        outbound_services.finalize_review_after_pick_post(review_task, by_user=request.user)
        if not AuditEvent.objects.filter(
            action="outbound.review.approve_post",
            object_type=task._meta.label_lower,
            object_id=str(task.pk),
        ).exists():
            record_audit_event(
                action="outbound.review.approve_post",
                module="outbound",
                request=request,
                obj=task,
                after={
                    "status": task.status,
                    "review_status": task.review_status,
                    "posting_status": task.posting_status,
                },
                metadata={"review_task_id": review_task.pk},
            )

    @action(methods=["post"], detail=True)
    def post(self, request, pk=None):
        """Approve the actual REVIEW, then journal-post its source PICK."""

        self._require_task_action(
            "outbound.pick_tasks.post",
            manager_allowed=True,
        )
        review_task = None
        with transaction.atomic():
            scoped = get_object_or_404(self._review_queryset().values("warehouse_id"), pk=pk)
            lock_warehouses_for_inventory_write(scoped["warehouse_id"])
            task = get_object_or_404(self._review_queryset(lock=True), pk=pk)
            ctx, ctx_text = build_log_payload(task=task, user=request.user)
            logger.info("outbound.pick.post.begin %s", ctx_text, extra=ctx)

            if task.status != WmsTask.Status.COMPLETED:
                raise ValidationError("任务未处于已完成状态，不能过账。")

            journal, _ = PostingJournal.objects.get_or_create(
                src_model="WmsTask",
                src_id=task.id,
                tx_type="POST",
                defaults={"status": "PENDING", "message": "", "attempt_count": 0},
            )
            journal = PostingJournal.objects.select_for_update().get(pk=journal.pk)
            assisted_order = get_assisted_order_for_task(task, for_update=True)
            try:
                review_task = outbound_services.get_review_task_for_pick(task, for_update=True)
            except DjangoValidationError as exc:
                raise ValidationError(exc.messages) from exc

            if task.picked_by_id == request.user.id and not can_self_review_assisted_task(
                request.user, task
            ):
                raise ValidationError("拣货人不能作为本任务的复核人。")
            if review_task is None:
                raise ValidationError("缺少实际 REVIEW 任务，不能复核过账。")
            from .physical_review import validate_review_content

            try:
                validate_review_content(task)
            except DjangoValidationError as exc:
                raise ValidationError(exc.messages) from exc

            if journal.status == "POSTED":
                update_fields = []
                if task.review_status != WmsTask.ReviewStatus.APPROVED:
                    logger.error(
                        "outbound.pick.post.repair_review_status %s old_review_status=%s",
                        ctx_text,
                        task.review_status,
                        extra=ctx,
                    )
                    task.review_status = WmsTask.ReviewStatus.APPROVED
                    update_fields.append("review_status")
                if task.posting_status != WmsTask.PostingStatus.POSTED:
                    task.posting_status = WmsTask.PostingStatus.POSTED
                    update_fields.append("posting_status")
                if task.posted_at is None:
                    task.posted_at = timezone.now()
                    update_fields.append("posted_at")
                if update_fields:
                    task.save(update_fields=update_fields)
                if review_task is not None:
                    self._finalize_review_with_audit(task, review_task, request)
                if assisted_order is not None:
                    outbound_services.close_assisted_order_for_posted_task(task)
                return Response(
                    {
                        "task_id": task.id,
                        "posted": True,
                        "idempotent": True,
                        "affected_tx_count": 0,
                        "batch_no": journal.message or "",
                    }
                )

            try:
                review_task = outbound_services.approve_review_task_for_pick(
                    task,
                    by_user=request.user,
                )
            except DjangoValidationError as exc:
                raise ValidationError(
                    exc.message_dict if hasattr(exc, "message_dict") else exc.messages
                ) from exc
            task.refresh_from_db()
            if not (
                task.review_status == WmsTask.ReviewStatus.APPROVED
                and task.posting_status
                in {WmsTask.PostingStatus.PENDING, WmsTask.PostingStatus.FAILED}
            ):
                raise ValidationError(
                    f"任务审核/过账状态组合不一致：{task.review_status}/{task.posting_status}。"
                )

        try:
            result = _run_posting_handler(
                task_id=int(pk),
                by_user=request.user,
                note="PDA拣货复核通过并过账",
            )
        except DjangoValidationError as exc:
            raise ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        with transaction.atomic():
            scoped = get_object_or_404(self._review_queryset().values("warehouse_id"), pk=pk)
            lock_warehouses_for_inventory_write(scoped["warehouse_id"])
            task = get_object_or_404(self._review_queryset(lock=True), pk=pk)
            journal = PostingJournal.objects.select_for_update().get(
                src_model="WmsTask", src_id=task.id, tx_type="POST"
            )
            if journal.status != "POSTED" or task.posting_status != WmsTask.PostingStatus.POSTED:
                raise ValidationError("过账处理未将任务及日记账确认为 POSTED。")
            if review_task is None:
                raise ValidationError("复核任务不存在，不能完成出库链。")
            self._finalize_review_with_audit(task, review_task, request)
            if get_assisted_order_for_task(task, for_update=True) is not None:
                outbound_services.close_assisted_order_for_posted_task(task)
        logger.info("outbound.pick.post.completed %s", ctx_text, extra=ctx)

        return Response(
            {
                "task_id": int(pk),
                "posted": True,
                "idempotent": bool((result or {}).get("tx_created") == 0),
                **(result or {}),
            }
        )

    @action(methods=["post"], detail=True, url_path="adjust-line-qty")
    def adjust_line_qty(self, request, pk=None):
        """
        PDA 手工调整拣货行数量：
          - 请求体：{ line_id, final_qty_done, client_seq? }
          - 调用 tasking.services.adjust_pick_line_qty
        """
        self._require_task_action("outbound.pick_tasks.adjust_line_qty")
        ctx, ctx_text = build_log_payload(task_id=pk, user=request.user)
        logger.info("outbound.pick.adjust_line_qty.begin %s", ctx_text, extra=ctx)
        task = self.get_object()
        task_id = task.id
        line_id = request.data.get("line_id")
        final_qty_done = request.data.get("final_qty_done")
        client_seq = request.data.get("client_seq")

        if not line_id:
            return Response(
                {"detail": "缺少 line_id"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if final_qty_done is None:
            return Response(
                {"detail": "缺少 final_qty_done"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not WmsTaskLine.objects.filter(id=line_id, task_id=task.id).exists():
            return Response(
                {"detail": "line_id 不属于当前任务"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            res = adjust_pick_line_qty(
                task_id=task_id,
                line_id=int(line_id),
                final_qty=final_qty_done,
                by_user=request.user,
                client_seq=client_seq,
            )
        except ValidationError as e:
            # 和其它接口一样，抛 Django/DRF 的 ValidationError
            raise e

        return Response(res)
