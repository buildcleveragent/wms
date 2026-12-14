import logging

from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpResponse, JsonResponse
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import (
    SAFE_METHODS,
    DjangoModelPermissions,
    IsAuthenticated,
)
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.response import Response

from allapp.accounts.access import AccessScope

from .access import allowed_product_owner_ids, scoped_product_queryset
from .excel_import import ProductImportConflictError, ProductImportFileError
from .identifier_lookup import filter_by_product_search
from .identifier_services import (
    IdentifierConcurrencyError,
    set_barcode_primary,
    set_external_primary,
    set_identifier_active,
)
from .models import Product, ProductBarcode, ProductExternalIdentifier, ProductPackage
from .permissions import can_manage_all_owner_products, can_view_all_owner_products
from .serializers import (
    ProductBarcodeSerializer,
    ProductExternalIdentifierSerializer,
    ProductSerializer,
)
from .views_excel import import_product_file, product_template_response

# ✅ 补上资源导入（若资源缺失则统一给出 501 提示，避免 NameError）
try:
    from .resources import ProductResource
except Exception:  # pragma: no cover
    ProductResource = None


class CSVTemplateRenderer(BaseRenderer):
    """Allow DRF's reserved ``?format=csv`` query parameter for this action."""

    media_type = "text/csv"
    format = "csv"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data if isinstance(data, (bytes, str)) else b""


class XLSXTemplateRenderer(BaseRenderer):
    """Allow callers that explicitly request ``?format=xlsx``."""

    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    format = "xlsx"
    charset = None

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data if isinstance(data, bytes) else b""


# ===== 多租户隔离：非超管仅看自己 owner =====
class OwnerScopedMixin:
    permission_classes = [IsAuthenticated, DjangoModelPermissions]
    owner_path = "owner"

    def has_all_owner_scope(self):
        user = self.request.user
        if self.request.method in SAFE_METHODS:
            return can_view_all_owner_products(user)
        return can_manage_all_owner_products(user)

    def get_queryset(self):
        qs = super().get_queryset()  # type: ignore[attr-defined]
        user = getattr(self, "request", None).user if getattr(self, "request", None) else None
        if not user or not user.is_authenticated:
            return qs.none()
        return scoped_product_queryset(
            user,
            qs,
            for_write=self.request.method not in SAFE_METHODS,
        )

    def perform_create(self, serializer):
        user = self.request.user
        owner_ids = allowed_product_owner_ids(user, for_write=True)
        if owner_ids is None:
            serializer.save()
            return
        requested_owner = serializer.validated_data.get("owner")
        requested_owner_id = getattr(requested_owner, "pk", None)
        if len(owner_ids) == 1:
            serializer.save(owner_id=next(iter(owner_ids)))
            return
        if requested_owner_id not in owner_ids:
            raise PermissionDenied("当前账号不能为该货主创建商品。")
        serializer.save()

    def perform_update(self, serializer):
        user = self.request.user
        owner_ids = allowed_product_owner_ids(user, for_write=True)
        if owner_ids is None:
            serializer.save()
            return
        current_owner_id = serializer.instance.owner_id
        requested_owner = serializer.validated_data.get("owner")
        target_owner_id = getattr(requested_owner, "pk", current_owner_id)
        if current_owner_id not in owner_ids or target_owner_id not in owner_ids:
            raise PermissionDenied("当前账号不能修改该货主商品。")
        serializer.save()


class ProductActiveIdentifierSearchFilter(filters.SearchFilter):
    def filter_queryset(self, request, queryset, view):
        return filter_by_product_search(
            queryset,
            request.query_params.get(self.search_param),
            product_field="pk",
        )


class ProductViewSet(OwnerScopedMixin, viewsets.ModelViewSet):
    queryset = (
        Product.objects.all()
        .select_related("owner", "brand")
        .prefetch_related("transfer_sources__source_product__owner", "transfer_targets")
    )
    serializer_class = ProductSerializer
    filter_backends = [
        DjangoFilterBackend,
        ProductActiveIdentifierSearchFilter,
        filters.OrderingFilter,
    ]
    filterset_fields = {
        "owner": ["exact"],
        "code": ["exact", "icontains"],
        "name": ["icontains"],
        "is_active": ["exact"],
        "batch_control": ["exact"],
        "expiry_control": ["exact"],
    }
    search_fields = ("code", "sku", "name", "spec", "brand__name", "model")
    ordering_fields = ("owner", "code", "name", "updated_at")
    ordering = ("owner", "code")

    def get_renderers(self):
        # The router applies action-specific renderer classes automatically.
        # Direct ``as_view`` callers (including legacy integrations and tests)
        # do not, so keep the reserved ?format=csv/xlsx parameters working here.
        if getattr(self, "action", None) == "template":
            return [
                JSONRenderer(),
                CSVTemplateRenderer(),
                XLSXTemplateRenderer(),
            ]
        return super().get_renderers()

    # 批量启用
    @action(methods=["POST"], detail=False, url_path="bulk-activate")
    def bulk_activate(self, request):
        ids = request.data.get("ids", [])
        updated = self.get_queryset().filter(id__in=ids).update(is_active=True)
        return Response({"updated": updated})

    # 批量禁用
    @action(methods=["POST"], detail=False, url_path="bulk-deactivate")
    def bulk_deactivate(self, request):
        ids = request.data.get("ids", [])
        updated = self.get_queryset().filter(id__in=ids).update(is_active=False)
        return Response({"updated": updated})

    # 模板下载（默认 Excel；保留 ?format=csv 兼容旧调用方）
    @action(
        methods=["GET"],
        detail=False,
        url_path="template",
        renderer_classes=[JSONRenderer, CSVTemplateRenderer, XLSXTemplateRenderer],
    )
    def template(self, request):
        if request.query_params.get("format", "xlsx").lower() != "csv":
            return product_template_response(request.user)
        headers = [
            "owner_code",  # 货主编码（必要）
            "code",
            "name",
            "spec",
            "unit_barcode",
            "carton_barcode",
            "external_code",
            "base_unit",
            "aux_unit",
            "unit_ratio",
            "volume",
            "weight",
            "aux_volume",
            "aux_weight",
            "min_stock",
            "max_stock",
            "batch_control",
            "expiry_control",
            "shelf_life_days",
            "inbound_valid_days",
            "expiry_warning_days",
            "is_active",
        ]
        content = ",".join(headers) + "\r\n"
        resp = HttpResponse(content, content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = 'attachment; filename="product_import_template.csv"'
        # Backward-compatible for old tests still reading HttpResponse._headers.
        resp._headers = {  # type: ignore[attr-defined]
            "content-type": ("Content-Type", resp["Content-Type"]),
            "content-disposition": ("Content-Disposition", resp["Content-Disposition"]),
        }
        return resp

    # 导入（统一使用 PDA 的 XLSX 导入服务）
    @action(
        methods=["POST"],
        detail=False,
        url_path="import",
        parser_classes=[MultiPartParser, FormParser],
    )
    def import_file(self, request):
        f = request.FILES.get("file")
        if not f:
            return Response({"detail": "缺少文件 file"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            result = import_product_file(
                uploaded_file=f,
                user=request.user,
                request=request,
                warehouse_id=request.data.get("warehouse_id"),
            )
        except ProductImportConflictError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except ProductImportFileError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            result,
            status=(status.HTTP_400_BAD_REQUEST if result["error_count"] else status.HTTP_200_OK),
        )

    # 导出（支持 csv/xls/xlsx）
    @action(methods=["GET"], detail=False, url_path="export")
    def export_file(self, request):
        if ProductResource is None:
            return Response(
                {"detail": "未找到 ProductResource，无法导出"},
                status=status.HTTP_501_NOT_IMPLEMENTED,
            )
        fmt = request.query_params.get("format", "xlsx").lower()
        if fmt not in ("csv", "xls", "xlsx"):
            fmt = "xlsx"

        qs = self.filter_queryset(self.get_queryset())
        resource = ProductResource()
        dataset = resource.export(qs)

        if fmt == "csv":
            content = dataset.export("csv")
            ct = "text/csv; charset=utf-8"
            filename = "products.csv"
            data = content
        elif fmt == "xls":
            data = dataset.export("xls")
            ct = "application/vnd.ms-excel"
            filename = "products.xls"
        else:
            data = dataset.export("xlsx")
            ct = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            filename = "products.xlsx"

        resp = HttpResponse(data, content_type=ct)
        resp["Content-Disposition"] = f'attachment; filename="{filename}"'
        return resp

    # 条码打印（示例：返回简单ZPL文本）
    @action(methods=["GET"], detail=True, url_path="barcode")
    def barcode(self, request, pk=None):
        product = self.get_object()
        # 与产品模型对齐：用 base_uom.code；单位比例可按需从 package 推导，这里先省略
        base_unit_code = getattr(getattr(product, "base_uom", None), "code", "") or "PCS"
        data_code = product.unit_barcode or product.carton_barcode or product.code
        zpl = f"""
^XA
^CI28
^PW600
^LH0,0
^FO40,40^A0N,36,36^FD{product.code} {product.display_name} {product.spec or ""}^FS
^FO40,100^BCN,100,Y,N,N
^FD{data_code}^FS
^FO40,220^A0N,28,28^FD单位:{base_unit_code}^FS
^XZ
""".strip()
        return Response({"type": "zpl", "content": zpl})


logger = logging.getLogger(__name__)


class IdentifierViewSetBase(OwnerScopedMixin, viewsets.ModelViewSet):
    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]
    filterset_fields = {
        "owner": ["exact"],
        "product": ["exact"],
        "is_active": ["exact"],
    }
    ordering = ("-updated_at", "-id")

    def perform_create(self, serializer):
        product = serializer.validated_data["product"]
        allowed = self.has_all_owner_scope()
        if not allowed:
            owner_id = AccessScope.for_user(self.request.user).single_owner_id
            allowed = owner_id == product.owner_id
        if not allowed:
            raise PermissionDenied("无权维护该货主的商品标识。")
        serializer.save()

    def perform_update(self, serializer):
        serializer.save()

    def destroy(self, request, *args, **kwargs):
        set_identifier_active(self.get_object(), False)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["POST"], detail=True, url_path="retire")
    def retire(self, request, pk=None):
        record = set_identifier_active(self.get_object(), False)
        return Response(self.get_serializer(record).data)

    @action(methods=["POST"], detail=True, url_path="reactivate")
    def reactivate(self, request, pk=None):
        record = set_identifier_active(self.get_object(), True)
        return Response(self.get_serializer(record).data)


class ProductBarcodeViewSet(IdentifierViewSetBase):
    queryset = ProductBarcode.objects.select_related("owner", "product", "package__uom")
    serializer_class = ProductBarcodeSerializer
    search_fields = ("barcode", "normalized_value", "product__code", "product__name")
    filterset_fields = {
        **IdentifierViewSetBase.filterset_fields,
        "barcode_type": ["exact"],
        "package": ["exact"],
        "is_primary": ["exact"],
    }

    @action(methods=["POST"], detail=True, url_path="set-primary")
    def set_primary(self, request, pk=None):
        try:
            record = set_barcode_primary(self.get_object())
        except IdentifierConcurrencyError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(record).data)


class ProductExternalIdentifierViewSet(IdentifierViewSetBase):
    queryset = ProductExternalIdentifier.objects.select_related("owner", "product")
    serializer_class = ProductExternalIdentifierSerializer
    search_fields = (
        "source_system",
        "external_code",
        "normalized_value",
        "product__code",
        "product__name",
    )
    filterset_fields = {
        **IdentifierViewSetBase.filterset_fields,
        "source_system": ["exact"],
        "is_primary": ["exact"],
    }

    @action(methods=["POST"], detail=True, url_path="set-primary")
    def set_primary(self, request, pk=None):
        try:
            record = set_external_primary(self.get_object())
        except IdentifierConcurrencyError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(record).data)


def get_product_details(request, product_id):
    user = getattr(request, "user", None)
    if (
        not user
        or not getattr(user, "is_authenticated", False)
        or not user.has_perm("products.view_product")
    ):
        return JsonResponse({"error": "Forbidden"}, status=403)

    product = (
        scoped_product_queryset(
            user,
            Product.objects.select_related("base_uom"),
        )
        .filter(pk=product_id, is_active=True, is_deleted=False)
        .first()
    )
    if product is None:
        return JsonResponse({"error": "Product not found"}, status=404)

    product_packages = ProductPackage.objects.filter(
        product=product,
        is_active=True,
        is_deleted=False,
        uom__is_active=True,
        uom__is_deleted=False,
    ).select_related("uom")
    pack_uoms = [
        {
            "package_id": package.pk,
            "uom": package.uom.name,
            "pack_qty": package.qty_in_base,
            "unit": package.uom.name,
        }
        for package in product_packages
    ]
    logger.debug(
        "products.product_details.loaded product_id=%s package_count=%s",
        product.id,
        len(pack_uoms),
    )
    return JsonResponse({"base_uom": product.base_uom.name, "pack_uoms": pack_uoms})
