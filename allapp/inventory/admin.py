# allapp/inventory/admin.py
import logging
from decimal import Decimal
from tempfile import SpooledTemporaryFile

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from openpyxl import Workbook

from allapp.accounts.access import AccessScope
from allapp.baseinfo.models import Owner
from allapp.core.formatters import format_product_qty
from allapp.locations.models import Location, Warehouse
from allapp.products.identifier_lookup import (
    UnifiedProductAdminSearchMixin,
    filter_by_product_search,
)
from allapp.products.models import Product, ProductPackage

from .models import (
    InventoryDetail,
    InventoryQuickInboundAdjust,
    InventoryQuickOutboundAdjust,
    InventorySnapshotDaily,
    InventorySummary,
    InventoryTransaction,
)
from .services_quick_adjust import QuickAdjustInput, quick_adjust_via_post_task

logger = logging.getLogger(__name__)


# ============== 公共小工具 ==============
def _safe_fields(model, candidates):
    """仅返回当前模型真实存在的字段名，避免因为基类差异报错。"""
    model_fields = {f.name for f in model._meta.get_fields()}
    return [f for f in candidates if f in model_fields]


INVENTORY_DETAIL_EXPORT_HEADERS = (
    "库存明细ID",
    "货主代码",
    "货主名称",
    "仓库编号",
    "仓库名称",
    "子仓编号",
    "子仓名称",
    "区域类型",
    "库位编码",
    "库位名称",
    "容器号",
    "货主商品编码",
    "仓库SKU编码",
    "商品名称",
    "规格",
    "批次号",
    "生产日期",
    "有效期至",
    "序列号",
    "基本单位",
    "账面库存",
    "已分配数量",
    "锁定数量",
    "损坏数量",
    "可用数量",
    "启用状态",
)


def _xlsx_text(value):
    """Return safe text for Excel without allowing formula execution."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


def _inventory_detail_export_row(detail):
    product = detail.product
    owner = detail.owner
    warehouse = detail.warehouse
    subwarehouse = detail.subwarehouse
    location = detail.location
    return (
        detail.pk,
        _xlsx_text(owner.code),
        _xlsx_text(owner.name),
        _xlsx_text(warehouse.code),
        _xlsx_text(warehouse.name),
        _xlsx_text(subwarehouse.code if subwarehouse else ""),
        _xlsx_text(subwarehouse.name if subwarehouse else ""),
        detail.get_zone_type_display(),
        _xlsx_text(location.code),
        _xlsx_text(location.name),
        _xlsx_text(detail.container.container_no if detail.container else ""),
        _xlsx_text(product.code),
        _xlsx_text(product.sku),
        _xlsx_text(product.name),
        _xlsx_text(product.spec),
        _xlsx_text(detail.batch_no),
        detail.production_date,
        detail.expiry_date,
        _xlsx_text(detail.serial_no),
        _xlsx_text(detail.base_unit),
        detail.onhand_qty,
        detail.allocated_qty,
        detail.locked_qty,
        detail.damaged_qty,
        detail.available_qty,
        "是" if detail.is_active else "否",
    )


def _inventory_detail_export_response(queryset):
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("库存现存量")
    sheet.append(INVENTORY_DETAIL_EXPORT_HEADERS)
    for detail in queryset.iterator(chunk_size=2000):
        sheet.append(_inventory_detail_export_row(detail))

    output = SpooledTemporaryFile(max_size=10 * 1024 * 1024, suffix=".xlsx")
    workbook.save(output)
    output.seek(0)
    filename = f"库存现存量-{timezone.now():%Y%m%d-%H%M%S}.xlsx"
    return FileResponse(
        output,
        as_attachment=True,
        filename=filename,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


class ScopedInventoryReadAdmin(admin.ModelAdmin):
    """Inventory facts are read-only and always tenant scoped in Admin."""

    scope_owner_field = "owner_id"
    scope_warehouse_field = "warehouse_id"

    def get_queryset(self, request):
        scope = AccessScope.for_request(request)
        return scope.filter_queryset(
            super().get_queryset(request),
            owner_field=self.scope_owner_field,
            warehouse_field=self.scope_warehouse_field,
        )

    def has_view_permission(self, request, obj=None):
        if not AccessScope.for_request(request).is_valid:
            return False
        return super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ============== 1) 现存量 ==============
@admin.register(InventoryDetail)
class InventoryDetailAdmin(UnifiedProductAdminSearchMixin, ScopedInventoryReadAdmin):

    change_list_template = "admin/inventory/inventorydetail/change_list.html"

    list_display = (
        "owner",
        "product",
        "product_sku",
        "product_spec",
        "onhand_qty_display",
        "allocated_qty_display",
        "locked_qty_display",
        "damaged_qty_display",
        "available_qty_display",
        "subwarehouse",
        "zone_type",
        "location",
        "container",
        "batch_no",
        "production_date",
        "expiry_date",
        "serial_no",
        "is_active",
    )

    list_filter = _safe_fields(
        InventoryDetail,
        ["owner", "subwarehouse", "zone_type", "location", "container", "product", "is_active"],
    )
    search_fields = [
        # 关联字段名请按你真实的 Product/Owner/Location 模型字段做微调
        "batch_no",
        "serial_no",
        "product__code",
        "product__name",
        "owner__code",
        "owner__name",
        "subwarehouse__code",
        "subwarehouse__name",
        "location__code",
        "location__name",
        "container__container_no",
        "product__sku",
    ]

    ordering = _safe_fields(InventoryDetail, ["expiry_date", "owner", "product"])
    list_per_page = 50
    list_select_related = ("owner", "product", "warehouse", "subwarehouse", "location", "container")

    def get_urls(self):
        custom_urls = [
            path(
                "export-filtered-excel/",
                self.admin_site.admin_view(self.export_filtered_excel_view),
                name="inventory_inventorydetail_export_filtered_excel",
            )
        ]
        return custom_urls + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        export_url = reverse("admin:inventory_inventorydetail_export_filtered_excel")
        query_string = request.GET.urlencode()
        if query_string:
            export_url = f"{export_url}?{query_string}"
        extra_context["export_filtered_excel_url"] = export_url
        return super().changelist_view(request, extra_context=extra_context)

    def export_filtered_excel_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        queryset = self.get_changelist_instance(request).queryset.select_related(
            "owner",
            "warehouse",
            "subwarehouse",
            "location",
            "product",
            "container",
        )
        return _inventory_detail_export_response(queryset)

    @admin.display(description="规格")
    def product_spec(self, obj):
        return getattr(obj.product, "spec", "") if obj.product else ""

    @admin.display(description="仓库SKU编码", ordering="product__sku")
    def product_sku(self, obj):
        return obj.product.sku if obj.product else ""

    @admin.display(description="账面库存")
    def onhand_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.onhand_qty, obj.product),
        )

    @admin.display(description="已分配")
    def allocated_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.allocated_qty, obj.product),
        )

    @admin.display(description="锁定")
    def locked_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.locked_qty, obj.product),
        )

    @admin.display(description="残次")
    def damaged_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.damaged_qty, obj.product),
        )

    @admin.display(description="可用")
    def available_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.available_qty, obj.product),
        )

    fieldsets = (
        (
            "维度",
            {
                "fields": _safe_fields(
                    InventoryDetail,
                    ["owner", "product", "subwarehouse", "zone_type", "location", "is_active"],
                )
            },
        ),
        (
            "批次/效期/序列",
            {
                "fields": _safe_fields(
                    InventoryDetail,
                    ["lot", "batch_no", "production_date", "expiry_date", "serial_no"],
                )
            },
        ),
        (
            "数量（系统维护口径）",
            {
                "fields": _safe_fields(
                    InventoryDetail,
                    [
                        "base_unit",
                        "product_serial_control",
                        "onhand_qty",
                        "allocated_qty",
                        "locked_qty",
                        "damaged_qty",
                        "available_qty",
                    ],
                )
            },
        ),
    )


# ============== 2) 汇总 ==============
@admin.register(InventorySummary)
class InventorySummaryAdmin(UnifiedProductAdminSearchMixin, ScopedInventoryReadAdmin):
    scope_warehouse_field = None
    # list_display = _safe_fields(
    #     InventorySummary,
    #     [
    #         "owner", "product",
    #         "onhand_qty", "allocated_qty", "locked_qty", "damaged_qty", "available_qty",
    #         "base_unit", "is_active",
    #     ],
    # )

    list_display = (
        "owner",
        "product",
        "onhand_qty_display",
        "allocated_qty_display",
        "locked_qty_display",
        "damaged_qty_display",
        "available_qty_display",
        "base_unit",
        "is_active",
    )

    list_filter = _safe_fields(InventorySummary, ["owner", "product", "is_active"])
    search_fields = [
        "product__code",
        "product__name",
        "owner__code",
        "owner__name",
    ]
    autocomplete_fields = _safe_fields(InventorySummary, ["owner", "product"])
    readonly_fields = _safe_fields(
        InventorySummary,
        ["base_unit", "onhand_qty", "allocated_qty", "locked_qty", "damaged_qty", "available_qty"],
    )
    ordering = _safe_fields(InventorySummary, ["owner", "product"])
    list_per_page = 50
    list_select_related = ("owner", "product")

    @admin.display(description="账面库存")
    def onhand_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.onhand_qty, obj.product),
        )

    @admin.display(description="已分配")
    def allocated_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.allocated_qty, obj.product),
        )

    @admin.display(description="锁定")
    def locked_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.locked_qty, obj.product),
        )

    @admin.display(description="残次")
    def damaged_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.damaged_qty, obj.product),
        )

    @admin.display(description="可用")
    def available_qty_display(self, obj):
        return format_html(
            '<div style="text-align:right;">{}</div>',
            format_product_qty(obj.available_qty, obj.product),
        )

    @admin.action(description="批量设为启用")
    def action_mark_active(self, request, queryset):
        if "is_active" in {f.name for f in InventorySummary._meta.get_fields()}:
            queryset.update(is_active=True)

    @admin.action(description="批量设为停用")
    def action_mark_inactive(self, request, queryset):
        if "is_active" in {f.name for f in InventorySummary._meta.get_fields()}:
            queryset.update(is_active=False)

    actions = []


# ============== 3) 事务流水 ==============
@admin.register(InventoryTransaction)
class InventoryTransactionAdmin(UnifiedProductAdminSearchMixin, ScopedInventoryReadAdmin):

    list_display = (
        "tx_type",
        "owner",
        "product",
        "subwarehouse",
        "location",
        "container",
        "container_no",
        "qty_delta_display",
        "batch_no",
        "production_date",
        "expiry_date",
        "serial_no",
        "src_model",
        "src_id",
        "src_line_id",
        "src_no",
        "pair_id",
    )

    @admin.display(description="数量变动")
    def qty_delta_display(self, obj):
        return format_html(
            '<div style="text-align:right; min-width:80px;">{}</div>',
            format_product_qty(obj.qty_delta, obj.product),
        )

    list_filter = _safe_fields(
        InventoryTransaction,
        ["tx_type", "owner", "subwarehouse", "product", "location", "container"],
    )
    search_fields = [
        "src_model",
        "src_no",
        "batch_no",
        "serial_no",
        "product__code",
        "product__name",
        "owner__code",
        "owner__name",
        "warehouse__code",
        "warehouse__name",
        "location__code",
        "location__name",
        "container__container_no",
        "container_no",
    ]
    # autocomplete_fields = _safe_fields(
    #     InventoryTransaction,
    #     ["owner", "product", "warehouse", "location"],
    # )
    readonly_fields = _safe_fields(InventoryTransaction, ["base_unit"])
    ordering = _safe_fields(InventoryTransaction, ["-id"])
    list_per_page = 50
    list_select_related = ("owner", "product", "warehouse", "location")


@admin.register(InventorySnapshotDaily)
class InventorySnapshotDailyAdmin(UnifiedProductAdminSearchMixin, ScopedInventoryReadAdmin):
    list_display = (
        "snapshot_date",
        "owner",
        "warehouse",
        "location",
        "product",
        "onhand_qty",
        "available_qty",
        "allocated_qty",
        "locked_qty",
        "damaged_qty",
        "snapshot_source",
        "created_at",
    )
    list_filter = ("snapshot_date", "owner", "warehouse", "location", "product", "snapshot_source")
    search_fields = (
        "batch_no",
        "serial_no",
        "product__code",
        "product__name",
        "owner__code",
        "owner__name",
        "warehouse__code",
        "warehouse__name",
        "location__code",
        "location__name",
    )
    readonly_fields = (
        "snapshot_date",
        "owner",
        "warehouse",
        "location",
        "product",
        "batch_no",
        "production_date",
        "expiry_date",
        "serial_no",
        "onhand_qty",
        "available_qty",
        "allocated_qty",
        "locked_qty",
        "damaged_qty",
        "unit_volume_m3_snapshot",
        "location_area_m2_snapshot",
        "snapshot_source",
        "created_at",
    )
    ordering = ("-snapshot_date", "owner", "warehouse", "location", "product")
    list_per_page = 50
    list_select_related = ("owner", "warehouse", "location", "product")


# === 表单：管理员库存快调（允许数量为正/负；0 不允许） ===
class QuickAdjustForm(forms.Form):
    owner = forms.ModelChoiceField(label="货主", queryset=Owner.objects.all(), required=True)
    warehouse = forms.ModelChoiceField(
        label="仓库", queryset=Warehouse.objects.all(), required=True
    )
    location = forms.ModelChoiceField(
        label="库位（可选，留空走默认）", queryset=Location.objects.all(), required=False
    )

    # 商品下拉：初始给 none，按所选货主收窄（JS 联动 + 服务器端兜底）
    product = forms.ModelChoiceField(label="商品", queryset=Product.objects.none(), required=True)

    qty_delta = forms.DecimalField(
        label="数量变动（+增/-减）",
        required=True,
        help_text="正数表示增加库存，负数表示减少库存；不允许 0。",
    )

    reason = forms.CharField(
        label="调整理由", required=False, max_length=120, initial="ADMIN_QUICK_ADJUST"
    )
    remark = forms.CharField(label="备注", required=False, widget=forms.Textarea(attrs={"rows": 2}))
    allow_negative = forms.BooleanField(
        label="允许可用量为负（谨慎）", required=False, initial=False
    )

    class Media:
        # 简单联动脚本：owner 变化 → product 下拉按货主刷新
        js = ("admin/quick_adjust_owner_linkage.js",)

    def __init__(self, *args, **kwargs):
        owner_id = kwargs.pop("owner_id", None)
        super().__init__(*args, **kwargs)
        # 初始根据 owner 收窄商品 queryset；无 owner 则不给选项（避免误选）
        if owner_id:
            self.fields["product"].queryset = Product.objects.filter(owner_id=owner_id).order_by(
                "name"
            )
        else:
            self.fields["product"].queryset = Product.objects.none()

    def clean_qty_delta(self):
        v = self.cleaned_data.get("qty_delta")
        if v is None or Decimal(v) == 0:
            raise forms.ValidationError("数量变动不能为 0")
        return Decimal(v)


def _adjust_products(owner_id):
    if not str(owner_id).isdecimal() or len(str(owner_id)) > 19:
        return Product.objects.none()
    return Product.objects.filter(owner_id=owner_id, is_active=True).order_by("name", "pk")


class _BaseQuickAdjustForm(forms.Form):
    owner = forms.ModelChoiceField(label="货主", queryset=Owner.objects.all())
    product = forms.ModelChoiceField(label="商品", queryset=Product.objects.none())
    serial_no = forms.CharField(
        label="序列号", max_length=64, required=False, help_text="仅序列号商品必填，每次调整 1 件。"
    )
    remark = forms.CharField(label="备注", required=False, widget=forms.Textarea(attrs={"rows": 2}))

    class Media:
        js = ("admin/quick_adjust_owner_linkage.js",)

    def __init__(self, *args, owner_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound:
            owner_id = self.data.get("owner")
        self.initial["owner"] = owner_id
        self.fields["product"].queryset = _adjust_products(owner_id)


class InboundQuickAdjustForm(_BaseQuickAdjustForm):
    package_id = forms.IntegerField(label="包装单位", required=False, min_value=1)
    box_qty = forms.IntegerField(
        label="包装单位数量",
        required=False,
        min_value=0,
        initial=0,
        widget=forms.NumberInput(attrs={"id": "box-qty"}),
    )
    base_qty = forms.IntegerField(
        label="基本单位数量",
        required=False,
        min_value=0,
        initial=0,
        widget=forms.NumberInput(attrs={"id": "base-qty"}),
    )
    total_qty = forms.DecimalField(
        label="总入库数量（基本单位）",
        required=False,
        max_digits=18,
        decimal_places=4,
        widget=forms.NumberInput(attrs={"id": "total-qty", "readonly": True}),
    )

    def _selected_package(self, product, package_id):
        # 兼容旧页面的单位名或换算数，仅用作查询条件，不直接参与过账计算。
        lookup = {"pk": package_id}
        if "package_id" not in self.data:
            if name := self.data.get("pack_uom"):
                lookup = {"uom__name": name}
            elif factor := self.data.get("pack_qty"):
                lookup = {"qty_in_base": forms.IntegerField(min_value=1).clean(factor)}
        return product.packages.get(
            is_active=True, uom__is_active=True, uom__is_deleted=False, qty_in_base__gt=0, **lookup
        )

    def clean(self):
        data = super().clean()
        if self.errors:
            return data

        # 按所选商品的有效包装重新计算，页面合计只用于发现过期的换算关系。
        total = data["base_qty"] or 0
        boxes = data["box_qty"] or 0
        if boxes:
            try:
                package = self._selected_package(data["product"], data["package_id"])
            except (ProductPackage.DoesNotExist, ProductPackage.MultipleObjectsReturned):
                self.add_error("package_id", "请选择该商品的有效包装单位。")
                return data
            total += boxes * package.qty_in_base

        if total <= 0:
            raise forms.ValidationError("入库数量必须大于 0。")
        if total >= 10**14:
            raise forms.ValidationError("总入库数量不能超过 14 位整数。")
        if data["total_qty"] is not None and data["total_qty"] != total:
            raise forms.ValidationError("包装换算或数量已变化，请核对总入库数量后重新提交。")
        data["qty_in"] = Decimal(total)
        return data

    def quantity_delta(self):
        return self.cleaned_data["qty_in"]


class OutboundQuickAdjustForm(_BaseQuickAdjustForm):
    qty_out = forms.DecimalField(
        label="出库数量",
        max_digits=18,
        decimal_places=4,
        min_value=Decimal("0.0001"),
        error_messages={"min_value": "出库数量必须大于 0。"},
    )

    def quantity_delta(self):
        return -self.cleaned_data["qty_out"]


class _QuickAdjustAdmin(admin.ModelAdmin):
    @property
    def url_prefix(self):
        return f"{self.opts.app_label}_{self.opts.model_name}"

    def changelist_view(self, request, extra_context=None):
        return redirect(reverse(f"admin:{self.url_prefix}_quick_adjust"))

    def get_urls(self):
        return [
            path(
                "quick-adjust/",
                self.admin_site.admin_view(self.quick_adjust_view),
                name=f"{self.url_prefix}_quick_adjust",
            ),
            path(
                "product-options/",
                self.admin_site.admin_view(self.product_options_view),
                name=f"{self.url_prefix}_product_options",
            ),
        ] + super().get_urls()

    def product_options_view(self, request):
        if not request.user.is_superuser:
            return HttpResponseForbidden("仅限超级用户使用")
        qs = _adjust_products(request.GET.get("owner"))
        q = (request.GET.get("q") or "").strip()
        if q:
            qs = filter_by_product_search(qs, q, product_field="pk")
        return JsonResponse({"results": [{"id": p.pk, "text": str(p)} for p in qs[:200]]})

    def quick_adjust_view(self, request):
        if not request.user.is_superuser:
            return HttpResponseForbidden("仅限超级用户使用")

        form = self.adjust_form(
            request.POST if request.method == "POST" else None, owner_id=request.GET.get("owner")
        )
        form.fields["product"].widget.attrs["data-source-url"] = reverse(
            f"admin:{self.url_prefix}_product_options"
        )
        title = self.opts.verbose_name
        if form.is_valid():
            data = form.cleaned_data
            adjustment = QuickAdjustInput(
                user=request.user,
                owner=data["owner"],
                product=data["product"],
                qty_base_delta=form.quantity_delta(),
                serial=data["serial_no"],
                remark=data["remark"] or "ADMIN_QUICK_ADJUST",
            )
            try:
                quick_adjust_via_post_task(adjustment)
            except Location.DoesNotExist:
                form.add_error(None, "默认调整库位不存在，请联系管理员检查库位配置。")
            except ValidationError as exc:
                form.add_error(None, exc.messages)
            except ValueError as exc:
                form.add_error(None, str(exc))
            except Exception:
                logger.exception("库存快调过账失败，商品 ID %s", adjustment.product.pk)
                form.add_error(None, f"{title}失败，请联系管理员。")
            else:
                messages.success(request, f"{title}已过账。")
                url = reverse(f"admin:{self.url_prefix}_quick_adjust")
                return redirect(f"{url}?owner={adjustment.owner.pk}")

        return render(
            request,
            self.adjust_template,
            {"opts": self.opts, "form": form, "title": title, "media": self.media + form.media},
        )


@admin.register(InventoryQuickInboundAdjust)
class InboundQuickAdjustAdmin(_QuickAdjustAdmin):
    adjust_form = InboundQuickAdjustForm
    adjust_template = "admin/inventory/quick_adjust_inbound_form.html"


@admin.register(InventoryQuickOutboundAdjust)
class OutboundQuickAdjustAdmin(_QuickAdjustAdmin):
    adjust_form = OutboundQuickAdjustForm
    adjust_template = "admin/inventory/quick_adjust_outbound_form.html"
