from __future__ import annotations

import csv
import datetime
from collections import OrderedDict
from typing import Iterable

from django.core.exceptions import ValidationError
from django.db import transaction

from allapp.inventory.locking import lock_warehouses_for_inventory_write
from allapp.inventory.models import InventoryDetail, InventoryLayerPosition, InventoryTransaction
from allapp.inventory.tracking import expiry_tracking_problems, missing_required_batch
from allapp.tasking.counting import CountStockKey, assert_inventory_scopes_not_count_locked

TRACKING_REPAIR_COLUMNS = [
    "source",
    "id",
    "owner_id",
    "owner_code",
    "owner_name",
    "warehouse_id",
    "warehouse_code",
    "product_id",
    "product_code",
    "product_name",
    "location_id",
    "location_code",
    "current_batch_no",
    "current_production_date",
    "current_expiry_date",
    "current_serial_no",
    "problems",
    "new_batch_no",
    "new_production_date",
    "new_expiry_date",
    "new_serial_no",
    "note",
]

REPLY_TRACKING_FIELDS = (
    "current_batch_no",
    "current_production_date",
    "current_expiry_date",
    "current_serial_no",
)

BUSINESS_REPLY_COLUMNS = [
    "owner_code",
    "owner_name",
    "product_code",
    "product_name",
    "warehouse_code",
    "location_code",
    *REPLY_TRACKING_FIELDS,
    "inventory_detail_ids",
    "inventory_transaction_ids",
    "need_batch_no",
    "need_production_date",
    "need_expiry_date",
    "business_confirmed_batch_no",
    "business_confirmed_production_date",
    "business_confirmed_expiry_date",
    "evidence_source",
    "confirmed_by",
    "confirmed_at",
    "remarks",
]

BUSINESS_REPLY_KEY_FIELDS = (
    "owner_code",
    "product_code",
    "warehouse_code",
    "location_code",
)


def _date_text(value):
    return value.isoformat() if value else ""


def _csv_text(value):
    return "" if value is None else str(value).strip()


def _build_issue_row(*, source: str, obj, problems: Iterable[str]):
    return {
        "source": source,
        "id": obj.id,
        "owner_id": obj.owner_id,
        "owner_code": getattr(obj.owner, "code", ""),
        "owner_name": getattr(obj.owner, "name", ""),
        "warehouse_id": obj.warehouse_id,
        "warehouse_code": getattr(obj.warehouse, "code", ""),
        "product_id": obj.product_id,
        "product_code": getattr(obj.product, "code", ""),
        "product_name": getattr(obj.product, "name", ""),
        "location_id": obj.location_id,
        "location_code": getattr(obj.location, "code", ""),
        "current_batch_no": obj.batch_no or "",
        "current_production_date": _date_text(getattr(obj, "production_date", None)),
        "current_expiry_date": _date_text(getattr(obj, "expiry_date", None)),
        "current_serial_no": getattr(obj, "serial_no", "") or "",
        "problems": ",".join(problems),
        "new_batch_no": "",
        "new_production_date": "",
        "new_expiry_date": "",
        "new_serial_no": "",
        "note": "",
    }


def collect_inventory_tracking_gap_rows(
    *, owner_id=None, warehouse_id=None, preview_batch_requirement=False
):
    """Export blocking tracking gaps, optionally previewing a stricter owner policy."""
    rows = []

    detail_queryset = InventoryDetail.objects.filter(is_active=True).select_related(
        "owner",
        "warehouse",
        "product",
        "location",
    )
    tx_queryset = InventoryTransaction.objects.filter(
        is_active=True,
        posted_at__isnull=False,
    ).select_related(
        "owner",
        "warehouse",
        "product",
        "location",
    )
    if owner_id:
        detail_queryset = detail_queryset.filter(owner_id=owner_id)
        tx_queryset = tx_queryset.filter(owner_id=owner_id)
    if warehouse_id:
        detail_queryset = detail_queryset.filter(warehouse_id=warehouse_id)
        tx_queryset = tx_queryset.filter(warehouse_id=warehouse_id)

    for source, queryset in (("detail", detail_queryset), ("transaction", tx_queryset)):
        for obj in queryset.order_by("owner_id", "product_id", "location_id", "id").iterator():
            problems = ["missing_batch_no"] if missing_required_batch(obj) else []
            if preview_batch_requirement and not problems and not (obj.batch_no or "").strip():
                problems.append("optional_batch_no_missing")
            problems.extend(expiry_tracking_problems(obj))
            if obj.product.serial_control and not (obj.serial_no or "").strip():
                problems.append("missing_serial_no")
            if problems:
                rows.append(_build_issue_row(source=source, obj=obj, problems=problems))

    return rows


def export_inventory_tracking_gap_rows(rows, output_file):
    with open(output_file, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=TRACKING_REPAIR_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def _read_csv_rows(csv_file):
    with open(csv_file, "r", newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def _write_csv_rows(output_file, fieldnames, rows):
    with open(output_file, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _reply_group_key(row):
    fields = BUSINESS_REPLY_KEY_FIELDS + REPLY_TRACKING_FIELDS
    return tuple(_csv_text(row.get(field_name)) for field_name in fields)


def _reply_members(row):
    # Keep detail and ledger IDs separate even when they happen to be the same number.
    return tuple(
        tuple(sorted(part.strip() for part in _csv_text(row.get(field)).split(",") if part.strip()))
        for field in ("inventory_detail_ids", "inventory_transaction_ids")
    )


def _collect_problem_flags(problem_text):
    flags = {
        "need_batch_no": False,
        "need_production_date": False,
        "need_expiry_date": False,
    }
    problems = {part.strip() for part in _csv_text(problem_text).split(",") if part.strip()}
    if problems & {"missing_batch_no", "optional_batch_no_missing"}:
        flags["need_batch_no"] = True
    if problems & {"missing_production_date", "expiry_before_production_date"}:
        flags["need_production_date"] = True
    if problems & {"missing_expiry_date", "expiry_before_production_date"}:
        flags["need_expiry_date"] = True
    return flags


def build_inventory_tracking_business_reply_rows(template_rows):
    grouped_rows = OrderedDict()

    for row in template_rows:
        key = _reply_group_key(row)
        if not any(key[: len(BUSINESS_REPLY_KEY_FIELDS)]):
            raise ValidationError("Template row is missing business reply grouping fields.")

        bucket = grouped_rows.setdefault(
            key,
            {
                "owner_code": _csv_text(row.get("owner_code")),
                "owner_name": _csv_text(row.get("owner_name")),
                "product_code": _csv_text(row.get("product_code")),
                "product_name": _csv_text(row.get("product_name")),
                "warehouse_code": _csv_text(row.get("warehouse_code")),
                "location_code": _csv_text(row.get("location_code")),
                **{field: _csv_text(row.get(field)) for field in REPLY_TRACKING_FIELDS},
                "inventory_detail_ids": [],
                "inventory_transaction_ids": [],
                "need_batch_no": "N",
                "need_production_date": "N",
                "need_expiry_date": "N",
                "business_confirmed_batch_no": "",
                "business_confirmed_production_date": "",
                "business_confirmed_expiry_date": "",
                "evidence_source": "",
                "confirmed_by": "",
                "confirmed_at": "",
                "remarks": "",
            },
        )

        if _csv_text(row.get("source")).lower() == "detail":
            bucket["inventory_detail_ids"].append(_csv_text(row.get("id")))
        elif _csv_text(row.get("source")).lower() == "transaction":
            bucket["inventory_transaction_ids"].append(_csv_text(row.get("id")))
        else:
            raise ValidationError(f"Unsupported template source: {row.get('source')!r}")

        flags = _collect_problem_flags(row.get("problems"))
        if flags["need_batch_no"]:
            bucket["need_batch_no"] = "Y"
        if flags["need_production_date"]:
            bucket["need_production_date"] = "Y"
        if flags["need_expiry_date"]:
            bucket["need_expiry_date"] = "Y"

    reply_rows = []
    for bucket in grouped_rows.values():
        bucket["inventory_detail_ids"] = ",".join(filter(None, bucket["inventory_detail_ids"]))
        bucket["inventory_transaction_ids"] = ",".join(
            filter(None, bucket["inventory_transaction_ids"])
        )
        reply_rows.append(bucket)
    return reply_rows


def export_inventory_tracking_business_reply_sheet(template_csv, output_file):
    template_rows = _read_csv_rows(template_csv)
    reply_rows = build_inventory_tracking_business_reply_rows(template_rows)
    _write_csv_rows(output_file, BUSINESS_REPLY_COLUMNS, reply_rows)
    return {
        "template_rows": len(template_rows),
        "reply_rows": len(reply_rows),
    }


def _parse_optional_date(raw_value: str):
    raw_value = (raw_value or "").strip()
    if not raw_value:
        return None
    try:
        return datetime.date.fromisoformat(raw_value)
    except ValueError as exc:
        raise ValidationError(f"Invalid date value: {raw_value}") from exc


def _snapshot_tracking_values(obj):
    return {
        "current_batch_no": (obj.batch_no or "").strip(),
        "current_production_date": _date_text(getattr(obj, "production_date", None)),
        "current_expiry_date": _date_text(getattr(obj, "expiry_date", None)),
        "current_serial_no": (getattr(obj, "serial_no", "") or "").strip(),
    }


def _validate_row_matches_current_tracking_state(row, obj):
    errors = {}
    current_values = _snapshot_tracking_values(obj)
    for field in ("owner_id", "warehouse_id", "location_id", "product_id"):
        current_values[field] = str(getattr(obj, field) or "")
    for field_name, current_value in current_values.items():
        csv_value = (row.get(field_name) or "").strip()
        if csv_value != current_value:
            errors[field_name] = (
                "CSV current value does not match database; "
                "regenerate the template before applying repairs."
            )
    if errors:
        raise ValidationError(errors)


def _validate_required_repair_values(row, obj):
    product = obj.product
    errors = {}
    new_batch_no = (row.get("new_batch_no") or "").strip()
    new_production_date = (row.get("new_production_date") or "").strip()
    new_expiry_date = (row.get("new_expiry_date") or "").strip()
    new_serial_no = (row.get("new_serial_no") or "").strip()

    if missing_required_batch(obj) and not new_batch_no:
        errors["new_batch_no"] = "The owner requires a verified batch number."
    if product.requires_expiry_dates:
        if not getattr(obj, "expiry_date", None) and not new_expiry_date:
            errors["new_expiry_date"] = "Expiry-controlled inventory rows require new_expiry_date."
        if (
            getattr(product, "expiry_basis", None) == "MFG"
            and not getattr(obj, "production_date", None)
            and not new_production_date
        ):
            errors["new_production_date"] = (
                "MFG-based expiry-controlled inventory rows require new_production_date."
            )
    if (
        getattr(product, "serial_control", False)
        and not (obj.serial_no or "").strip()
        and not new_serial_no
    ):
        errors["new_serial_no"] = "Serial-controlled inventory rows require new_serial_no."

    if errors:
        raise ValidationError(errors)


def _fifo_dimensions(detail):
    # A cost layer does not have a production date.
    return {field: getattr(detail, field) for field in ("batch_no", "serial_no", "expiry_date")}


def _collect_fifo_repairs(detail, original, pending, covered):
    """Only follow open positions that can be attributed to this exact stock."""
    proposed = _fifo_dimensions(detail)
    if original == proposed or not detail.onhand_qty:
        return
    scope = dict(
        owner_id=detail.owner_id, warehouse_id=detail.warehouse_id, product_id=detail.product_id
    )
    place = dict(location_id=detail.location_id, container_id=detail.container_id)
    positions = list(
        InventoryLayerPosition.objects.select_for_update()
        .select_related("layer")
        .filter(
            **place,
            **{f"layer__{key}": value for key, value in {**scope, **original}.items()},
            remaining_qty__gt=0,
        )
        .order_by("pk")
    )
    if not positions:
        return
    if (
        sum(p.remaining_qty for p in positions) != detail.onhand_qty
        or InventoryDetail.objects.filter(
            **scope, **place, **original, is_active=True, onhand_qty__gt=0
        )
        .exclude(pk=detail.pk)
        .exists()
    ):
        raise ValidationError("库存与 FIFO 成本层无法唯一对应，请先核对数量、生产日期和有效期。")
    for position in positions:
        layer, values = pending.setdefault(position.layer_id, (position.layer, proposed))
        if values != proposed or (layer.lot_id and layer.lot_id != detail.lot_id):
            raise ValidationError("同一 FIFO 成本层的追溯信息冲突，请先核对原始入库记录。")
        covered.add(position.pk)


def _apply_fifo_repairs(pending, covered):
    if not pending:
        return
    if (
        InventoryLayerPosition.objects.select_for_update()
        .filter(layer_id__in=pending, remaining_qty__gt=0)
        .exclude(pk__in=covered)
        .exists()
    ):
        raise ValidationError("FIFO 成本层在其他库位或容器仍有库存，请核实后一起补录。")
    for layer, values in pending.values():
        for field, value in values.items():
            setattr(layer, field, value)
        layer.full_clean()
        layer.save(update_fields=list(values))


def apply_inventory_tracking_repairs_from_csv(csv_file):
    summary = {
        "rows": 0,
        "updated": 0,
        "skipped": 0,
    }

    rows = _read_csv_rows(csv_file)
    if not rows:
        return summary
    try:
        warehouses = {int(row["warehouse_id"]) for row in rows}
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError({"warehouse_id": "Use the warehouse ID from the export."}) from exc
    models = {"detail": InventoryDetail, "transaction": InventoryTransaction}
    fifo_repairs = {}
    covered_positions = set()
    with transaction.atomic():
        lock_warehouses_for_inventory_write(warehouses)
        for row in rows:
            summary["rows"] += 1
            source = _csv_text(row.get("source")).lower()
            if source not in models:
                raise ValidationError(f"Unsupported source: {source!r}")
            try:
                object_id = int(_csv_text(row.get("id")))
            except ValueError as exc:
                raise ValidationError({"id": "Row id must be an integer."}) from exc
            obj = (
                models[source]
                .objects.select_for_update()
                .select_related("owner", "product")
                .filter(pk=object_id, warehouse_id=int(row["warehouse_id"]))
                .first()
            )
            if obj is None:
                raise ValidationError(
                    "Inventory row or warehouse has changed. Regenerate the template."
                )
            _validate_row_matches_current_tracking_state(row, obj)
            changes = {
                field: _csv_text(row.get(f"new_{field}"))
                for field in ("batch_no", "production_date", "expiry_date", "serial_no")
            }
            if not any(changes.values()):
                summary["skipped"] += 1
                continue
            _validate_required_repair_values(row, obj)
            original = CountStockKey.from_detail(obj)
            old_dimensions = _fifo_dimensions(obj)
            for field, value in changes.items():
                if value:
                    setattr(
                        obj,
                        field,
                        _parse_optional_date(value) if field.endswith("_date") else value,
                    )
            if "expiry_before_production_date" in expiry_tracking_problems(obj):
                raise ValidationError({"new_expiry_date": "有效期不得早于生产日期。"})
            assert_inventory_scopes_not_count_locked([original, CountStockKey.from_detail(obj)])
            obj.save()
            if source == "detail":
                _collect_fifo_repairs(obj, old_dimensions, fifo_repairs, covered_positions)
            summary["updated"] += 1
        _apply_fifo_repairs(fifo_repairs, covered_positions)

    return summary


def _validate_business_reply_columns(reply_rows):
    if not reply_rows:
        return
    missing_columns = [
        field_name
        for field_name in BUSINESS_REPLY_COLUMNS
        if field_name not in reply_rows[0] and field_name not in REPLY_TRACKING_FIELDS
    ]
    if missing_columns:
        raise ValidationError(
            {
                "__all__": (
                    "Business reply CSV is missing required columns: " + ", ".join(missing_columns)
                )
            }
        )


def _load_business_reply_map(reply_csv, template_rows):
    reply_rows = _read_csv_rows(reply_csv)
    _validate_business_reply_columns(reply_rows)

    # Legacy replies lack the snapshot columns. Accept only the exact set of
    # rows in a single current group, never a combined reply for different lots.
    expected = {
        _reply_members(row): row
        for row in build_inventory_tracking_business_reply_rows(template_rows)
    }
    reply_map = OrderedDict()
    for index, row in enumerate(reply_rows, start=2):
        if not any(_csv_text(value) for value in row.values()):
            continue
        group = expected.get(_reply_members(row))
        if group is None or any(
            _csv_text(row.get(field)) != group[field]
            for field in BUSINESS_REPLY_KEY_FIELDS + REPLY_TRACKING_FIELDS
            if field in row
        ):
            raise ValidationError(
                f"业务回复第 {index} 行的记录编号或追溯信息与模板不一致。"
                "请重新导出，按实物批次、日期和序列号分别确认。"
            )
        key = _reply_group_key(group)
        if key in reply_map:
            raise ValidationError(
                {
                    "__all__": (
                        "Business reply CSV contains duplicate group rows for "
                        f"owner={key[0]!r}, product={key[1]!r}, "
                        f"warehouse={key[2]!r}, location={key[3]!r}."
                    )
                }
            )
        reply_map[key] = row
    return reply_map


def _build_business_reply_note(reply_row):
    parts = []
    evidence_source = _csv_text(reply_row.get("evidence_source"))
    confirmed_by = _csv_text(reply_row.get("confirmed_by"))
    confirmed_at = _csv_text(reply_row.get("confirmed_at"))
    remarks = _csv_text(reply_row.get("remarks"))
    if evidence_source:
        parts.append(f"evidence={evidence_source}")
    if confirmed_by:
        parts.append(f"confirmed_by={confirmed_by}")
    if confirmed_at:
        parts.append(f"confirmed_at={confirmed_at}")
    if remarks:
        parts.append(f"remarks={remarks}")
    return "; ".join(parts)


def merge_inventory_tracking_business_reply_into_template(template_csv, reply_csv, output_file):
    template_rows = _read_csv_rows(template_csv)
    reply_map = _load_business_reply_map(reply_csv, template_rows)

    merged_rows = []
    matched_template_keys = set()
    summary = {
        "template_rows": len(template_rows),
        "reply_groups": len(reply_map),
        "matched_rows": 0,
        "updated_rows": 0,
        "rows_without_reply": 0,
        "matched_groups": 0,
        "groups_without_reply": 0,
        "output_file": output_file,
    }

    for row in template_rows:
        key = _reply_group_key(row)
        reply_row = reply_map.get(key)
        if not reply_row:
            merged_rows.append(row)
            summary["rows_without_reply"] += 1
            continue

        matched_template_keys.add(key)
        summary["matched_rows"] += 1

        changed = False
        value_mapping = (
            ("business_confirmed_batch_no", "new_batch_no"),
            ("business_confirmed_production_date", "new_production_date"),
            ("business_confirmed_expiry_date", "new_expiry_date"),
        )
        for reply_field, template_field in value_mapping:
            reply_value = _csv_text(reply_row.get(reply_field))
            # A reply groups multiple stock layers. Keep existing lots and dates intact.
            current = template_field.replace("new_", "current_", 1)
            if _csv_text(row.get(current)) and (
                template_field == "new_batch_no"
                or "expiry_before_production_date" not in row.get("problems", "")
            ):
                continue
            if reply_value and _csv_text(row.get(template_field)) != reply_value:
                row[template_field] = reply_value
                changed = True

        merged_note = _build_business_reply_note(reply_row)
        if merged_note and merged_note not in _csv_text(row.get("note")):
            current_note = _csv_text(row.get("note"))
            row["note"] = f"{current_note} | {merged_note}" if current_note else merged_note
            changed = True

        if changed:
            summary["updated_rows"] += 1
        merged_rows.append(row)

    summary["matched_groups"] = len(matched_template_keys)
    template_group_count = len({_reply_group_key(row) for row in template_rows})
    summary["groups_without_reply"] = max(
        template_group_count - len(matched_template_keys),
        0,
    )
    _write_csv_rows(output_file, TRACKING_REPAIR_COLUMNS, merged_rows)
    return summary
