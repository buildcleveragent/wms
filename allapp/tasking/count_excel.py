"""Preview a workbook of owner product codes before creating a stocktake draft."""

from collections import Counter
from contextlib import closing
from dataclasses import replace
from io import BytesIO
from uuid import uuid4

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Count, F, Value, When
from django.http import FileResponse
from openpyxl import Workbook, load_workbook

from allapp.core.xlsx_safety import MAX_COMPRESSED_BYTES, validate_xlsx_archive
from allapp.inventory.locking import lock_warehouses_for_inventory_write
from allapp.locations.models import Location
from allapp.products.models import Product
from allapp.tasking import counting
from allapp.tasking.models import CountTaskExtra

CODE_HEADERS = ("货主商品编码", "库位编码")
HEADERS = (CODE_HEADERS[0], "商品名称", CODE_HEADERS[1])
DATA_SHEET = "盘点清单"
REFERENCE_SHEET = "商品名称参考"
MAX_ROWS = 1000
SALT = "tasking.count-excel-preview.v1"


def template_response(owner_id, warehouse_id):
    """Build a stocktake list with an offline lookup of the selected owner's product names."""
    counting._validate_params(
        counting.CountScopeParams(owner_id=owner_id, warehouse_id=warehouse_id)
    )
    book = Workbook()
    sheet = book.active
    sheet.title = DATA_SHEET
    sheet.append(HEADERS)
    reference = book.create_sheet(REFERENCE_SHEET)
    reference.append(HEADERS[:2])
    products = Product.objects.filter(owner_id=owner_id, is_active=True).order_by("code")
    for row, fields in enumerate(products.values_list("code", "name").iterator(), start=2):
        for column, value in enumerate(fields, start=1):
            reference.cell(row, column, value).data_type = "s"
    lookup_range = f"'{REFERENCE_SHEET}'!$A$2:$B${max(reference.max_row, 2)}"
    for column in ("A", "C"):
        sheet.column_dimensions[column].width = 26
        sheet.column_dimensions[column].number_format = "@"
    sheet.column_dimensions["B"].width = 40
    reference.column_dimensions["A"].width = 26
    reference.column_dimensions["B"].width = 40
    reference.freeze_panes = "A2"
    for row in range(2, MAX_ROWS + 2):
        sheet[f"A{row}"].number_format = "@"
        sheet[f"C{row}"].number_format = "@"
        # Escape wildcard characters for a literal, exact VLOOKUP match.
        key = f'SUBSTITUTE(SUBSTITUTE(SUBSTITUTE(A{row},"~","~~"),"*","~*"),"?","~?")'
        sheet[f"B{row}"] = (
            f'=IF(A{row}="","",IFERROR(VLOOKUP({key},{lookup_range},2,FALSE),"未找到商品"))'
        )
    sheet.freeze_panes = "A2"
    output = BytesIO()
    book.save(output)
    output.seek(0)
    response = FileResponse(output, as_attachment=True, filename="盘点货品清单.xlsx")
    response["Cache-Control"] = "private, no-store"
    return response


def _workbook_rows(workbook):
    data_sheets = [sheet for sheet in workbook.worksheets if sheet.title != REFERENCE_SHEET]
    if len(data_sheets) != 1:
        raise ValidationError("请将要盘点的清单放在一个工作表中。")
    sheet = data_sheets[0]
    sheet.reset_dimensions()
    cells = sheet.iter_rows()
    header = [str(c.value or "").strip() for c in next(cells, ())]
    if (
        header.count(HEADERS[0]) != 1
        or any(header.count(h) > 1 for h in HEADERS[1:])
        or any(h and h not in HEADERS for h in header)
    ):
        raise ValidationError("请按模板填写表头：货主商品编码、商品名称、库位编码（选填）。")
    indexes = [header.index(h) if h in header else None for h in CODE_HEADERS]
    name_index = header.index("商品名称") if "商品名称" in header else None
    rows = []
    for number, row in enumerate(cells, 2):
        if all(
            c.value is None
            or str(c.value).strip() == ""
            or (i == name_index and c.data_type == "f")
            for i, c in enumerate(row)
        ):
            continue
        if len(rows) == MAX_ROWS:
            raise ValidationError("一次最多导入 1000 条非空数据行。")
        codes = []
        error = ""
        if any(
            i != name_index and i not in indexes and c.value is not None and str(c.value).strip()
            for i, c in enumerate(row)
        ):
            error = "存在没有对应表头的数据，请核对货主商品编码和库位编码列。"
        for label, index in zip(CODE_HEADERS, indexes):
            cell = row[index] if index is not None and index < len(row) else None
            value = cell.value if cell else None
            if value is not None and (
                cell.data_type not in ("s", "inlineStr")
                and not (
                    type(value) is int and cell.number_format == "General" and len(str(value)) < 16
                )
            ):
                error = f"{label}请使用文本格式录入，以保留完整编码。"
            codes.append(str(value).strip().upper() if value is not None else "")
        rows.append(dict(row=number, code=codes[0], location=codes[1], message=error))
    if not rows:
        raise ValidationError("清单中没有货品。")
    return rows


def _read_rows(upload):
    if not upload or not upload.name.lower().endswith(".xlsx"):
        raise ValidationError("请选择 .xlsx 格式的盘点清单。")
    try:
        data = validate_xlsx_archive(upload.read(MAX_COMPRESSED_BYTES + 1))
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    try:
        with closing(load_workbook(BytesIO(data), read_only=True, keep_links=False)) as workbook:
            return _workbook_rows(workbook)
    except ValidationError:
        raise
    except Exception as exc:
        # openpyxl raises format-specific exceptions while lazily reading cells as well as on open.
        raise ValidationError("Excel 文件无法读取，请使用完整的 .xlsx 模板。") from exc


def _params(values):
    if (
        values["scope"] != "EXCEL"
        or any(
            values.get(key)
            for key in (
                "location_id",
                "location_prefix",
                "product_id",
                "batch_no",
                "subwarehouse_id",
            )
        )
        or values.get("zone_type") is not None
    ):
        raise ValidationError("Excel 清单按表内货品和库位确定范围，请重新选择范围。")
    return counting.CountScopeParams(
        owner_id=values["owner_id"],
        warehouse_id=values["warehouse_id"],
        max_lines=values["max_lines"],
        exclude_zero_onhand=values["exclude_zero_onhand"],
    )


def preview(upload, values, user):
    """Return row-level feedback and a signed selection for the authorized user."""
    params = _params(values)
    counting._validate_params(params)
    rows = _read_rows(upload)
    products = {
        p.code.upper(): p
        for p in Product.objects.filter(
            owner_id=params.owner_id, is_active=True, code__in={r["code"] for r in rows}
        ).only("pk", "code", "name")
    }
    locations = {
        loc.code.upper(): loc.pk
        for loc in Location.objects.filter(
            warehouse_id=params.warehouse_id,
            is_active=True,
            is_disabled=False,
            code__in={r["location"] for r in rows if r["location"]},
        ).only("pk", "code")
    }

    selections = {}
    for row in rows:
        product = products.get(row["code"])
        location = locations.get(row["location"])
        if product:
            row["name"] = product.name
        else:
            row["message"] = row["message"] or "当前货主下找不到已启用的商品编码。"
        if row["location"] and not location:
            row["message"] = row["message"] or "当前仓库下找不到可用的库位编码。"
        if row["message"]:
            row["status"] = "error"
            continue
        pair = (product.pk, location)
        if pair in selections:
            row.update(status="merged", message=f"与第 {selections[pair]['row']} 行重复")
        else:
            selections[pair] = row

    included = {}
    for (product, location), row in selections.items():
        if location is not None and (product, None) in selections:
            row.update(status="merged", message="已合并到该货品的全部库位")
        else:
            included[(product, location)] = row

    totals = Counter()
    if included:
        qs = counting._inventory_queryset(replace(params, excel_items=tuple(included)))
        # Group by the imported criteria so even a warehouse-wide product returns one row.
        all_locations = [product for product, location in included if location is None]
        groups = (
            qs.order_by()
            .values(
                "product_id",
                selected_location=Case(
                    When(product_id__in=all_locations, then=Value(None)), default=F("location_id")
                ),
            )
            .annotate(n=Count("pk"))
        )
        for group in groups:
            totals[group["product_id"], group["selected_location"]] = group["n"]
    for pair, row in included.items():
        if totals[pair]:
            row.update(status="included", message=f"纳入 {totals[pair]} 条明细")
        else:
            row.update(status="skipped", message="当前范围没有可盘库存明细")

    n = sum(totals.values())
    skipped = sum(row["status"] == "skipped" for row in rows)
    problem = ""
    if any(row["status"] == "error" for row in rows):
        problem = "请修正清单中的错误行后重新预览。"
    elif not n:
        problem = "全部条目均无可盘库存明细。"
    elif n > params.max_lines:
        problem = "预计明细超过最多生成行数，请调整上限或拆分清单。"
    token = (
        ""
        if problem
        else signing.dumps(
            {
                "user": user.pk,
                "filters": params.payload(),
                "items": list(totals),
                "skipped": skipped,
                "id": uuid4().hex,
            },
            salt=SALT,
            compress=True,
        )
    )
    return dict(
        rows=rows,
        product_count=len({p for p, _ in totals}),
        line_count=n,
        skipped=skipped,
        problem=problem,
        preview_token=token,
    )


@transaction.atomic
def save_draft(*, created_by, preview_token="", confirm_skip=False, **values):
    """Revalidate inventory and serialize retries of the same confirmed preview."""
    params = _params(values)
    try:
        selection = signing.loads(preview_token, salt=SALT, max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError("预览已失效，请重新预览清单。") from exc
    if selection["user"] != created_by.pk or selection["filters"] != params.payload():
        raise ValidationError("账号或盘点范围已变更，请重新预览清单。")
    if selection["skipped"] and not confirm_skip:
        raise ValidationError("请先确认跳过无可盘明细的条目。")
    lock_warehouses_for_inventory_write(params.warehouse_id)
    saved = (
        CountTaskExtra.objects.filter(
            task__created_by=created_by,
            task__warehouse_id=params.warehouse_id,
            scope_payload__excel_preview_id=selection["id"],
        )
        .select_related("task")
        .first()
    )
    if saved:
        return saved.task, saved.task.lines.count(), False
    values.update(scope="SKU", excel_items=tuple(map(tuple, selection["items"])))
    task, count, truncated = counting.create_count_task(created_by=created_by, **values)
    extra = task.counttaskextra
    extra.scope_payload["excel_preview_id"] = selection["id"]
    extra.save(update_fields=["scope_payload"])
    return task, count, truncated
