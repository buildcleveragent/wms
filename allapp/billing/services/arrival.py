"""Billing evidence for approved batch receipts that have no scanner log."""

from decimal import Decimal

from allapp.billing.enums import ChargeType
from allapp.inbound.models import InboundReceipt
from allapp.inventory.models import InventoryTransaction


def _receipt_quantities(rows, movements):
    posted = {}
    for row in rows.values():
        tx = movements.pop((row.task_line_id, "RECEIVE"), None)
        if (
            not tx
            or tx.pk != row.inventory_transaction_id
            or tx.product_id != row.product_id
            or tx.location_id != row.location_id
        ):
            raise ValueError("收货流水与验收明细的关联、商品或库位不一致。")
        posted[row.pk] = tx.qty_delta
    return posted


def _putaway_quantities(task, rows, movements):
    # Good and damaged quantities can use different lines. Verify both legs of
    # each move, then add the incoming leg only, grouped by receipt line.
    posted = {}
    for line in task.lines.exclude(status="CANCELLED"):
        row = rows.get(line.src_id)
        incoming = movements.pop((line.pk, "MOVE_IN"), None)
        outgoing = movements.pop((line.pk, "MOVE_OUT"), None)
        if (
            not row
            or line.src_model != "inbound.InboundReceiptLine"
            or not incoming
            or not outgoing
            or not incoming.pair_id
            or incoming.pair_id != outgoing.pair_id
            or line.qty_done <= 0
            or incoming.qty_delta != line.qty_done
            or outgoing.qty_delta != -line.qty_done
            or incoming.location_id != line.to_location_id
            or not outgoing.location_id == line.from_location_id == row.location_id
            or not incoming.product_id == outgoing.product_id == line.product_id == row.product_id
        ):
            raise ValueError("上架任务行与移入、移出流水不一致。")
        posted[row.pk] = posted.get(row.pk, 0) + incoming.qty_delta
    return posted


def posted_arrival_quantity(task, journal) -> Decimal | None:
    """Return one verified quantity per batch operation, or None for legacy tasks."""
    if task.task_type not in (ChargeType.RECEIVE, ChargeType.PUTAWAY):
        return None
    receiving = task.task_type == ChargeType.RECEIVE
    link = {"task_id": task.pk} if receiving else {"putaway_task_id": task.pk}
    receipt = InboundReceipt.objects.filter(**link).exclude(stage="LEGACY").first()
    if receipt is None:
        return None
    expected = (
        ("inbound", "InboundOrder", str(receipt.order_id))
        if receiving
        else ("tasking", "WmsTask", str(receipt.task_id))
    )
    if (
        receipt.stage != "POSTED"
        or (task.source_app, task.source_model, task.source_pk) != expected
        or (receipt.owner_id, receipt.warehouse_id) != (task.owner_id, task.warehouse_id)
        or not task.posted_at
        or task.posting_status != "POSTED"
        or task.status != "COMPLETED"
        or task.review_status != "APPROVED"
        or (journal.src_model, journal.src_id, journal.tx_type, journal.status)
        != ("WmsTask", task.pk, "POST", "POSTED")
    ):
        raise ValueError("分批入库任务、已审核批次与过账凭证不一致。")

    # Receipt qty_done includes rejects. Only accepted goods can incur a charge.
    rows = {
        row.pk: row
        for row in receipt.lines.filter(is_deleted=False)
        if row.qty_ok + row.qty_damage > 0
    }
    movements = {}
    for tx in InventoryTransaction.objects.filter(
        src_model="WmsTask", src_id=task.pk, is_deleted=False
    ):
        if (tx.owner_id, tx.warehouse_id, tx.posted_at) != (
            task.owner_id,
            task.warehouse_id,
            task.posted_at,
        ):
            raise ValueError("库存流水的货主、仓库或过账时间与任务不一致。")
        movements[tx.src_line_id, tx.tx_type] = tx
    posted = (
        _receipt_quantities(rows, movements)
        if receiving
        else _putaway_quantities(task, rows, movements)
    )
    accepted = {row.pk: row.qty_ok + row.qty_damage for row in rows.values()}
    if movements or not posted or posted != accepted:
        raise ValueError("分批入库实际过账数量与验收明细不一致。")
    return sum(posted.values(), Decimal("0"))
