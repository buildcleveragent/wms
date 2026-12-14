from decimal import Decimal
from io import BytesIO

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import load_workbook

from allapp.inventory.models import InventoryDetail
from allapp.locations.models import Warehouse
from allapp.tasking import counting
from allapp.tasking import test_count_acceptance as counts
from allapp.tasking.models import TaskScanLog
from allapp.tasking.test_count_fixes import seed_layers

case = counts.case
pytestmark = pytest.mark.django_db


def url(task, action):
    return f"{counts.BASE}{task.pk}/{action}/"


def template(api, task):
    response = api.get(url(task, "result-template"))
    assert response.status_code == 200
    return load_workbook(BytesIO(b"".join(response.streaming_content)))


def encode(book):
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def upload(api, task, action, data, token=None):
    body = {"file": SimpleUploadedFile("counts.xlsx", data)}
    if token is not None:
        body["preview_token"] = token
    return api.post(url(task, action), body, format="multipart")


def test_partial_count_repeat_and_finish_with_scanner(case):
    counts.detail(case, batch="SECOND")
    task = counts.release(case, recount_threshold="10")
    api = counts.client(case.manager)
    book = template(api, task)
    assert "账面" not in str(list(book.active.values))
    assert book.active["M2"].value is None
    book.active["M2"] = "0"
    data = encode(book)
    preview = upload(api, task, "result-preview", data)
    assert preview.status_code == 200
    assert preview.data["pending"] == preview.data["blank"] == 1
    assert not TaskScanLog.objects.filter(task=task).exists()
    token = preview.data["preview_token"]
    for expected in (1, 0):
        result = upload(api, task, "result-confirm", data, token)
        assert result.status_code == 200, result.data
        assert result.data["imported"] == expected
    scan = TaskScanLog.objects.get(task=task)
    assert scan.by_user_id == case.manager.pk and scan.reason_code == "EXCEL_IMPORT"
    assert scan.remark.startswith("Excel:")
    assert case.detail.__class__.objects.get(pk=case.detail.pk).onhand_qty == 5
    assert api.post(url(task, "submit")).status_code == 400
    counts.record(case, task, "2", line=task.lines.exclude(pk=scan.task_line_id).get())
    assert api.post(url(task, "submit")).data["outcome"] == "PENDING_APPROVAL"
    case.detail.refresh_from_db()
    assert case.detail.onhand_qty == 5
    assert api.post(url(task, "approve")).status_code == 200
    assert api.post(url(task, "post")).status_code == 200
    case.detail.refresh_from_db()
    assert case.detail.onhand_qty == 0


def test_late_conflict_rejects_entire_batch_and_can_be_corrected(case):
    counts.detail(case)
    task = counts.release(case)
    api = counts.client(case.manager)
    book = template(api, task)
    book.active["M2"] = book.active["M3"] = 3
    data = encode(book)
    token = upload(api, task, "result-preview", data).data["preview_token"]
    counts.record(case, task, "1", line=task.lines.get(pk=int(book.active["C3"].value)))
    result = upload(api, task, "result-confirm", data, token)
    assert result.status_code == 409 and result.data["errors"][0]["row"] == 3
    assert task.lines.filter(countlineextra__count_status="COUNTED").count() == 1
    assert "preview_token" not in upload(api, task, "result-preview", data).data
    book.active["M3"] = None
    corrected = encode(book)
    assert upload(api, task, "result-confirm", corrected, token).status_code == 400
    token = upload(api, task, "result-preview", corrected).data["preview_token"]
    assert upload(api, task, "result-confirm", corrected, token).data["imported"] == 1
    next_task = api.post(url(task, "submit")).data["next_task_id"]
    recount = type(task).objects.get(pk=next_task)
    assert upload(api, recount, "result-preview", corrected).data["errors"]
    assert upload(api, task, "result-confirm", corrected, token).status_code == 400
    second_book = template(api, recount)
    assert second_book.active["B2"].value == "2" and second_book.active["M2"].value is None
    second_book.active["M2"] = "0"
    second_data = encode(second_book)
    token = upload(api, recount, "result-preview", second_data).data["preview_token"]
    assert upload(api, recount, "result-confirm", second_data, token).data["imported"] == 1


@pytest.mark.parametrize("bad", ["-1", "1.23456", "NaN", "=2+2", True, "100000000000000"])
def test_invalid_quantity_reports_excel_row(case, bad):
    task = counts.release(case)
    api = counts.client(case.manager)
    book = template(api, task)
    book.active["M2"] = bad
    result = upload(api, task, "result-preview", encode(book)).data
    assert result["errors"][0]["row"] == 2 and "preview_token" not in result


def test_serial_count_template_refuses_fraction_before_import(case):
    case.product.serial_control = True
    case.product.save()
    stock = InventoryDetail.objects.get(pk=case.detail.pk)
    stock.onhand_qty = 1
    stock.serial_no = "EXCEL-SERIAL"
    stock.save()
    task = counts.release(case)
    api = counts.client(case.manager)
    book = template(api, task)
    book.active["M2"] = "0.5"
    result = upload(api, task, "result-preview", encode(book)).data
    assert result["errors"][0]["row"] == 2
    assert "序列号" in result["errors"][0]["message"]
    assert "preview_token" not in result and not task.scan_logs.exists()
    book.active["M2"] = 1
    data = encode(book)
    token = upload(api, task, "result-preview", data).data["preview_token"]
    assert upload(api, task, "result-confirm", data, token).data["imported"] == 1


def test_text_quantity_retains_precision_beyond_excel_numeric_limit(case):
    task = counts.release(case)
    api = counts.client(case.manager)
    book = template(api, task)
    book.active["M2"] = 123456789012.3456
    assert upload(api, task, "result-preview", encode(book)).data["errors"][0]["row"] == 2
    book.active["M2"] = "99999999999999.9999"
    data = encode(book)
    token = upload(api, task, "result-preview", data).data["preview_token"]
    assert upload(api, task, "result-confirm", data, token).data["imported"] == 1
    assert task.lines.get().qty_done == Decimal("99999999999999.9999")


def test_duplicate_and_changed_identity(case):
    task = counts.release(case)
    api = counts.client(case.manager)
    book = template(api, task)
    book.active.append([c.value for c in book.active[2]])
    result = upload(api, task, "result-preview", encode(book)).data
    assert result["errors"][0]["row"] == 3
    book.active["F2"] = "OTHER"
    result = upload(api, task, "result-preview", encode(book)).data
    assert result["errors"][0]["row"] == 2


def test_rejects_invalid_workbooks_and_excess_rows(case):
    task = counts.release(case)
    api = counts.client(case.manager)
    for invalid in (b"invalid XLSX", b"x" * (5 * 1024 * 1024 + 1)):
        assert upload(api, task, "result-preview", invalid).status_code == 400
    book = template(api, task)
    book.active["M10002"] = "0"
    response = upload(api, task, "result-preview", encode(book))
    assert response.status_code == 400 and "10000" in str(response.data)


def test_permissions_scope_and_revoked_assignment(case):
    task = counts.release(case)
    manager = counts.client(case.manager)
    worker = counts.operator(case)
    api = counts.client(worker)
    assert api.get(url(task, "result-template")).status_code == 403
    assert api.post(url(task, "claim")).status_code == 200
    book = template(api, task)
    book.active["M2"] = "99999999999999.9999"
    data = encode(book)
    token = upload(api, task, "result-preview", data).data["preview_token"]
    other = counts.operator(
        case, username="other-wh", warehouse=Warehouse.objects.create(code="X", name="X")
    )
    assert counts.client(other).get(url(task, "result-template")).status_code == 404
    assert upload(manager, task, "result-confirm", data, token).status_code == 400
    task.assignments.all().delete()
    assert upload(api, task, "result-confirm", data, token).status_code == 403
    assert not TaskScanLog.objects.filter(task=task).exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_confirmation_records_once(case):
    task = counts.release(case)
    api = counts.client(case.manager)
    book = template(api, task)
    book.active["M2"] = "5"
    data = encode(book)
    token = upload(api, task, "result-preview", data).data["preview_token"]
    imported = []

    def confirm():
        response = upload(counts.client(case.manager), task, "result-confirm", data, token)
        assert response.status_code == 200, response.data
        imported.append(response.data["imported"])

    assert counts.race([confirm, confirm]) == ["ok", "ok"]
    assert sorted(imported) == [0, 1]
    assert task.scan_logs.count() == 1


def test_ten_thousand_actual_counts(case):
    seed_layers(case, 10000)
    task = counts.release(case, max_lines=10000)
    api = counts.client(case.manager)
    book = template(api, task)
    assert book.active.max_row == 10001
    for (cell,) in book.active.iter_rows(min_row=2, min_col=13, max_col=13):
        cell.value = "1.1234"
    data = encode(book)
    preview = upload(api, task, "result-preview", data).data
    assert preview["pending"] == 10000 and not preview["errors"]
    result = upload(api, task, "result-confirm", data, preview["preview_token"])
    assert result.status_code == 200 and result.data["imported"] == 10000
    assert task.scan_logs.filter(status="OK", by_user=case.manager).count() == 10000
    assert (
        task.lines.filter(qty_done="1.1234", countlineextra__count_status="COUNTED").count()
        == 10000
    )


def test_failure_in_second_chunk_rolls_back_first_chunk(case, monkeypatch):
    seed_layers(case, 201)
    task = counts.release(case, max_lines=201)
    api = counts.client(case.manager)
    book = template(api, task)
    for (cell,) in book.active.iter_rows(min_row=2, min_col=13, max_col=13):
        cell.value = "1"
    data = encode(book)
    token = upload(api, task, "result-preview", data).data["preview_token"]
    save = counting.persist_count_records

    def fail_last(task, records, **kwargs):
        if len(records) == 1:
            raise ValidationError("模拟末批校验失败")
        return save(task, records, **kwargs)

    monkeypatch.setattr(counting, "persist_count_records", fail_last)
    assert upload(api, task, "result-confirm", data, token).status_code == 400
    task.refresh_from_db()
    assert task.status == "RELEASED" and not task.scan_logs.exists()
    assert not task.lines.filter(countlineextra__count_status="COUNTED").exists()
