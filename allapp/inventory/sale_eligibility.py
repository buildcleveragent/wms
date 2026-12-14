"""Sale eligibility shared by catalogs, allocation, picking and inventory posting."""

from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Collate, Trim, Upper
from django.utils import timezone

from allapp.baseinfo.models import Owner
from allapp.inventory.models import InventoryDetail
from allapp.inventory.tracking import WHOLE_SERIAL_BALANCES
from allapp.locations.models import Location
from allapp.products.models import Product
from allapp.tasking.counting import inventory_count_frozen


def _batch_allowed(target_owner_id):
    # A product may collect lots without making them a prerequisite for sale.
    optional = Q(owner__require_batch_traceability=False)
    if target_owner_id is not None:
        optional &= Exists(
            Owner.objects.filter(pk=target_owner_id, require_batch_traceability=False)
        )
    return optional | Q(batch_no__regex=r"\S")


def sale_date(now=None):
    """Business date for physical stock and any known expiry on its cost record."""
    now = now or timezone.now()
    zone = ZoneInfo("Asia/Shanghai")
    return (now.replace(tzinfo=zone) if timezone.is_naive(now) else now.astimezone(zone)).date()


def sale_layers(queryset=None, *, now=None, target_owner_id=None, target_product_id=None):
    """Filter sellable layers, including expiry day in Shanghai and both sides of a transfer."""
    today = sale_date(now)
    queryset = InventoryDetail.objects.all() if queryset is None else queryset
    if target_owner_id is not None:
        if target_product_id is None:
            # Catalogs and multi-line previews precede selection of a particular sales line.
            from allapp.outbound.transfer_models import OwnerProductMapping

            mapping = OwnerProductMapping.objects.filter(
                source_product_id=OuterRef("product_id"), target_owner_id=target_owner_id
            )
            queryset = queryset.alias(
                sale_target_product_id=Subquery(mapping.values("target_product_id")[:1])
            )
            target_product_id = OuterRef("sale_target_product_id")
        queryset = queryset.filter(
            ~inventory_count_frozen(owner_id=target_owner_id, product_id=target_product_id)
        )
    # MySQL's default accent-insensitive comparison can equate different serials.
    return queryset.alias(
        sale_serial_key=Collate(Upper(Trim("serial_no_norm")), "utf8mb4_bin"),
    ).filter(
        ~inventory_count_frozen(),
        _batch_allowed(target_owner_id),
        # Known dates are facts even if tracking has since been disabled.
        Q(expiry_date__isnull=True) | Q(expiry_date__gte=today),
        Q(production_date__isnull=True)
        | Q(expiry_date__isnull=True)
        | Q(production_date__lte=F("expiry_date")),
        # Historical imports can lack the physical serial or its uniqueness key.
        # Check current product policy even if the layer's cached flag is stale.
        Q(product__serial_control=False)
        | Q(
            WHOLE_SERIAL_BALANCES,
            serial_no__regex=r"\S",
            sale_serial_key=Upper(Trim("serial_no")),
        ),
        Product.optional_expiry_dates("product__")
        | (
            Q(expiry_date__isnull=False)
            & (~Q(product__expiry_basis="MFG") | Q(production_date__isnull=False))
        ),
        is_active=True,
        is_deleted=False,
        product__owner_id=F("owner_id"),
        location__warehouse_id=F("warehouse_id"),
        location__is_active=True,
        location__is_deleted=False,
        location__is_disabled=False,
        location__is_frozen=False,
    )


def sale_shortage_hint(*, owner_id, warehouse_id, product_id, zone_types=None):
    """Explain excluded physical stock only on shortage, without exposing stock to buyers."""
    stock = InventoryDetail.objects.filter(
        owner_id=owner_id,
        warehouse_id=warehouse_id,
        product_id=product_id,
        is_active=True,
        available_qty__gt=0,
    )
    if zone_types is not None:
        stock = stock.filter(zone_type__in=zone_types)
    if stock.filter(inventory_count_frozen()).exists():
        return "部分库存处于盘点冻结中。"
    if stock.exclude(_batch_allowed(None)).exists():
        return "货主要求强制批次追溯，缺少批次号的库存不可销售。"
    return ""


def locked_sale_layer_ids(details, *, target_owner_id=None, target_product_id=None):
    """Recheck eligibility while holding the warehouse, inventory and location locks."""
    locations = sorted({detail.location_id for detail in details})
    list(
        Location.all_objects.select_for_update()
        .filter(pk__in=locations)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    return set(
        sale_layers(target_owner_id=target_owner_id, target_product_id=target_product_id)
        .select_for_update()
        .filter(pk__in=[d.pk for d in details])
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def require_sale_layers(details, *, target_owner_id=None, target_product_id=None):
    details = list(details)
    eligible = locked_sale_layer_ids(
        details, target_owner_id=target_owner_id, target_product_id=target_product_id
    )
    if eligible != {detail.pk for detail in details}:
        raise ValidationError(
            "预留库存已过期、效期或序列号资料异常、缺少强制追溯批次号、"
            "处于盘点冻结中或库位不可用。请仓管核对实物并重配失效库存。"
        )


def selling_task(task):
    if task.task_type not in ("PICK", "DISPATCH"):
        return False
    if task.source_app == "pos":
        return True
    from allapp.outbound.services import _order_for_outbound_task

    order = _order_for_outbound_task(task)
    return bool(order and order.outbound_type == "SALES")
