"""Round original lines once, using the sales channel's agreed price convention."""

from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal


def line_amount(quantity, price, *, sale_mini=False):
    return (Decimal(str(quantity or 0)) * Decimal(str(price or 0))).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP if sale_mini else ROUND_HALF_EVEN,
    )


def order_amount(lines, *, confirmed=False):
    return sum(
        (
            line.final_line_amount if confirmed else line_amount(line.base_qty, line.base_price)
            for line in lines
            if not line.is_deleted and line.is_priced
        ),
        Decimal("0.00"),
    )


def pricing_summary(lines, *, confirmed=False):
    """Report the subtotal separately from the completeness of pricing."""
    lines = [line for line in lines if not line.is_deleted]
    unpriced = sum(not line.is_priced for line in lines)
    return {
        "amount_status": (
            "UNPRICED" if lines and unpriced == len(lines) else "PARTIAL" if unpriced else "PRICED"
        ),
        "priced_amount": order_amount(lines, confirmed=confirmed),
        "unpriced_line_count": unpriced,
    }
