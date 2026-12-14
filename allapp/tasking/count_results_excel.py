"""Offline recording of physical quantities against a released task's exact count lines."""

import hashlib
from contextlib import closing
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import FileResponse
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter

from allapp.core.xlsx_safety import MAX_COMPRESSED_BYTES, validate_xlsx_archive
from allapp.tasking import counting
from allapp.tasking.count_inventory import SNAPSHOT_KEY, count_quantity, validate_serial_count
from allapp.tasking.count_policy import visible_count_tasks
from allapp.tasking.models import CountLineExtra

SHEET = "实盘数"
HEADERS = (
    "任务号",
    "轮次",
    "明细编号",
    "货主商品编码",
    "商品名称",
    "库位",
    "批次",
    "基本单位",
    "生产日期",
    "有效期",
    "容器",
    "序列号",
    "实盘数量",
    "明细校验码",
)
MAX_ROWS = 10000
TOKEN_SALT = "tasking.count-results.preview.v1"


def _lines(task):
    return {
        str(extra.line_id): extra
        for extra in CountLineExtra.objects.filter(line__task=task)
        .select_related("line__product__base_uom", "line__from_location")
        .only(
            "lot_no",
            "exp_date",
            "lpn_no",
            "qty_book",
            "qty_counted",
            "count_status",
            "line__plan_meta",
            "line__src_id",
            "line__scan_snapshot_rev",
            "line__product__code",
            "line__product__name",
            "line__product__serial_control",
            "line__product__base_uom__code",
            "line__from_location__code",
            "line__from_location__warehouse_id",
        )
        .order_by("line_id")
    }


def _identity(task, extra):
    line = extra.line
    meta = line.plan_meta or {}
    layer = meta.get(SNAPSHOT_KEY) or {}
    return (
        task.task_no,
        str(getattr(getattr(task, "counttaskextra", None), "round_no", 1)),
        str(line.pk),
        line.product.code,
        line.product.name,
        line.from_location.code,
        extra.lot_no or "",
        meta.get("count_base_unit") or line.product.base_uom.code,
        layer.get("production_date") or "",
        str(extra.exp_date or ""),
        extra.lpn_no or "",
        layer.get("serial_no") or "",
    )


def _signature(signer, task, extra):
    return signer.signature(f"{task.pk}/{extra.line_id}/{extra.line.src_id}")


def template(task, user):
    counting.assert_count_recordable(task, user)
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET
    sheet.append(HEADERS)
    sheet.freeze_panes = "D2"
    signer = signing.Signer(salt="count-result-line")
    for row, extra in enumerate(_lines(task).values(), 2):
        values = (*_identity(task, extra), None, _signature(signer, task, extra))
        for col, value in enumerate(values, 1):
            cell = sheet.cell(row, col, value)
            cell.number_format = "@"
            if value is not None:
                cell.data_type = "s"
    for col, width in enumerate((25, 8, 14, 23, 30, 22, 18, 12, 16, 16, 20, 24, 17), 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.column_dimensions["N"].hidden = True
    output = BytesIO()
    book.save(output)
    output.seek(0)
    response = FileResponse(output, as_attachment=True, filename=f"{task.task_no}-实盘表.xlsx")
    response["Cache-Control"] = "private, no-store"
    return response


def _read(upload):
    if not upload or not upload.name.lower().endswith(".xlsx"):
        raise ValidationError("请选择本任务下载的 .xlsx 实盘表。")
    try:
        data = validate_xlsx_archive(upload.read(MAX_COMPRESSED_BYTES + 1))
        with closing(load_workbook(BytesIO(data), read_only=True, keep_links=False)) as book:
            if book.sheetnames != [SHEET]:
                raise ValidationError("请使用本任务的实盘表。")
            sheet = book[SHEET]
            sheet.reset_dimensions()
            cells = iter(sheet.iter_rows())
            if tuple(c.value for c in next(cells, ())) != HEADERS:
                raise ValidationError("表头与实盘模板不一致，请重新下载模板。")
            rows = []
            for number, row in enumerate(cells, 2):
                if number > MAX_ROWS + 1:
                    raise ValidationError("实盘表最多支持 10000 行。")
                if any(c.value is not None for c in row):
                    rows.append((number, row if len(row) == len(HEADERS) else ()))
            if not rows:
                raise ValidationError("实盘表没有任务明细。")
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError("Excel 文件无法读取，请使用完整的实盘表。") from exc
    return rows, hashlib.sha256(data).hexdigest()


def _quantity(cell):
    value = cell.value
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if cell.data_type not in {"s", "inlineStr", "n"}:
        raise ValidationError("实盘数量必须填写数字，不能使用公式。")
    quantity = count_quantity(value)
    if cell.data_type == "n" and len(Decimal(str(value)).normalize().as_tuple().digits) > 15:
        raise ValidationError("超过 15 位有效数字的数量请使用文本格式。")
    return quantity


def _review(task, rows):
    lines = _lines(task)
    signer = signing.Signer(salt="count-result-line")
    seen = set()
    new = []
    summary = {"pending": 0, "same": 0, "blank": 0, "errors": []}
    for number, row in rows:
        try:
            if len(row) != len(HEADERS):
                raise ValidationError("明细列不完整或含有多余列，请使用原模板。")
            identity = tuple("" if c.value is None else str(c.value) for c in row[:-2])
            extra = lines.get(identity[2])
            if (
                not extra
                or identity != _identity(task, extra)
                or row[-1].value != _signature(signer, task, extra)
            ):
                raise ValidationError("任务、轮次或明细标识不匹配，请用本轮原表填写。")
            if extra.pk in seen:
                raise ValidationError("明细重复。")
            seen.add(extra.pk)
            qty = _quantity(row[-2])
            if qty is not None:
                validate_serial_count(extra.line.product, qty)
            if qty is None:
                summary["blank"] += 1
            elif extra.count_status == "COUNTED":
                if qty != extra.qty_counted:
                    raise ValidationError("与已保存的实盘数不同，请清空本格或在 PDA 单独更正。")
                summary["same"] += 1
            else:
                summary["pending"] += 1
                new.append((extra, qty))
        except ValidationError as exc:
            summary["errors"].append({"row": number, "message": exc.messages[0]})
    return summary, new


def _credentials(task, user, digest):
    return [task.pk, getattr(getattr(task, "counttaskextra", None), "round_no", 1), user.pk, digest]


def preview(task, user, upload):
    counting.assert_count_recordable(task, user)
    rows, digest = _read(upload)
    summary, _ = _review(task, rows)
    if not summary["errors"] and summary["pending"]:
        summary["preview_token"] = signing.dumps(_credentials(task, user, digest), salt=TOKEN_SALT)
    return summary


def confirm(task, user, upload, token):
    counting.assert_count_recordable(task, user)
    rows, digest = _read(upload)
    if not isinstance(token, str):
        raise ValidationError("请先预览本次实盘表。")
    try:
        credentials = signing.loads(token or "", salt=TOKEN_SALT, max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError("预览已失效，请重新预览。") from exc
    with transaction.atomic():
        task = counting.lock_count_for_record(task.pk)
        user = get_user_model().objects.filter(pk=user.pk, is_active=True).first()
        if not user or not visible_count_tasks(user).filter(pk=task.pk).exists():
            raise PermissionDenied("盘点任务超出权限范围。")
        counting.assert_count_recordable(task, user)
        if credentials != _credentials(task, user, digest):
            raise ValidationError("实盘表或任务已改变，请重新预览。")
        summary, new = _review(task, rows)
        if summary["errors"]:
            return summary
        batch = f"Excel:{digest}"
        for start in range(0, len(new), 200):
            records = [
                (
                    extra.line,
                    extra,
                    qty,
                    hashlib.sha256(f"{batch}:{extra.line_id}".encode()).hexdigest(),
                )
                for extra, qty in new[start : start + 200]
            ]
            counting.persist_count_records(task, records, by_user=user, batch=batch)
        return {**summary, "imported": len(new)}
