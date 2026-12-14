from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from openpyxl import load_workbook

from allapp.inventory.models import InventoryTransaction
from allapp.tasking import counting
from allapp.tasking import test_count_acceptance as counts
from allapp.tasking.models import TaskScanLog, WmsTask

case = counts.case
pytestmark = pytest.mark.django_db


def submit(case, task):
    return counting.submit_count_task(task.pk, by_user=case.manager)


def next_round(case, task):
    return WmsTask.objects.get(pk=submit(case, task)["next_task_id"])


def record_layers(case, task, quantities):
    for line in task.lines.all():
        counts.record(case, task, str(quantities[line.src_id]), line=line)


def test_only_over_threshold_rows_are_counted_again_and_all_differences_are_posted(case):
    a = case.detail
    b, c, d = [counts.detail(case, batch=batch, qty="5") for batch in ("B", "C", "D")]
    first = counts.release(case, recount_threshold="2")
    record_layers(case, first, {a.pk: 0, b.pk: 7, c.pk: 4, d.pk: 5})
    second = next_round(case, first)
    api = counts.client(case.manager)
    url = f"{counts.BASE}{second.pk}/"
    work = api.get(url + "lines/").data
    assert [r["id"] for r in work] == [second.lines.get(src_id=a.pk).pk]
    response = api.get(url + "result-template/")
    workbook = load_workbook(BytesIO(b"".join(response.streaming_content)))
    assert workbook.active.max_row == 2 and int(workbook.active["C2"].value) == work[0]["id"]
    record_layers(case, second, {a.pk: 5})
    assert submit(case, second)["outcome"] == "PENDING_APPROVAL"
    review = {r["lot_no"]: r for r in api.get(url + "lines/").data}
    assert review["B"]["carried_from_round"] == review["C"]["carried_from_round"] == 1
    assert Decimal(review["B"]["qty_diff"]) == 2 and Decimal(review["C"]["qty_diff"]) == -1
    assert "D" not in review
    old = first.lines.get(src_id=b.pk)
    carried = second.lines.get(src_id=b.pk)
    assert carried.finished_at == old.finished_at and carried.finished_by_id == old.finished_by_id
    assert carried.plan_meta["count_carried_from"]["scan_id"] == old.scan_logs.get().pk
    assert carried.scan_logs.get().by_user_id == old.scan_logs.get().by_user_id
    assert not InventoryTransaction.objects.filter(src_id=second.pk, src_model="WmsTask").exists()
    counting.approve_count_task(second.pk, by_user=case.manager)
    with patch("allapp.inventory.services.post_task", side_effect=ValidationError("过账失败")):
        with pytest.raises(ValidationError):
            counting.post_count_task(second.pk, by_user=case.manager)
    for _ in range(2):
        counting.post_count_task(second.pk, by_user=case.manager)
    for layer, qty in ((a, 5), (b, 7), (c, 4), (d, 5)):
        layer.refresh_from_db()
        assert layer.onhand_qty == qty
    txs = InventoryTransaction.objects.filter(src_model="WmsTask", src_id=second.pk)
    assert sorted(txs.values_list("qty_delta", flat=True)) == [-1, 2]
    history = api.get(f"{counts.BASE}posted-history/{second.pk}/").data
    assert len(history["results"]) == 4
    historical = {r["batch"]: r for r in history["results"]}
    for batch in ("B", "C"):
        assert historical[batch]["carried_from_round"] == 1
        assert Decimal(historical[batch]["diff"]) == Decimal(review[batch]["qty_diff"])


def test_three_rounds_use_latest_layer_even_when_difference_becomes_zero(case, settings):
    settings.COUNT_MAX_TIMES = 3
    a = case.detail
    b, c, d = [counts.detail(case, batch=batch, qty="5") for batch in ("B", "C", "D")]
    first = counts.release(case, recount_threshold="2")
    record_layers(case, first, {a.pk: 1, b.pk: 1, c.pk: 1, d.pk: 6})
    second = next_round(case, first)
    record_layers(case, second, {a.pk: 1, b.pk: 7, c.pk: 5})
    third = next_round(case, second)
    assert third.lines.get().src_id == a.pk
    record_layers(case, third, {a.pk: 1})
    assert submit(case, third)["outcome"] == "PENDING_APPROVAL"
    assert dict(third.lines.values_list("src_id", "qty_done")) == {a.pk: 1, b.pk: 7, d.pk: 6}
    assert third.lines.get(src_id=b.pk).plan_meta["count_carried_from"]["round"] == 2
    counting.approve_count_task(third.pk, by_user=case.manager)
    counting.post_count_task(third.pk, by_user=case.manager)
    for layer, qty in ((a, 1), (b, 7), (c, 5), (d, 6)):
        layer.refresh_from_db()
        assert layer.onhand_qty == qty


@pytest.mark.django_db(transaction=True)
def test_two_final_submits_carry_once(case):
    b = counts.detail(case, batch="B", qty="5")
    first = counts.release(case, recount_threshold="2")
    record_layers(case, first, {case.detail.pk: 0, b.pk: 6})
    second = next_round(case, first)
    record_layers(case, second, {case.detail.pk: 5})
    assert sorted(counts.race([lambda: submit(case, second)] * 2)) == ["ok", "rejected"]
    assert second.lines.filter(src_id=b.pk).count() == 1
    assert second.scan_logs.filter(reason_code="COUNT_CARRY").count() == 1


def test_invalid_previous_snapshot_rolls_back_finalization(case):
    b = counts.detail(case, batch="B", qty="5")
    first = counts.release(case, recount_threshold="2")
    record_layers(case, first, {case.detail.pk: 0, b.pk: 6})
    second = next_round(case, first)
    record_layers(case, second, {case.detail.pk: 5})
    TaskScanLog.objects.filter(task=first, task_line=first.lines.get(src_id=b.pk)).update(
        qty_base=2
    )
    with pytest.raises(ValidationError, match="实盘数量"):
        submit(case, second)
    second.refresh_from_db()
    assert second.status == "IN_PROGRESS" and second.lines.count() == 1


def test_existing_recount_keeps_its_already_published_rows(case):
    b = counts.detail(case, batch="B", qty="5")
    first = counts.release(case, recount_threshold="2")
    record_layers(case, first, {case.detail.pk: 1, b.pk: 6})
    # Before selective recounting, every nonzero difference was included at publication.
    publish = counting._create_recount

    def publish_legacy(task, significant, **kwargs):
        differences = [line.countlineextra for line in task.lines.all()]
        return publish(task, differences, **kwargs)

    with patch.object(counting, "_create_recount", side_effect=publish_legacy):
        second = next_round(case, first)
    counts.record(case, second, "5", line=second.lines.get(src_id=case.detail.pk))
    with pytest.raises(ValidationError, match="仍有未盘点"):
        submit(case, second)
    counts.record(case, second, "4", line=second.lines.get(src_id=b.pk))
    assert submit(case, second)["outcome"] == "PENDING_APPROVAL"
    assert (
        second.lines.count() == 2
        and not second.scan_logs.filter(reason_code="COUNT_CARRY").exists()
    )
    counting.approve_count_task(second.pk, by_user=case.manager)
    counting.post_count_task(second.pk, by_user=case.manager)
    b.refresh_from_db()
    assert b.onhand_qty == 4
