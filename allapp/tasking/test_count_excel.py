import shutil
import subprocess
from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook, load_workbook

from allapp.baseinfo.models import Owner
from allapp.locations.models import Location
from allapp.products.models import Product
from allapp.tasking.models import CountScopeLock, WmsTask, WmsTaskLine
from allapp.tasking.test_count_acceptance import BASE
from allapp.tasking.test_count_acceptance import case as count_fixture
from allapp.tasking.test_count_acceptance import client, detail, operator, race

case = count_fixture
pytestmark = pytest.mark.django_db


def file_for(rows):
    book = Workbook()
    sheet = book.active
    sheet.append(["货主商品编码", "库位编码"])
    for row in rows:
        sheet.append(row)
    buffer = BytesIO()
    book.save(buffer)
    return SimpleUploadedFile("list.xlsx", buffer.getvalue())


def values(case):
    return dict(owner_id=case.owner.pk, warehouse_id=case.warehouse.pk, scope="EXCEL")


def preview(case, rows, **options):
    return client(case.manager).post(
        BASE + "excel-preview/", {**values(case), **options, "file": file_for(rows)}
    )


def save(case, token, **options):
    return client(case.manager).post(
        BASE, {**values(case), "preview_token": token, **options}, format="json"
    )


def product(case, code, name=None):
    return Product.objects.create(owner=case.owner, code=code, name=name or code, base_uom=case.uom)


def test_import_merge_skip_retry_and_pairwise_locks(case):
    second = Location.objects.create(
        warehouse=case.warehouse,
        subwarehouse=case.subwarehouse,
        code="COUNTSW-01-01-02",
        name="第二库位",
    )
    a, b, missing = case.product, product(case, "000123"), product(case, "000124")
    detail(case, product=b, location=second, qty="0")
    detail(case, product=b)  # Unselected location.
    detail(case, product=a, batch="B2")  # Separate inventory layer.
    result = preview(
        case,
        [
            [a.code, case.location.code],
            [a.code],
            [b.code, second.code],
            [b.code, second.code],
            [missing.code],
        ],
    )
    assert result.status_code == 200, result.data
    assert result.data["line_count"] == 3
    assert result.data["product_count"] == 2
    assert [r["status"] for r in result.data["rows"]] == [
        "merged",
        "included",
        "included",
        "merged",
        "skipped",
    ]
    token = result.data["preview_token"]
    assert save(case, token).status_code == 400
    saved = save(case, token, confirm_skip=True)
    assert saved.status_code == 201, saved.data
    assert saved.data["scope"] == "EXCEL"
    task_id = saved.data["id"]
    assert save(case, token, confirm_skip=True).data["id"] == task_id
    assert not CountScopeLock.objects.exists()
    detail(case, product=missing)  # Explicitly skipped at confirmation.
    detail(case, product=a, batch="NEW")  # New batch within confirmed criteria.
    pick = WmsTask.objects.create(
        owner=case.owner,
        warehouse=case.warehouse,
        task_type="PICK",
        task_no="EXCEL-PICK",
        status="RELEASED",
    )
    unrelated = WmsTaskLine.objects.create(
        task=pick, product=b, from_location=case.location, qty_plan=1
    )
    # A movement into a selected pair is a conflict even when its source is unrelated.
    unrelated.to_location = second
    unrelated.save(update_fields=["to_location"])
    release_url = f"{BASE}{task_id}/release/"
    api = client(case.manager)
    assert api.post(release_url).status_code == 400
    unrelated.to_location = None
    unrelated.save(update_fields=["to_location"])
    assert api.post(release_url).status_code == 200
    assert WmsTaskLine.objects.filter(task_id=task_id).count() == 4
    assert set(CountScopeLock.objects.values_list("product_id", "location_id")) == {
        (a.pk, case.location.pk),
        (b.pk, second.pk),
    }


def download_template(case):
    response = client(case.manager).get(BASE + "excel-template/", values(case))
    assert response.status_code == 200
    return load_workbook(BytesIO(b"".join(response.streaming_content)))


def test_template_catalog_and_upload(case):
    item = product(case, "000123", "=参考名称")
    other_owner = Owner.objects.create(code="OTHEREX", name="另一货主")
    Product.objects.create(
        owner=other_owner, code=item.code, name="另一货主商品", base_uom=case.uom
    )
    inactive = product(case, "INACTIVE")
    Product.objects.filter(pk=inactive.pk).update(is_active=False)
    book = download_template(case)
    sheet, reference = book.worksheets
    assert [c.value for c in sheet[1]] == ["货主商品编码", "商品名称", "库位编码"]
    assert set(list(reference.values)[1:]) == {
        (case.product.code, case.product.name),
        ("000123", "=参考名称"),
    }
    assert all(cell.data_type == "s" for row in reference.iter_rows(min_row=2) for cell in row)
    assert sheet["A2"].number_format == sheet["C1001"].number_format == "@"

    api = client(case.manager)

    def upload():
        buf = BytesIO()
        book.save(buf)
        return api.post(
            BASE + "excel-preview/",
            {**values(case), "file": SimpleUploadedFile("清单.xlsx", buf.getvalue())},
        )

    assert upload().status_code == 400  # 1000 empty lookup formulas.
    sheet["A1001"] = case.product.code
    sheet["B1001"] = "手填旧名称"
    sheet["C1001"] = case.location.code
    response = upload()
    assert response.status_code == 200
    assert response.data["line_count"] == len(response.data["rows"]) == 1
    assert response.data["rows"][0]["row"] == 1001
    assert response.data["rows"][0]["name"] == case.product.name
    book.close()


@pytest.mark.skipif(
    shutil.which("libreoffice") is None, reason="LibreOffice is required for formula recalculation"
)
def test_downloaded_template_recalculates_product_names(case, tmp_path):
    item = product(case, "000123", "前导零商品")
    book = download_template(case)
    sheet = book.active
    for row, code in (
        (2, case.product.code),
        (3, item.code),
        (4, "UNKNOWN"),
        (5, "*"),
        (1001, item.code),
    ):
        sheet.cell(row, 1, code)
    source = tmp_path / "清单.xlsx"
    book.save(source)
    book.close()
    out = tmp_path / "recalculated"
    out.mkdir()
    subprocess.run(
        [
            "libreoffice",
            "-env:UserInstallation=" + (tmp_path / "profile").as_uri(),
            "--headless",
            "--convert-to",
            "xlsx",
            "--outdir",
            str(out),
            str(source),
        ],
        check=True,
        timeout=60,
        capture_output=True,
    )
    calculated = load_workbook(out / source.name, data_only=True)
    names = calculated.active
    assert [names[f"B{i}"].value for i in (2, 3, 4, 5, 1001)] == [
        case.product.name,
        "前导零商品",
        "未找到商品",
        "未找到商品",
        "前导零商品",
    ]
    assert names["B6"].value in ("", None)
    calculated.close()
    recalculated_file = SimpleUploadedFile(source.name, (out / source.name).read_bytes())
    response = client(case.manager).post(
        BASE + "excel-preview/", {**values(case), "file": recalculated_file}
    )
    assert response.status_code == 200
    assert [(r["row"], r["status"]) for r in response.data["rows"]] == [
        (2, "included"),
        (3, "skipped"),
        (4, "error"),
        (5, "error"),
        (1001, "merged"),
    ]


def test_invalid_inputs_and_explicit_zero_filter(case):
    rows = [[case.product.code, "UNKNOWN"], ["MISSING"], ["=1+2"]]
    invalid = preview(case, rows).data
    assert invalid["rows"][0]["name"] == case.product.name
    assert [r["row"] for r in invalid["rows"] if r["status"] == "error"] == [2, 3, 4]
    assert not invalid["preview_token"]
    assert preview(case, [[case.product.code]] * 1001).status_code == 400
    detail(case, qty="0")
    assert not preview(case, [[case.product.code]], max_lines=1).data["preview_token"]
    assert preview(case, [[case.product.code]], exclude_zero_onhand=True).data["line_count"] == 1
    empty = preview(case, [[product(case, "EMPTY").code]]).data
    assert empty["skipped"] == 1 and not empty["preview_token"]
    assert save(case, "invalid").status_code == 400


def test_drift_does_not_drop_a_selected_item(case):
    second = product(case, "OTHER")
    lot = detail(case, product=second)
    token = preview(case, [[case.product.code], [second.code]]).data["preview_token"]
    assert save(case, token, max_lines=9).status_code == 400
    lot.is_active = False
    lot.save(update_fields=["is_active"])
    assert save(case, token).status_code == 400
    assert not WmsTask.objects.filter(task_type="COUNT").exists()
    lot.is_active = True
    lot.save(update_fields=["is_active"])
    task_id = save(case, token).data["id"]
    lot.is_active = False
    lot.save(update_fields=["is_active"])
    response = client(case.manager).post(f"{BASE}{task_id}/release/")
    assert response.status_code == 400
    assert WmsTask.objects.get(pk=task_id).status == "DRAFT"
    assert not CountScopeLock.objects.exists()


def test_import_requires_scoped_manager(case):
    from django.contrib.auth.models import Permission

    from allapp.locations.models import Warehouse

    user = operator(case)
    api = client(user)
    assert api.get(BASE + "excel-template/").status_code == 403
    assert api.post(BASE + "excel-preview/", values(case)).status_code == 403
    user.user_permissions.add(Permission.objects.get(codename="taskconfirm_as_wh_manager"))
    api = client(type(user).objects.get(pk=user.pk))
    other = Warehouse.objects.create(code="WHEX", name="其他仓库")
    assert (
        api.post(BASE + "excel-preview/", {**values(case), "warehouse_id": other.pk}).status_code
        == 403
    )
    assert (
        api.get(BASE + "excel-template/", {**values(case), "warehouse_id": other.pk}).status_code
        == 403
    )
    root = client(case.manager)
    assert root.get(BASE + "excel-template/").status_code == 400
    assert (
        root.get(BASE + "excel-template/", {**values(case), "warehouse_id": other.pk}).status_code
        == 400
    )
    token = preview(case, [[case.product.code]]).data["preview_token"]
    assert (
        api.post(BASE, {**values(case), "preview_token": token}, format="json").status_code == 400
    )


@pytest.mark.django_db(transaction=True)
def test_simultaneous_confirmation_creates_one_draft(case):
    token = preview(case, [[case.product.code]]).data["preview_token"]

    def confirm():
        response = save(case, token)
        assert response.status_code == 201, response.data

    assert race([confirm, confirm]) == ["ok", "ok"]
    assert WmsTask.objects.filter(task_type="COUNT").count() == 1
