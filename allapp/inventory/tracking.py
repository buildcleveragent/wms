"""Tracking checks shared by inventory writes, sale eligibility and reconciliation."""

from django.db.models import Q

SERIAL_QUANTITY_FIELDS = (
    "onhand_qty",
    "allocated_qty",
    "locked_qty",
    "damaged_qty",
    "available_qty",
)
WHOLE_SERIAL_BALANCES = Q(**{f"{field}__in": (0, 1) for field in SERIAL_QUANTITY_FIELDS})


def missing_required_batch(row):
    """Collection is a product preference. Only an owner's mandate makes a gap an error."""
    return row.owner.require_batch_traceability and not (row.batch_no or "").strip()


def expiry_tracking_problems(row):
    """Report incomplete required dates and invalid pairs, even on optional date fields."""
    problems = []
    if row.product.requires_expiry_dates:
        if not row.expiry_date:
            problems.append("missing_expiry_date")
        if row.product.expiry_basis == "MFG" and not row.production_date:
            problems.append("missing_production_date")
    if row.production_date and row.expiry_date and row.expiry_date < row.production_date:
        problems.append("expiry_before_production_date")
    return problems
