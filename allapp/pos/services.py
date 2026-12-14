from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DateField, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from allapp.core.choices import InvTxType, ZoneType
from allapp.core.models import DocSequence
from allapp.inventory.locking import (
    lock_warehouses_for_inventory_write,
    run_inventory_write_with_retry,
)
from allapp.inventory.models import (
    InventoryDetail,
    InventorySummary,
    InventoryTransaction,
)
from allapp.inventory.operation_time import inventory_now, inventory_operation
from allapp.inventory.sale_eligibility import locked_sale_layer_ids, sale_layers, sale_shortage_hint
from allapp.inventory.services import lock_active_inventory_details_for_update
from allapp.outbound.enums import PricingStatus
from allapp.outbound.models import OutboundOrder, OutboundOrderLine
from allapp.products.models import Product
from allapp.products.pricing import InvalidSalePriceRule, minimum_sale_price
from allapp.products.quantities import sale_quantity_error, sale_quantity_rules
from allapp.tasking.counting import (
    CountStockKey,
    assert_inventory_not_count_locked,
    assert_inventory_scopes_not_count_locked,
)
from allapp.tasking.models import TaskScanLog, TaskStatusLog, WmsTask, WmsTaskLine
from allapp.tasking.pick_inventory import pick_quantity_text
from allapp.tasking.posting_exec import execute_posting_handler

from .access import pos_warehouse_allowed
from .inventory_trace import resolve_sale_issue_layers, restore_sale_cost_layers
from .models import (
    PosAuditLog,
    PosCustomer,
    PosCustomerRepayment,
    PosPayment,
    PosPaymentLine,
    PosRefund,
    PosReturn,
    PosReturnLine,
    PosSale,
    PosSaleLine,
    PosSaleOrder,
    PosShift,
)
from .quantities import document_quantities, quantity_text, unit_fields
from .shift_services import current_shift_for_user

ZERO = Decimal("0")
QTY4 = Decimal("0.0001")
QTY3 = Decimal("0.001")
MONEY = Decimal("0.01")
PRICE = Decimal("0.0001")
POS_ORDER_MEMO_PREFIX = "[POS]"
POS_ORDER_CLOSE_REASON = "POS即时销售完成"
POS_SALE_ZONE_TYPES = (ZoneType.PICK, ZoneType.STORAGE)
POS_SALE_ZONE_ERROR = "POS 仅支持从拣货区和存储区销售。"


def _decimal(value, default=ZERO):
    if value in (None, ""):
        return default
    return Decimal(str(value))


def _q4(value):
    return _decimal(value).quantize(QTY4, rounding=ROUND_HALF_UP)


def _q3(value):
    return _decimal(value).quantize(QTY3, rounding=ROUND_HALF_UP)


def _money(value):
    return _decimal(value).quantize(MONEY, rounding=ROUND_HALF_UP)


def _price(value):
    return _decimal(value).quantize(PRICE, rounding=ROUND_HALF_UP)


def _make_sale_no(now=None):
    now = now or timezone.now()
    if timezone.is_aware(now):
        now = timezone.localtime(now)
    prefix = f"P{now:%y%m%d}"
    for _ in range(8):
        latest_no = (
            PosSale.objects.select_for_update()
            .filter(sale_no__startswith=prefix)
            .order_by("-sale_no")
            .values_list("sale_no", flat=True)
            .first()
        )
        latest_seq = 0
        if latest_no:
            suffix = str(latest_no)[len(prefix) :]
            latest_seq = int(suffix) if suffix.isdigit() else 0
        sale_no = f"{prefix}{latest_seq + 1:05d}"
        if not PosSale.objects.filter(sale_no=sale_no).exists():
            return sale_no
    raise ValidationError("无法生成 POS 销售单号，请重试。")


def _make_return_no(now=None):
    now = now or timezone.now()
    for _ in range(8):
        return_no = f"PR{now:%Y%m%d%H%M%S}{uuid4().hex[:6].upper()}"
        if not PosReturn.objects.filter(return_no=return_no).exists():
            return return_no
    raise ValidationError("无法生成 POS 退货单号，请重试。")


def _make_repayment_no(now=None):
    now = now or timezone.now()
    if timezone.is_aware(now):
        now = timezone.localtime(now)
    prefix = f"PH{now:%y%m%d}"
    for _ in range(8):
        latest_no = (
            PosCustomerRepayment.objects.select_for_update()
            .filter(repayment_no__startswith=prefix)
            .order_by("-repayment_no")
            .values_list("repayment_no", flat=True)
            .first()
        )
        latest_seq = 0
        if latest_no:
            suffix = str(latest_no)[len(prefix) :]
            latest_seq = int(suffix) if suffix.isdigit() else 0
        repayment_no = f"{prefix}{latest_seq + 1:05d}"
        if not PosCustomerRepayment.objects.filter(repayment_no=repayment_no).exists():
            return repayment_no
    raise ValidationError("无法生成 POS 客户还款单号，请重试。")


def _error(field, message):
    raise ValidationError({field: message})


def _normalize_stock_zone_type(value):
    if value in (None, ""):
        return None
    try:
        zone_type = int(value)
    except (TypeError, ValueError):
        _error("stock_zone_type", "库存范围参数无效。")
    valid_zone_types = {choice.value for choice in ZoneType}
    if zone_type not in valid_zone_types:
        _error("stock_zone_type", "库存范围参数无效。")
    return zone_type


def pos_sale_zone_types(zone_type=None):
    """Resolve the POS sale pool, optionally narrowed to a single saleable zone."""
    if zone_type is None:
        return POS_SALE_ZONE_TYPES
    if zone_type not in POS_SALE_ZONE_TYPES:
        _error("stock_zone_type", POS_SALE_ZONE_ERROR)
    return (zone_type,)


def _pos_order_memo(remark):
    remark = (remark or "").strip()
    if not remark:
        return POS_ORDER_MEMO_PREFIX
    return f"{POS_ORDER_MEMO_PREFIX} {remark}"[:100]


def _idempotency_fingerprint(
    *,
    warehouse_id,
    customer_id,
    src_bill_no,
    remark,
    items,
    payment,
    payments,
    stock_zone_type,
):
    payment = payment or {}
    payments = payments or []
    canonical_items = [
        dict(
            {
                "product_id": int(item["product_id"]),
                "qty": str(_q3(item["qty"])),
                "price": str(_price(item["price"])),
            },
            **({"amount": str(_money(item["amount"]))} if item.get("amount") is not None else {}),
            **({"is_gift": True} if item.get("is_gift") else {}),
            **({"onsite_price": True} if item.get("onsite_price") else {}),
        )
        for item in items
    ]
    canonical = {
        "warehouse_id": warehouse_id,
        "customer_id": customer_id or None,
        "src_bill_no": (src_bill_no or "").strip(),
        "remark": (remark or "").strip(),
        "stock_zone_type": stock_zone_type,
        "payment": {
            "method": (payment.get("method") or "").strip().upper(),
            "amount_received": (
                str(_money(payment.get("amount_received")))
                if payment.get("amount_received") not in (None, "")
                else ""
            ),
            "reference_no": (payment.get("reference_no") or "").strip(),
        },
        "payments": [
            {
                "method": (item.get("method") or "").strip().upper(),
                "amount": str(_money(item.get("amount"))),
                "amount_received": (
                    str(_money(item.get("amount_received")))
                    if item.get("amount_received") not in (None, "")
                    else ""
                ),
                "reference_no": (item.get("reference_no") or "").strip(),
            }
            for item in payments
        ],
        "items": canonical_items,
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _return_fingerprint(*, sale_id, reason, lines, refunds):
    canonical = {
        "sale_id": int(sale_id),
        "reason": (reason or "").strip(),
        "lines": [
            {
                "sale_line_id": int(item["sale_line_id"]),
                "qty": str(_q3(item["qty"])),
            }
            for item in lines
        ],
        "refunds": [
            {
                "method": (item.get("method") or "").strip().upper(),
                "amount": str(_money(item.get("amount"))),
                "reference_no": (item.get("reference_no") or "").strip(),
                "status": (item.get("status") or PosRefund.Status.REFUNDED).strip().upper(),
            }
            for item in refunds
        ],
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _audit(*, action, user, sale=None, return_order=None, shift=None, reason="", metadata=None):
    return PosAuditLog.objects.create(
        action=action,
        sale=sale,
        return_order=return_order,
        shift=shift,
        actor=user if user and user.is_authenticated else None,
        reason=(reason or "").strip(),
        metadata=metadata or {},
    )


def _cash_customer(owner_id, user):
    Customer = apps.get_model("baseinfo", "Customer")
    from allapp.baseinfo.customer_access import customers_for_owner

    customer = (
        customers_for_owner(owner_id).filter(owner_customer_code="CASH").order_by("id").first()
    )
    if customer:
        return customer
    return Customer.objects.create(owner_id=owner_id, code="CASH", name="散客", salesperson=user)


def _load_products(items, warehouse_id):
    product_ids = [item["product_id"] for item in items]
    products = {
        product.id: product
        for product in Product.objects.filter(
            id__in=product_ids,
            is_active=True,
            pk__in=InventoryDetail.objects.filter(warehouse_id=warehouse_id, is_active=True).values(
                "product_id"
            ),
        ).select_related("owner", "base_uom")
    }
    missing = [product_id for product_id in product_ids if product_id not in products]
    if missing:
        _error("items", f"商品不存在或已停用：{missing}")
    return products


def _validate_prices_and_shape(items, products):
    normalized = []
    qty_by_product = defaultdict(lambda: ZERO)
    for raw in items:
        product = products[raw["product_id"]]
        error = sale_quantity_error(_decimal(raw["qty"]), **sale_quantity_rules(product))
        if error:
            _error("items", f"{product.code} {error}")
        qty = _q3(raw["qty"])
        price = _price(raw["price"])
        if qty <= 0:
            _error("items", "商品数量必须大于 0。")

        explicit_amount = raw.get("amount")
        if explicit_amount is not None:
            amount = _money(explicit_amount)
            derived_price = _price(amount / qty)
            if price != derived_price:
                _error(
                    "price",
                    f"{product.code} 成交单价必须等于总金额除以数量后的四位小数结果 {derived_price}。",
                )
            price = derived_price
        else:
            amount = _money(qty * price)

        is_gift = raw.get("is_gift", False)
        onsite_price = raw.get("onsite_price", False)
        if onsite_price and (product.price is not None or is_gift or explicit_amount is not None):
            _error(
                "onsite_price",
                f"{product.code} 请重新核对档案，现场定价只适用于未定价商品的正单价。",
            )
        if is_gift:
            price_source = "gift"
            if product.price is None:
                _error("is_gift", f"{product.code} 未定价，须录入正单价，不可赠送。")
            if price != ZERO or amount != ZERO:
                _error("is_gift", f"{product.code} 赠品的成交单价和金额必须为零。")
        else:
            if product.price is None:
                if not onsite_price:
                    _error("onsite_price", f"{product.code} 未定价，请核对并录入现场单价。")
                price_source = "onsite"
            elif explicit_amount is not None:
                price_source = "entered_amount"
            else:
                price_source = "unit_price"
            if price <= ZERO or amount <= ZERO:
                _error("price", f"{product.code} 普通销售须填写正单价，行金额至少为 0.01。")
            try:
                lowest = minimum_sale_price(
                    base_price=getattr(product, "price", None),
                    min_price=getattr(product, "min_price", None),
                    max_discount=getattr(product, "max_discount", None),
                )
            except InvalidSalePriceRule as exc:
                _error("price", f"{product.code} 价格配置错误：{exc}")
            if lowest is not None and price < lowest:
                _error("price", f"{product.code} 成交价不能低于 {lowest}。")
            if lowest is not None and explicit_amount is not None:
                minimum_amount = _money(qty * lowest)
                if amount < minimum_amount:
                    _error(
                        "amount",
                        f"{product.code} 成交金额不能低于 {minimum_amount}。",
                    )

        qty_by_product[product.id] += qty
        normalized.append(
            {
                "product": product,
                "qty": qty,
                "price": price,
                "amount": amount,
                "is_gift": is_gift,
                "price_source": price_source,
                "amount_entered": explicit_amount is not None,
            }
        )
    return normalized, qty_by_product


def pos_stock_layers(*, warehouse_id, owner_id, product_id, zone_types):
    layers = sale_layers().filter(
        warehouse_id=warehouse_id,
        product_id=product_id,
        zone_type__in=zone_types,
        is_active=True,
        available_qty__gt=0,
    )
    if owner_id is not None:
        layers = layers.filter(owner_id=owner_id)
    return layers


def available_pos_stock(*, warehouse_id, owner_id, product_id, zone_types):
    result = pos_stock_layers(
        warehouse_id=warehouse_id, owner_id=owner_id, product_id=product_id, zone_types=zone_types
    ).aggregate(total=Sum("available_qty"))
    return result["total"] or ZERO


def _validate_stock(qty_by_product, products, warehouse_id, *, zone_types):
    for product_id, required_qty in qty_by_product.items():
        product = products[product_id]
        available = available_pos_stock(
            warehouse_id=warehouse_id,
            owner_id=product.owner_id,
            product_id=product_id,
            zone_types=zone_types,
        )
        if available < required_qty:
            hint = sale_shortage_hint(
                owner_id=product.owner_id,
                warehouse_id=warehouse_id,
                product_id=product_id,
                zone_types=zone_types,
            )
            _error(
                "items",
                f"{product.code} 可售库存不足，可售 {available}，需要 {required_qty}。{hint}",
            )


def _normalize_payment(payment, total_amount):
    payment = payment or {}
    method = (payment.get("method") or "").strip().upper()
    valid_methods = {choice.value for choice in PosPayment.Method}
    if method not in valid_methods:
        _error("payment", "请选择有效的支付方式。")

    if method == PosPayment.Method.CREDIT:
        received = _money(payment.get("amount_received", ZERO))
        if received != ZERO:
            _error("payment", "赊账实收金额必须为 0。")
        change = ZERO.quantize(MONEY)
    elif method == PosPayment.Method.CASH:
        received = _money(payment.get("amount_received"))
        if received < total_amount:
            _error("payment", "现金实收金额不能小于应收金额。")
        change = _money(received - total_amount)
    else:
        received = _money(payment.get("amount_received", total_amount))
        if received != total_amount:
            _error("payment", "非现金支付实收金额必须等于应收金额。")
        change = ZERO.quantize(MONEY)

    return {
        "method": method,
        "amount_due": total_amount,
        "amount_received": received,
        "change_amount": change,
        "reference_no": (payment.get("reference_no") or "").strip(),
    }


def _normalize_payment_lines(payment, payments, total_amount, *, allow_credit=False):
    payments = payments or []
    raw_lines = list(payments)
    if not raw_lines:
        payment_data = _normalize_payment(payment, total_amount)
        raw_lines = [
            {
                "method": payment_data["method"],
                "amount": total_amount,
                "amount_received": payment_data["amount_received"],
                "reference_no": payment_data["reference_no"],
            }
        ]

    valid_methods = {choice.value for choice in PosPayment.Method}
    result = []
    paid_amount = ZERO.quantize(MONEY)
    for raw in raw_lines:
        method = (raw.get("method") or "").strip().upper()
        if method not in valid_methods:
            _error("payments", "请选择有效的支付方式。")
        amount = _money(raw.get("amount", raw.get("amount_received")))
        zero_total_payment = total_amount == ZERO and len(raw_lines) == 1 and amount == ZERO
        if amount < 0 or (amount == ZERO and not zero_total_payment):
            _error("payments", "支付金额必须大于 0。")
        if method == PosPayment.Method.CREDIT:
            if not allow_credit and not zero_total_payment:
                _error("customer_id", "赊账必须先选择客户。")
            received = _money(raw.get("amount_received", ZERO))
            if received != ZERO:
                _error("payments", "赊账明细实收金额必须为 0。")
            change = ZERO.quantize(MONEY)
        elif method == PosPayment.Method.CASH:
            received = _money(raw.get("amount_received", amount))
            if received < amount:
                _error("payments", "现金实收金额不能小于现金抵扣金额。")
            change = _money(received - amount)
        else:
            received = _money(raw.get("amount_received", amount))
            if received != amount:
                _error("payments", "非现金支付实收金额必须等于抵扣金额。")
            change = ZERO.quantize(MONEY)
        paid_amount = _money(paid_amount + amount)
        result.append(
            {
                "method": method,
                "amount": amount,
                "amount_received": received,
                "change_amount": change,
                "reference_no": (raw.get("reference_no") or "").strip(),
            }
        )

    if paid_amount != total_amount:
        _error("payments", f"支付明细合计 {paid_amount} 必须等于应收金额 {total_amount}。")
    return result


def _payment_summary_from_lines(payment_lines, total_amount):
    if len(payment_lines) == 1:
        method = payment_lines[0]["method"]
        reference_no = payment_lines[0]["reference_no"]
    else:
        method = PosPayment.Method.OTHER
        reference_no = "MULTI"
    return {
        "method": method,
        "amount_due": total_amount,
        "amount_received": _money(sum((line["amount_received"] for line in payment_lines), ZERO)),
        "change_amount": _money(sum((line["change_amount"] for line in payment_lines), ZERO)),
        "reference_no": reference_no,
    }


def _normalize_refunds(refunds, total_amount):
    refunds = refunds or []
    if not refunds and total_amount == ZERO:
        return []
    if not refunds:
        _error("refunds", "退货必须填写退款方式和退款金额。")
    valid_methods = {choice.value for choice in PosPayment.Method}
    valid_statuses = {choice.value for choice in PosRefund.Status}
    result = []
    refund_total = ZERO.quantize(MONEY)
    for raw in refunds:
        method = (raw.get("method") or "").strip().upper()
        if method not in valid_methods:
            _error("refunds", "请选择有效的退款方式。")
        status = (raw.get("status") or PosRefund.Status.REFUNDED).strip().upper()
        if status not in valid_statuses:
            _error("refunds", "请选择有效的退款状态。")
        amount = _money(raw.get("amount"))
        if amount <= 0:
            _error("refunds", "退款金额必须大于 0。")
        refund_total = _money(refund_total + amount)
        result.append(
            {
                "method": method,
                "amount": amount,
                "reference_no": (raw.get("reference_no") or "").strip(),
                "status": status,
            }
        )
    if refund_total != total_amount:
        _error("refunds", f"退款明细合计 {refund_total} 必须等于退货金额 {total_amount}。")
    return result


def _refresh_summaries(pairs):
    for owner_id, product_id in {pair for pair in pairs if pair and all(pair)}:
        aggregates = InventoryDetail.objects.filter(
            owner_id=owner_id,
            product_id=product_id,
            is_active=True,
        ).aggregate(
            onhand=Sum("onhand_qty"),
            allocated=Sum("allocated_qty"),
            locked=Sum("locked_qty"),
            damaged=Sum("damaged_qty"),
        )
        product = Product.objects.select_related("base_uom").get(pk=product_id)
        summary = (
            InventorySummary.objects.select_for_update()
            .filter(owner_id=owner_id, product_id=product_id, is_active=True)
            .first()
        )
        if summary is None:
            summary = InventorySummary(owner_id=owner_id, product_id=product_id)
        summary.base_unit = product.base_uom.code if product.base_uom_id else ""
        summary.onhand_qty = aggregates["onhand"] or ZERO
        summary.allocated_qty = aggregates["allocated"] or ZERO
        summary.locked_qty = aggregates["locked"] or ZERO
        summary.damaged_qty = aggregates["damaged"] or ZERO
        summary.available_qty = (
            summary.onhand_qty - summary.allocated_qty - summary.locked_qty - summary.damaged_qty
        )
        summary.save()


def _fefo_details(owner_id, warehouse_id, product_id, *, zone_type=None):
    expiry_sort = Coalesce(
        "expiry_date",
        Value(date(9999, 12, 31), output_field=DateField()),
    )
    return (
        pos_stock_layers(
            warehouse_id=warehouse_id,
            owner_id=owner_id,
            product_id=product_id,
            zone_types=pos_sale_zone_types(zone_type),
        )
        .select_for_update(skip_locked=True)
        .order_by(expiry_sort.asc(), "-onhand_qty", "id")
    )


def _insert_inventory_tx(*, tx_type, detail, qty_delta, sale_line, sale_no, memo, now):
    return InventoryTransaction.objects.create(
        tx_type=tx_type,
        owner_id=detail.owner_id,
        product_id=detail.product_id,
        warehouse_id=detail.warehouse_id,
        location_id=detail.location_id,
        subwarehouse_id=detail.subwarehouse_id,
        container_id=detail.container_id,
        zone_type=detail.zone_type,
        batch_no=detail.batch_no or "",
        production_date=detail.production_date,
        expiry_date=detail.expiry_date,
        serial_no=detail.serial_no or "",
        qty_delta=_q4(qty_delta),
        src_model="PosSaleLine",
        src_id=sale_line.id,
        src_line_id=detail.id,
        src_no=sale_no,
        memo=memo,
        posted_at=now,
        posting_batch=sale_no[:40],
    )


def _deduct_stock_for_line(sale_line, warehouse_id, sale_no, now, *, zone_type=None):
    remaining = _q4(sale_line.qty)
    touched = set()
    for detail in _fefo_details(
        sale_line.owner_id, warehouse_id, sale_line.product_id, zone_type=zone_type
    ):
        if remaining <= 0:
            break
        available = _q4(detail.available_qty)
        if available <= 0:
            continue
        take = min(available, remaining)
        if _q4(detail.onhand_qty) < take:
            take = min(_q4(detail.onhand_qty), take)
        if take <= 0:
            continue

        detail.onhand_qty = _q4(detail.onhand_qty - take)
        detail.available_qty = _q4(
            detail.onhand_qty - detail.allocated_qty - detail.locked_qty - detail.damaged_qty
        )
        detail.save()
        _insert_inventory_tx(
            tx_type=InvTxType.ISSUE,
            detail=detail,
            qty_delta=-take,
            sale_line=sale_line,
            sale_no=sale_no,
            memo="POS_SALE",
            now=now,
        )
        touched.add((detail.owner_id, detail.product_id))
        remaining = _q4(remaining - take)

    if remaining > 0:
        product = sale_line.product
        _error("items", f"{product.code} 可售库存不足，缺口 {remaining}。")
    _refresh_summaries(touched)


def _pos_pick_scan_fp(*, sale_id, sale_line_id, detail_id, qty):
    normalized_qty = pick_quantity_text(qty)
    raw = f"POS_SALE|{sale_id}|{sale_line_id}|{detail_id}|{normalized_qty}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _create_pos_pick_tasks_and_post(
    *,
    sale,
    orders,
    line_bindings,
    warehouse_id,
    zone_types,
    user,
    now,
):
    """Reserve exact FEFO layers, create POS PICK evidence, and post every owner task."""

    actor = user if user and user.is_authenticated else None
    pairs = {
        (binding["sale_line"].owner_id, binding["sale_line"].product_id)
        for binding in line_bindings
    }
    locked_details = lock_active_inventory_details_for_update(pairs)
    details_by_pair = defaultdict(list)
    warehouse_details = [
        detail
        for detail in locked_details
        if detail.warehouse_id == warehouse_id and detail.zone_type in zone_types
    ]
    eligible_ids = locked_sale_layer_ids(warehouse_details)
    for detail in warehouse_details:
        if detail.pk not in eligible_ids:
            continue
        details_by_pair[(detail.owner_id, detail.product_id)].append(detail)

    tasks_by_order = {}
    for order in sorted(orders, key=lambda value: (value.owner_id, value.id)):
        task = WmsTask.objects.create(
            task_no=DocSequence.next_code(
                doc_type="JH",
                warehouse=order.warehouse,
                owner=order.owner,
                biz_date=order.biz_date,
            ),
            task_type=WmsTask.TaskType.PICK,
            owner_id=order.owner_id,
            warehouse_id=order.warehouse_id,
            task_group_no=sale.sale_no,
            ref_no=sale.sale_no,
            source_app="pos",
            source_model=order._meta.model_name,
            source_pk=str(order.id),
            status=WmsTask.Status.RESERVED,
            review_status=WmsTask.ReviewStatus.NOT_READY,
            posting_status=WmsTask.PostingStatus.NOT_READY,
            created_by=actor,
            remark="POS 销售自动出库",
        )
        tasks_by_order[order.id] = task

    task_splits = []
    sorted_bindings = sorted(
        line_bindings,
        key=lambda binding: (
            binding["sale_line"].owner_id,
            binding["sale_line"].product_id,
            binding["sale_line"].line_no,
        ),
    )
    for binding in sorted_bindings:
        sale_line = binding["sale_line"]
        order_line = binding["order_line"]
        order = binding["order"]
        task = tasks_by_order[order.id]
        # Sales lines use three places. Each physical batch and the remainder use four.
        remaining = _q4(sale_line.qty)
        candidates = sorted(
            details_by_pair[(sale_line.owner_id, sale_line.product_id)],
            key=lambda detail: (
                detail.expiry_date is None,
                detail.expiry_date or date.max,
                -detail.onhand_qty,
                detail.id,
            ),
        )

        for detail in candidates:
            if remaining <= 0:
                break
            take = min(detail.available_qty, detail.onhand_qty, remaining)
            if take <= 0:
                continue

            assert_inventory_not_count_locked(
                owner_id=detail.owner_id,
                warehouse_id=detail.warehouse_id,
                product_id=detail.product_id,
                location_id=detail.location_id,
                batch_no=detail.batch_no,
                task=task,
            )

            detail.allocated_qty = _q4(detail.allocated_qty + take)
            detail.save()
            task_line = WmsTaskLine.objects.create(
                task=task,
                product=sale_line.product,
                from_location_id=detail.location_id,
                qty_plan=take,
                qty_done=take,
                status=WmsTaskLine.Status.COMPLETED,
                started_at=now,
                finished_at=now,
                finished_by=actor,
                src_model="OutboundOrderLine",
                src_id=order_line.id,
                scan_snapshot_rev=0,
                plan_meta={
                    "pos_sale_id": sale.id,
                    "sale_no": sale.sale_no,
                    "pos_sale_line_id": sale_line.id,
                    "outbound_order_id": order.id,
                    "outbound_order_line_id": order_line.id,
                    "source_inventory_detail_id": detail.id,
                    "subwarehouse_id": detail.subwarehouse_id,
                    "container_id": detail.container_id,
                    "zone_type": detail.zone_type,
                    "serial_no": detail.serial_no or "",
                    "reserved_qty": pick_quantity_text(take),
                },
                created_by=actor,
            )
            task_splits.append((task, task_line, sale_line, detail, take))
            remaining -= take

        if remaining > 0:
            _error(
                "items",
                f"{sale_line.product.code} 可售库存不足，缺口 {remaining}。",
            )

    for task in sorted(tasks_by_order.values(), key=lambda value: (value.owner_id, value.id)):
        task.status = WmsTask.Status.COMPLETED
        task.review_status = WmsTask.ReviewStatus.APPROVED
        task.posting_status = WmsTask.PostingStatus.PENDING
        task.released_at = now
        task.started_at = now
        task.finished_at = now
        task.picked_by = actor
        task.approved_by = actor
        task.approved_at = now
        task.approval_note = "POS 销售自动审核"
        task.updated_by = actor
        task.save()
        TaskStatusLog.objects.create(
            task=task,
            old_status=WmsTask.Status.RESERVED,
            new_status=WmsTask.Status.COMPLETED,
            changed_by=actor,
            note="POS 销售自动拣货完成",
        )

    for task, task_line, sale_line, detail, take in task_splits:
        TaskScanLog.objects.create(
            owner_id=task.owner_id,
            warehouse_id=task.warehouse_id,
            task=task,
            task_line=task_line,
            product_id=sale_line.product_id,
            location_id=detail.location_id,
            barcode=(detail.serial_no or None),
            label_key=None,
            method=TaskScanLog.Method.API,
            source="API",
            by_user=actor,
            code_type="SERIAL" if detail.serial_no else "UNIT",
            qty_base_delta=take,
            lot_no=detail.batch_no or None,
            mfg_date=detail.production_date,
            exp_date=detail.expiry_date,
            status=TaskScanLog.ScanStatus.OK,
            review_status=TaskScanLog.ReviewStatus.APPROVED,
            reviewed_by=actor,
            reviewed_at=now,
            fp=_pos_pick_scan_fp(
                sale_id=sale.id,
                sale_line_id=sale_line.id,
                detail_id=detail.id,
                qty=take,
            ),
            scan_snapshot_rev=0,
        )

    for task in sorted(tasks_by_order.values(), key=lambda value: (value.owner_id, value.id)):
        affected = execute_posting_handler(
            task,
            note="POS销售自动出库",
            by_user=actor,
        )
        if affected <= 0:
            raise ValidationError(f"POS PICK 任务 {task.task_no} 未生成库存流水")


def _lock_original_inventory_details(*, sale_no, sale_lines, resolved_layers):
    """Lock restore scopes first, then lock exact original rows including inactive rows."""

    line_by_id = {line.id: line for line in sale_lines}
    detail_specs = {}
    for sale_line_id, layers in resolved_layers.items():
        sale_line = line_by_id[sale_line_id]
        for layer in layers:
            spec = (
                sale_line.owner_id,
                sale_line.product_id,
                sale_line.sale.warehouse_id,
            )
            previous = detail_specs.setdefault(layer.inventory_detail_id, spec)
            if previous != spec:
                raise ValidationError("原销售库存层被多个货主、商品或仓库错误引用")

    lock_active_inventory_details_for_update(
        {(owner_id, product_id) for owner_id, product_id, _warehouse_id in detail_specs.values()}
    )
    details = {}
    for detail_id, (owner_id, product_id, warehouse_id) in sorted(
        detail_specs.items(),
        key=lambda item: (item[1][0], item[1][1], item[1][2], item[0]),
    ):
        try:
            detail = InventoryDetail.objects.select_for_update().get(pk=detail_id)
        except InventoryDetail.DoesNotExist as exc:
            raise ValidationError(
                f"{sale_no} 原销售库存层 {detail_id} 不存在或已软删除，无法回补"
            ) from exc
        if (
            detail.owner_id != owner_id
            or detail.product_id != product_id
            or detail.warehouse_id != warehouse_id
        ):
            raise ValidationError(f"{sale_no} 原销售库存层 {detail_id} 与销售商品归属不一致")
        details[detail_id] = detail
    return details


@inventory_operation()
def _restore_stock_from_sale(sale, user, reason):
    now = inventory_now()
    batch_no = f"{sale.sale_no}-VOID"
    sale_lines = list(
        sale.lines.select_related("sale", "product", "outbound_order_line__order").order_by(
            "owner_id", "product_id", "line_no", "id"
        )
    )
    resolved = resolve_sale_issue_layers(sale_lines, for_update=True)
    details = _lock_original_inventory_details(
        sale_no=sale.sale_no,
        sale_lines=sale_lines,
        resolved_layers=resolved,
    )
    line_by_id = {line.id: line for line in sale_lines}
    entries = [
        (line_by_id[line_id], layer) for line_id, layers in resolved.items() for layer in layers
    ]
    entries.sort(
        key=lambda item: (
            item[0].owner_id,
            item[0].product_id,
            item[1].inventory_detail_id,
            item[1].issue_tx_id,
        )
    )

    assert_inventory_scopes_not_count_locked(
        CountStockKey.from_detail(detail) for detail in details.values()
    )
    touched = set()
    for sale_line, layer in entries:
        detail = details[layer.inventory_detail_id]
        qty = layer.qty
        detail.onhand_qty = _q4(detail.onhand_qty + qty)
        detail.available_qty = _q4(
            detail.onhand_qty - detail.allocated_qty - detail.locked_qty - detail.damaged_qty
        )
        detail.save()
        receipt = InventoryTransaction.objects.create(
            tx_type=InvTxType.RECEIVE,
            owner_id=detail.owner_id,
            product_id=detail.product_id,
            warehouse_id=detail.warehouse_id,
            location_id=detail.location_id,
            subwarehouse_id=detail.subwarehouse_id,
            container_id=detail.container_id,
            zone_type=detail.zone_type,
            batch_no=detail.batch_no or "",
            production_date=detail.production_date,
            expiry_date=detail.expiry_date,
            serial_no=detail.serial_no or "",
            qty_delta=qty,
            src_model="PosSaleLine",
            src_id=sale_line.id,
            src_line_id=detail.id,
            src_no=sale.sale_no,
            memo=(reason or "POS_VOID")[:255],
            posted_at=now,
            posting_batch=batch_no[:40],
        )
        restore_sale_cost_layers(
            receipt=receipt, detail=detail, issues=[layer], already_returned=ZERO, user=user
        )
        touched.add((detail.owner_id, detail.product_id))
    _refresh_summaries(touched)


def _returned_totals_by_sale_line(sale_line_ids):
    rows = (
        PosReturnLine.objects.filter(
            sale_line_id__in=sale_line_ids,
            return_order__status=PosReturn.Status.COMPLETED,
        )
        .values("sale_line_id")
        .annotate(qty=Sum("qty"), amount=Sum("amount"))
    )
    return {
        row["sale_line_id"]: {
            "qty": row["qty"] or ZERO,
            "amount": row["amount"] or ZERO,
        }
        for row in rows
    }


def _allocated_return_amount(*, sale_qty, sale_amount, returned_qty, returned_amount, return_qty):
    sale_qty = _q3(sale_qty)
    sale_amount = _money(sale_amount)
    returned_qty = _q3(returned_qty)
    returned_amount = _money(returned_amount)
    return_qty = _q3(return_qty)
    cumulative_qty = _q3(returned_qty + return_qty)
    if cumulative_qty == sale_qty:
        cumulative_amount = sale_amount
    else:
        cumulative_amount = _money(sale_amount * cumulative_qty / sale_qty)
    return _money(cumulative_amount - returned_amount)


def _restore_stock_for_return_lines(return_lines, return_no, now, user):
    return_lines = list(return_lines)
    if not return_lines:
        return
    return_order_id = return_lines[0].return_order_id
    sale_lines = {line.sale_line_id: line.sale_line for line in return_lines}
    source_sale_no = next(iter(sale_lines.values())).sale.sale_no
    resolved = resolve_sale_issue_layers(sale_lines.values(), for_update=True)
    details = _lock_original_inventory_details(
        sale_no=source_sale_no,
        sale_lines=sale_lines.values(),
        resolved_layers=resolved,
    )

    prior_return_lines = list(
        PosReturnLine.objects.filter(
            sale_line_id__in=sale_lines,
            return_order__status=PosReturn.Status.COMPLETED,
        )
        .exclude(return_order_id=return_order_id)
        .values_list("id", "sale_line_id")
    )
    prior_line_map = dict(prior_return_lines)
    restored = defaultdict(lambda: ZERO)
    if prior_line_map:
        prior_txs = InventoryTransaction.objects.filter(
            src_model="PosReturnLine",
            src_id__in=prior_line_map,
            tx_type=InvTxType.RECEIVE,
        ).order_by("id")
        for tx in prior_txs:
            if not tx.src_line_id or tx.qty_delta <= 0:
                raise ValidationError("历史 POS 退货回补流水关系不完整")
            restored[(prior_line_map[tx.src_id], tx.src_line_id)] += tx.qty_delta

    planned = []
    for return_line in sorted(return_lines, key=lambda value: (value.line_no, value.id)):
        sale_line = sale_lines[return_line.sale_line_id]
        issued_by_detail = defaultdict(lambda: ZERO)
        first_issue_id = {}
        for layer in resolved[sale_line.id]:
            issued_by_detail[layer.inventory_detail_id] += layer.qty
            first_issue_id.setdefault(
                layer.inventory_detail_id,
                layer.issue_tx_id,
            )

        remaining = _q4(return_line.qty)
        detail_ids = sorted(
            issued_by_detail,
            key=lambda detail_id: (first_issue_id[detail_id], detail_id),
        )
        for detail_id in detail_ids:
            if remaining <= 0:
                break
            issued_qty = _q4(issued_by_detail[detail_id])
            already_restored = _q4(restored[(sale_line.id, detail_id)])
            restorable = _q4(issued_qty - already_restored)
            if restorable <= 0:
                continue
            take = min(restorable, remaining)
            planned.append(
                (
                    sale_line.owner_id,
                    sale_line.product_id,
                    detail_id,
                    first_issue_id[detail_id],
                    return_line,
                    take,
                    already_restored,
                )
            )
            restored[(sale_line.id, detail_id)] = _q4(already_restored + take)
            remaining = _q4(remaining - take)

        if remaining > 0:
            _error(
                "items",
                f"{sale_line.product.code} 原扣减库存不足，无法回补 {remaining}。",
            )

    # Partial returns may restore only a subset of the original issue layers.
    assert_inventory_scopes_not_count_locked(
        CountStockKey.from_detail(details[detail_id]) for _, _, detail_id, *_ in planned
    )
    touched = set()
    for owner_id, product_id, detail_id, _issue_id, return_line, qty, previous in sorted(
        planned,
        key=lambda item: (item[0], item[1], item[2], item[3], item[4].id),
    ):
        detail = details[detail_id]
        detail.onhand_qty = _q4(detail.onhand_qty + qty)
        detail.available_qty = _q4(
            detail.onhand_qty - detail.allocated_qty - detail.locked_qty - detail.damaged_qty
        )
        detail.save()
        receipt = InventoryTransaction.objects.create(
            tx_type=InvTxType.RECEIVE,
            owner_id=detail.owner_id,
            product_id=detail.product_id,
            warehouse_id=detail.warehouse_id,
            location_id=detail.location_id,
            subwarehouse_id=detail.subwarehouse_id,
            container_id=detail.container_id,
            zone_type=detail.zone_type,
            batch_no=detail.batch_no or "",
            production_date=detail.production_date,
            expiry_date=detail.expiry_date,
            serial_no=detail.serial_no or "",
            qty_delta=qty,
            src_model="PosReturnLine",
            src_id=return_line.id,
            src_line_id=detail.id,
            src_no=return_no,
            memo="POS_RETURN",
            posted_at=now,
            posting_batch=return_no[:40],
        )
        restore_sale_cost_layers(
            receipt=receipt,
            detail=detail,
            issues=[
                item
                for item in resolved[return_line.sale_line_id]
                if item.inventory_detail_id == detail_id
            ],
            already_returned=previous,
            user=user,
        )
        touched.add((owner_id, product_id))
    _refresh_summaries(touched)


def _receipt_line(line):
    product = line.product
    unit = unit_fields(product)
    return {
        **unit,
        "unit": unit["base_unit"],
        "line_no": line.line_no,
        "owner_id": line.owner_id,
        "owner_name": getattr(line.owner, "name", ""),
        "product_id": product.id,
        "code": product.code,
        "product_code": product.code,
        "sku": product.sku,
        "name": line.frozen_product_name,
        "brand_model": line.frozen_brand_model,
        "display_name": line.product_display_name,
        "product_name": line.frozen_product_name,
        "product_display_name": line.product_display_name,
        "spec": line.frozen_product_spec,
        "qty": str(line.qty),
        "price": str(line.price),
        "amount": str(line.amount),
    }


def _receipt_customer(customer):
    if not customer:
        return None

    full_address = _full_address(customer)
    return {
        "id": customer.id,
        "code": customer.code or "",
        "name": customer.name or "",
        "phone": customer.phone or customer.mobile or "",
        "mobile": customer.mobile or "",
        "address": customer.address or "",
        "full_address": full_address,
        "bank_name": getattr(customer, "bank_name", "") or "",
        "bank_account": getattr(customer, "bank_account", "") or "",
    }


def _full_address(entity):
    address_parts = [
        getattr(entity, "province", "") or "",
        getattr(entity, "city", "") or "",
        getattr(entity, "district", "") or "",
        getattr(entity, "street", "") or "",
        getattr(entity, "address", "") or "",
    ]
    return "".join(part for part in address_parts if part)


def _sum_or_zero(queryset, field="amount"):
    return _money(queryset.aggregate(value=Sum(field))["value"] or ZERO)


def customer_pos_debt_balance(*, customer_id, warehouse_id):
    if not customer_id or not warehouse_id:
        return ZERO.quantize(MONEY)

    credit_sales = _sum_or_zero(
        PosPaymentLine.objects.filter(
            sale__pos_customer_id=customer_id,
            sale__warehouse_id=warehouse_id,
            sale__status=PosSale.Status.COMPLETED,
            method=PosPayment.Method.CREDIT,
            status=PosPayment.Status.PAID,
        )
    )
    credit_refunds = _sum_or_zero(
        PosRefund.objects.filter(
            sale__pos_customer_id=customer_id,
            sale__warehouse_id=warehouse_id,
            return_order__status=PosReturn.Status.COMPLETED,
            method=PosPayment.Method.CREDIT,
            status=PosRefund.Status.REFUNDED,
        )
    )
    repayments = _sum_or_zero(
        PosCustomerRepayment.objects.filter(
            pos_customer_id=customer_id,
            warehouse_id=warehouse_id,
            status=PosCustomerRepayment.Status.COMPLETED,
        )
    )
    return _money(credit_sales - credit_refunds - repayments)


def _sale_credit_amount(sale):
    return _sum_or_zero(
        sale.payment_lines.filter(
            method=PosPayment.Method.CREDIT,
            status=PosPayment.Status.PAID,
        )
    )


def _customer_cumulative_debt(sale):
    if not sale.pos_customer_id:
        return ZERO.quantize(MONEY)
    return customer_pos_debt_balance(
        customer_id=sale.pos_customer_id, warehouse_id=sale.warehouse_id
    )


def _sale_receipt_customer(sale):
    return getattr(sale, "pos_customer", None) or getattr(sale, "selected_customer", None)


def build_receipt(sale):
    payment = getattr(sale, "payment", None)
    credit_amount = _sale_credit_amount(sale)
    payment_lines = [
        {
            "method": line.method,
            "amount": str(line.amount),
            "amount_received": str(line.amount_received),
            "change_amount": str(line.change_amount),
            "reference_no": line.reference_no,
            "status": line.status,
        }
        for line in sale.payment_lines.order_by("id")
    ]
    sale_lines = list(sale.lines.select_related("product__base_uom", "owner").order_by("line_no"))
    quantities = document_quantities(sale_lines)
    orders = [
        link.outbound_order
        for link in sale.sale_orders.select_related("outbound_order", "owner").order_by("owner_id")
    ]
    return {
        "sale_no": sale.sale_no,
        "src_bill_no": sale.src_bill_no,
        "status": sale.status,
        "warehouse_id": sale.warehouse_id,
        "shift": {
            "id": sale.shift_id,
            "shift_no": getattr(sale.shift, "shift_no", "") if sale.shift_id else "",
        },
        "cashier": getattr(sale.cashier, "username", "") if sale.cashier_id else "",
        "customer": _receipt_customer(_sale_receipt_customer(sale)),
        "total_amount": str(sale.total_amount),
        "credit_amount": str(credit_amount),
        "cumulative_debt": str(_customer_cumulative_debt(sale)),
        "payment": {
            "method": payment.method if payment else "",
            "amount_due": str(payment.amount_due) if payment else "0.00",
            "amount_received": str(payment.amount_received) if payment else "0.00",
            "change_amount": str(payment.change_amount) if payment else "0.00",
            "credit_amount": str(credit_amount),
            "reference_no": payment.reference_no if payment else "",
            "status": payment.status if payment else "",
        },
        "payment_lines": payment_lines,
        "lines": [_receipt_line(line) for line in sale_lines],
        "quantities_by_unit": quantities,
        "quantity_text": quantity_text(quantities),
        "orders": [
            {"id": order.id, "order_no": order.order_no, "owner_id": order.owner_id}
            for order in orders
        ],
        "created_at": sale.created_at.isoformat() if sale.created_at else "",
    }


def result_for_sale(sale):
    sale = (
        PosSale.objects.select_related(
            "payment",
            "cashier",
            "warehouse",
            "pos_customer",
            "selected_customer",
            "shift",
        )
        .prefetch_related(
            "lines__product__base_uom",
            "lines__owner",
            "lines__return_lines",
            "payment_lines",
            "sale_orders__outbound_order",
        )
        .get(pk=sale.pk)
    )
    orders = [
        link.outbound_order
        for link in sale.sale_orders.select_related("outbound_order").order_by("owner_id")
    ]
    return {
        "sale": sale,
        "payment": sale.payment,
        "orders": orders,
        "receipt": build_receipt(sale),
    }


def result_for_return(return_order):
    return_order = (
        PosReturn.objects.select_related("sale", "warehouse", "shift", "cashier")
        .prefetch_related("lines__sale_line__product", "lines__product__base_uom", "refunds")
        .get(pk=return_order.pk)
    )
    return {"return": return_order}


@transaction.atomic
def create_customer_repayment(
    *, user, customer_id, amount, method, reference_no="", remark="", idempotency_key=""
):
    warehouse_id = getattr(user, "warehouse_id", None)
    if not warehouse_id:
        raise ValidationError("当前用户未绑定仓库(warehouse)，无法记录客户还款。")

    lock_warehouses_for_inventory_write(warehouse_id)
    customer = (
        PosCustomer.objects.select_for_update()
        .filter(id=customer_id, warehouse_id=warehouse_id, is_active=True)
        .first()
    )
    if not customer:
        _error("customer_id", "客户不存在。")

    request_key = (idempotency_key or "").strip()
    reference_no = (reference_no or "").strip()
    if request_key:
        if len(request_key) > 100:
            _error("idempotency_key", "还款请求标识过长。")
        request_key = "key:" + request_key
    elif reference_no:
        if PosCustomerRepayment.objects.filter(
            warehouse_id=warehouse_id,
            pos_customer=customer,
            reference_no=reference_no,
            idempotency_key__isnull=True,
        ).exists():
            _error("reference_no", "该凭证号已有历史还款，请先核对原记录，不能作为新还款重试。")
        request_key = "reference:" + reference_no
    else:
        _error("idempotency_key", "请更新客户端并提供稳定的还款请求标识。")
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "customer_id": customer.id,
                "cashier_id": user.pk,
                "amount": str(_money(amount)),
                "method": (method or "").strip().upper(),
                "reference_no": reference_no,
                "remark": (remark or "").strip(),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    existing = PosCustomerRepayment.objects.filter(
        warehouse_id=warehouse_id,
        pos_customer=customer,
        idempotency_key=request_key,
    ).first()
    if existing:
        if existing.idempotency_fingerprint != fingerprint:
            _error("idempotency_key", "同一还款请求标识对应的内容不一致。")
        if existing.status != PosCustomerRepayment.Status.COMPLETED:
            _error("idempotency_key", "原还款已经撤销，不能重复提交。")
        audit = PosAuditLog.objects.get(
            action=PosAuditLog.Action.REPAYMENT,
            metadata__repayment_id=existing.pk,
        )
        return {
            "repayment": existing,
            "customer": customer,
            "debt_before": _money(audit.metadata["debt_before"]),
            "debt_after": _money(audit.metadata["debt_after"]),
        }

    shift = current_shift_for_user(user, for_update=True)
    if not shift:
        raise ValidationError("当前收银员没有进行中的 POS 班次，请先开班。")

    method = (method or "").strip().upper()
    valid_methods = {choice.value for choice in PosPayment.Method}
    if method not in valid_methods or method == PosPayment.Method.CREDIT:
        _error("method", "请选择有效的还款方式。")

    amount = _money(amount)
    if amount <= ZERO:
        _error("amount", "还款金额必须大于 0。")

    debt_before = customer_pos_debt_balance(customer_id=customer.id, warehouse_id=warehouse_id)
    if amount > debt_before:
        _error("amount", f"还款金额不能大于累计欠款 {debt_before}。")

    repayment = PosCustomerRepayment.objects.create(
        repayment_no=_make_repayment_no(),
        idempotency_key=request_key,
        idempotency_fingerprint=fingerprint,
        warehouse_id=warehouse_id,
        pos_customer=customer,
        shift=shift,
        cashier=user if user and user.is_authenticated else None,
        method=method,
        amount=amount,
        reference_no=(reference_no or "").strip(),
        remark=(remark or "").strip(),
        created_by=user if user and user.is_authenticated else None,
    )
    debt_after = customer_pos_debt_balance(customer_id=customer.id, warehouse_id=warehouse_id)
    PosAuditLog.objects.create(
        action=PosAuditLog.Action.REPAYMENT,
        shift=shift,
        actor=user if user and user.is_authenticated else None,
        metadata={
            "repayment_id": repayment.id,
            "repayment_no": repayment.repayment_no,
            "customer_id": customer.id,
            "customer_name": customer.name or "",
            "method": method,
            "amount": str(amount),
            "debt_before": str(debt_before),
            "debt_after": str(debt_after),
        },
    )
    return {
        "repayment": repayment,
        "customer": customer,
        "debt_before": debt_before,
        "debt_after": debt_after,
    }


def create_pos_sale(
    *,
    user,
    customer_id=None,
    src_bill_no="",
    remark="",
    items=None,
    payment=None,
    payments=None,
    idempotency_key="",
    stock_zone_type=None,
):
    return run_inventory_write_with_retry(
        lambda: _create_pos_sale_once(
            user=user,
            customer_id=customer_id,
            src_bill_no=src_bill_no,
            remark=remark,
            items=items,
            payment=payment,
            payments=payments,
            idempotency_key=idempotency_key,
            stock_zone_type=stock_zone_type,
        ),
        operation_name="pos.checkout",
    )


@transaction.atomic
@inventory_operation()
def _create_pos_sale_once(
    *,
    user,
    customer_id=None,
    src_bill_no="",
    remark="",
    items=None,
    payment=None,
    payments=None,
    idempotency_key="",
    stock_zone_type=None,
):
    warehouse_id = getattr(user, "warehouse_id", None)
    if not warehouse_id:
        raise ValidationError("当前用户未绑定仓库(warehouse)，无法收银。")
    if not pos_warehouse_allowed(user):
        raise ValidationError("当前用户的 POS 仓库与授权范围不一致。")
    lock_warehouses_for_inventory_write(warehouse_id)
    items = items or []
    if not items:
        _error("items", "购物车不能为空。")

    stock_zone_type = _normalize_stock_zone_type(stock_zone_type)
    fingerprint = _idempotency_fingerprint(
        warehouse_id=warehouse_id,
        customer_id=customer_id,
        src_bill_no=src_bill_no,
        remark=remark,
        items=items,
        payment=payment,
        payments=payments,
        stock_zone_type=stock_zone_type,
    )
    idempotency_key = (idempotency_key or "").strip() or None
    if idempotency_key:
        existing = (
            PosSale.objects.select_for_update().filter(idempotency_key=idempotency_key).first()
        )
        if existing:
            if existing.warehouse_id != warehouse_id or existing.cashier_id != user.pk:
                _error("idempotency_key", "该收银请求标识无法用于当前收银员或仓库。")
            if not existing.idempotency_fingerprint and any(
                item.get("is_gift") or item.get("onsite_price") for item in items
            ):
                _error("idempotency_key", "历史小票没有记录本次定价方式，请按原小票核对。")
            if existing.idempotency_fingerprint and existing.idempotency_fingerprint != fingerprint:
                _error("idempotency_key", "同一幂等键对应的收银内容不一致，请刷新后重试。")
            return result_for_sale(existing)

    # Older sales can replay their original zone fingerprint without allocating stock again.
    zone_types = pos_sale_zone_types(stock_zone_type)
    shift = current_shift_for_user(user, for_update=True)
    if not shift:
        raise ValidationError("当前收银员没有进行中的 POS 班次，请先开班。")

    products = _load_products(items, warehouse_id)
    normalized_items, qty_by_product = _validate_prices_and_shape(items, products)
    _validate_stock(qty_by_product, products, warehouse_id, zone_types=zone_types)

    selected_customer = None
    if customer_id:
        selected_customer = PosCustomer.objects.filter(
            id=customer_id, warehouse_id=warehouse_id, is_active=True
        ).first()
        if not selected_customer:
            _error("customer_id", "客户不存在。")

    total_amount = _money(sum((item["amount"] for item in normalized_items), ZERO))
    payment_lines_data = _normalize_payment_lines(
        payment, payments, total_amount, allow_credit=bool(selected_customer)
    )
    payment_data = _payment_summary_from_lines(payment_lines_data, total_amount)
    sale_no = _make_sale_no()
    receipt_no = (src_bill_no or "").strip() or sale_no

    if PosSale.objects.filter(src_bill_no=receipt_no).exists():
        _error("src_bill_no", "POS 小票号/外部单号已存在。")

    owner_ids = sorted({item["product"].owner_id for item in normalized_items})
    duplicate_owner_ids = [
        owner_id
        for owner_id in owner_ids
        if OutboundOrder.objects.filter(owner_id=owner_id, src_bill_no=receipt_no).exists()
    ]
    if duplicate_owner_ids:
        _error("src_bill_no", "POS 小票号/外部单号已存在。")

    customers_by_owner = {owner_id: _cash_customer(owner_id, user) for owner_id in owner_ids}

    sale = PosSale.objects.create(
        sale_no=sale_no,
        src_bill_no=receipt_no,
        idempotency_key=idempotency_key,
        idempotency_fingerprint=fingerprint if idempotency_key else "",
        warehouse_id=warehouse_id,
        shift=shift,
        cashier=user if user and user.is_authenticated else None,
        pos_customer=selected_customer,
        total_amount=total_amount,
        remark=(remark or "").strip(),
    )

    items_by_owner = defaultdict(list)
    for item in normalized_items:
        items_by_owner[item["product"].owner_id].append(item)

    orders = []
    owner_amounts = {
        owner_id: _money(sum((item["amount"] for item in owner_items), ZERO))
        for owner_id, owner_items in items_by_owner.items()
    }
    for owner_id in owner_ids:
        order = OutboundOrder.objects.create(
            owner_id=owner_id,
            warehouse_id=warehouse_id,
            customer=customers_by_owner[owner_id],
            outbound_type="SALES",
            delivery_method="PICKUP",
            submit_status="SUBMITTED",
            approval_status="WHS_APPROVED",
            src_bill_no=receipt_no,
            memo=_pos_order_memo(remark),
            is_closed=True,
            close_reason=POS_ORDER_CLOSE_REASON,
            pricing_status=PricingStatus.CONFIRMED,
            priced_at=timezone.now(),
            priced_by=user if user and user.is_authenticated else None,
            final_order_amount=owner_amounts[owner_id],
            created_by=user if user and user.is_authenticated else None,
        )
        PosSaleOrder.objects.create(
            sale=sale,
            owner_id=owner_id,
            outbound_order=order,
            amount=owner_amounts[owner_id],
        )
        orders.append(order)

    order_by_owner = {order.owner_id: order for order in orders}
    line_no = 10
    now = inventory_now()
    line_bindings = []
    for item in normalized_items:
        product = item["product"]
        order = order_by_owner[product.owner_id]
        order_line = OutboundOrderLine.objects.create(
            order=order,
            product=product,
            base_qty=item["qty"],
            base_price=item["price"],
            final_line_amount=item["amount"],
        )
        sale_line = PosSaleLine.objects.create(
            sale=sale,
            owner_id=product.owner_id,
            product=product,
            outbound_order_line=order_line,
            line_no=line_no,
            qty=item["qty"],
            price=item["price"],
            amount=item["amount"],
        )
        line_bindings.append(
            {
                "sale_line": sale_line,
                "order_line": order_line,
                "order": order,
            }
        )
        line_no += 10

    _create_pos_pick_tasks_and_post(
        sale=sale,
        orders=orders,
        line_bindings=line_bindings,
        warehouse_id=warehouse_id,
        zone_types=zone_types,
        user=user,
        now=now,
    )

    PosPayment.objects.create(sale=sale, **payment_data)
    for line_data in payment_lines_data:
        PosPaymentLine.objects.create(sale=sale, **line_data)
    _audit(
        action=PosAuditLog.Action.CHECKOUT,
        user=user,
        sale=sale,
        shift=shift,
        metadata={
            "total_amount": str(total_amount),
            "payment_count": len(payment_lines_data),
            "line_count": len(normalized_items),
            "line_pricing": [
                {
                    "line_no": binding["sale_line"].line_no,
                    "product_id": item["product"].pk,
                    "catalog_price": (
                        str(item["product"].price) if item["product"].price is not None else None
                    ),
                    "price": str(item["price"]),
                    "amount": str(item["amount"]),
                    "is_gift": item["is_gift"],
                    "price_source": item["price_source"],
                    "amount_entered": item["amount_entered"],
                }
                for binding, item in zip(line_bindings, normalized_items, strict=True)
            ],
        },
    )
    return result_for_sale(sale)


def create_pos_return(
    *,
    user,
    sale_id,
    lines,
    refunds,
    reason="",
    idempotency_key="",
):
    return run_inventory_write_with_retry(
        lambda: _create_pos_return_once(
            user=user,
            sale_id=sale_id,
            lines=lines,
            refunds=refunds,
            reason=reason,
            idempotency_key=idempotency_key,
        ),
        operation_name="pos.return",
    )


@transaction.atomic
@inventory_operation()
def _create_pos_return_once(
    *,
    user,
    sale_id,
    lines,
    refunds,
    reason="",
    idempotency_key="",
):
    warehouse_id = getattr(user, "warehouse_id", None)
    if not warehouse_id:
        raise ValidationError("当前用户未绑定仓库(warehouse)，无法退货。")
    lock_warehouses_for_inventory_write(warehouse_id)
    reason = (reason or "").strip()
    if not reason:
        _error("reason", "POS 退货必须填写原因。")
    lines = lines or []
    if not lines:
        _error("items", "退货明细不能为空。")

    fingerprint = _return_fingerprint(
        sale_id=sale_id, reason=reason, lines=lines, refunds=refunds or []
    )
    idempotency_key = (idempotency_key or "").strip() or None
    if idempotency_key:
        existing = (
            PosReturn.objects.select_for_update().filter(idempotency_key=idempotency_key).first()
        )
        if existing:
            if (
                existing.warehouse_id != warehouse_id
                or existing.cashier_id != user.pk
                or existing.sale_id != int(sale_id)
            ):
                _error("idempotency_key", "该退货请求标识与当前收银员、仓库或销售单不符。")
            original_fingerprint = existing.idempotency_fingerprint or _return_fingerprint(
                sale_id=existing.sale_id,
                reason=existing.reason,
                lines=existing.lines.order_by("line_no").values("sale_line_id", "qty"),
                refunds=existing.refunds.order_by("pk").values(
                    "method", "amount", "reference_no", "status"
                ),
            )
            if original_fingerprint != fingerprint:
                _error("idempotency_key", "同一幂等键对应的退货内容不一致，请刷新后重试。")
            return result_for_return(existing)

    shift = current_shift_for_user(user, for_update=True)
    if not shift:
        raise ValidationError("当前收银员没有进行中的 POS 班次，请先开班。")

    sale = PosSale.objects.select_for_update().filter(pk=sale_id, warehouse_id=warehouse_id).first()
    if not sale:
        raise ValidationError("POS 销售单不存在或无权退货。")
    if sale.status != PosSale.Status.COMPLETED:
        raise ValidationError("只有已完成的 POS 销售单可以退货。")

    sale_lines = {
        line.id: line
        for line in sale.lines.select_related(
            "sale", "product", "owner", "outbound_order_line__order"
        ).select_for_update()
    }
    requested_ids = [int(item["sale_line_id"]) for item in lines]
    missing = [line_id for line_id in requested_ids if line_id not in sale_lines]
    if missing:
        _error("items", f"退货明细不存在或不属于该销售单：{missing}")

    returned_totals = _returned_totals_by_sale_line(requested_ids)
    normalized_lines = []
    qty_by_line = defaultdict(lambda: ZERO)
    amount_by_line = defaultdict(lambda: ZERO)
    for raw in lines:
        sale_line = sale_lines[int(raw["sale_line_id"])]
        if sale_line.product.serial_control and _decimal(raw["qty"]) % 1:
            _error("items", f"{sale_line.product.code} 序列号商品必须按整件退货。")
        qty = _q3(raw["qty"])
        if qty <= 0:
            _error("items", "退货数量必须大于 0。")
        returned = returned_totals.get(sale_line.id, {"qty": ZERO, "amount": ZERO})
        prior_requested_qty = qty_by_line[sale_line.id]
        prior_requested_amount = amount_by_line[sale_line.id]
        qty_by_line[sale_line.id] += qty
        available = _q3(sale_line.qty - returned["qty"])
        if qty_by_line[sale_line.id] > available:
            _error(
                "items",
                f"{sale_line.product.code} 可退数量不足，可退 {available}，本次退 {qty_by_line[sale_line.id]}。",
            )
        amount = _allocated_return_amount(
            sale_qty=sale_line.qty,
            sale_amount=sale_line.amount,
            returned_qty=returned["qty"] + prior_requested_qty,
            returned_amount=returned["amount"] + prior_requested_amount,
            return_qty=qty,
        )
        amount_by_line[sale_line.id] += amount
        normalized_lines.append(
            {
                "sale_line": sale_line,
                "qty": qty,
                "price": sale_line.price,
                "amount": amount,
            }
        )

    total_amount = _money(sum((line["amount"] for line in normalized_lines), ZERO))
    refund_lines = _normalize_refunds(refunds, total_amount)
    credit_refund = sum(
        (line["amount"] for line in refund_lines if line["method"] == PosPayment.Method.CREDIT),
        ZERO,
    )
    if credit_refund and sale.pos_customer_id:
        PosCustomer.objects.select_for_update().get(pk=sale.pos_customer_id)
        if credit_refund > customer_pos_debt_balance(
            customer_id=sale.pos_customer_id,
            warehouse_id=warehouse_id,
        ):
            _error("refunds", "赊销退款不能超过未还欠款，已还部分请使用实际退款方式。")
    now = inventory_now()
    return_order = PosReturn.objects.create(
        return_no=_make_return_no(now),
        sale=sale,
        warehouse_id=warehouse_id,
        shift=shift,
        cashier=user if user and user.is_authenticated else None,
        total_amount=total_amount,
        reason=reason,
        idempotency_key=idempotency_key,
        idempotency_fingerprint=fingerprint if idempotency_key else "",
    )
    line_no = 10
    created_return_lines = []
    for line in normalized_lines:
        sale_line = line["sale_line"]
        return_line = PosReturnLine.objects.create(
            return_order=return_order,
            sale_line=sale_line,
            owner_id=sale_line.owner_id,
            product_id=sale_line.product_id,
            line_no=line_no,
            qty=line["qty"],
            price=line["price"],
            amount=line["amount"],
        )
        created_return_lines.append(return_line)
        line_no += 10

    _restore_stock_for_return_lines(
        created_return_lines,
        return_order.return_no,
        now,
        user,
    )

    for refund in refund_lines:
        processed_at = now if refund["status"] == PosRefund.Status.REFUNDED else None
        PosRefund.objects.create(
            return_order=return_order,
            sale=sale,
            shift=shift,
            method=refund["method"],
            amount=refund["amount"],
            reference_no=refund["reference_no"],
            status=refund["status"],
            processed_by=user if user and user.is_authenticated else None,
            processed_at=processed_at,
        )

    _audit(
        action=PosAuditLog.Action.RETURN,
        user=user,
        sale=sale,
        return_order=return_order,
        shift=shift,
        reason=reason,
        metadata={
            "total_amount": str(total_amount),
            "line_count": len(normalized_lines),
            "refund_count": len(refund_lines),
        },
    )
    _audit(
        action=PosAuditLog.Action.REFUND,
        user=user,
        sale=sale,
        return_order=return_order,
        shift=shift,
        reason=reason,
        metadata={"refund_amount": str(total_amount)},
    )
    return result_for_return(return_order)


def void_pos_sale(*, sale_id, user, reason=""):
    warehouse_id = PosSale.objects.filter(pk=sale_id).values_list("warehouse_id", flat=True).get()
    return run_inventory_write_with_retry(
        lambda: _void_pos_sale_once(
            sale_id=sale_id,
            warehouse_id=warehouse_id,
            user=user,
            reason=reason,
        ),
        operation_name="pos.void",
    )


@transaction.atomic
def _void_pos_sale_once(*, sale_id, warehouse_id, user, reason=""):
    lock_warehouses_for_inventory_write(warehouse_id)
    sale = PosSale.objects.select_for_update().get(pk=sale_id, warehouse_id=warehouse_id)
    if sale.status == PosSale.Status.VOIDED:
        raise ValidationError("POS 销售单已撤销。")
    if (
        sale.shift_id
        and PosShift.objects.filter(pk=sale.shift_id, status=PosShift.Status.CLOSED).exists()
    ):
        raise ValidationError("该 POS 销售单所属班次已交班，不能作废。")
    if PosReturn.objects.filter(sale=sale, status=PosReturn.Status.COMPLETED).exists():
        raise ValidationError("该 POS 销售单已有退货记录，不能作废。")
    if not (reason or "").strip():
        _error("reason", "POS 作废必须填写原因。")

    if sale.pos_customer_id and _sale_credit_amount(sale) > ZERO:
        # Repayments are customer-level: there is no sale-level allocation yet.
        # Fail closed rather than guessing which sale the received cash settled.
        PosCustomer.objects.select_for_update().get(pk=sale.pos_customer_id)
        if PosCustomerRepayment.objects.filter(
            pos_customer_id=sale.pos_customer_id,
            warehouse_id=warehouse_id,
            status=PosCustomerRepayment.Status.COMPLETED,
        ).exists():
            raise ValidationError("该客户已有赊销还款，不能直接作废；请先完成关联退款或冲销。")

    _restore_stock_from_sale(sale, user, reason)
    payment = PosPayment.objects.select_for_update().get(sale=sale)
    payment.status = PosPayment.Status.VOIDED
    payment.save(update_fields=["status", "updated_at"])
    PosPaymentLine.objects.select_for_update().filter(sale=sale).update(
        status=PosPayment.Status.VOIDED,
        updated_at=timezone.now(),
    )

    for link in sale.sale_orders.select_related("outbound_order").select_for_update():
        order = link.outbound_order
        order.approval_status = "CANCELLED"
        order.is_closed = False
        order.close_reason = ""
        order.memo = ((order.memo or "") + " POS撤销").strip()[:100]
        order.save(
            update_fields=[
                "approval_status",
                "is_closed",
                "close_reason",
                "memo",
                "updated_at",
            ]
        )

    sale.status = PosSale.Status.VOIDED
    sale.voided_at = timezone.now()
    sale.voided_by = user if user and user.is_authenticated else None
    sale.void_reason = (reason or "").strip()
    sale.save(update_fields=["status", "voided_at", "voided_by", "void_reason", "updated_at"])
    _audit(
        action=PosAuditLog.Action.VOID,
        user=user,
        sale=sale,
        shift=sale.shift,
        reason=reason,
        metadata={"total_amount": str(sale.total_amount)},
    )
    return result_for_sale(sale)
