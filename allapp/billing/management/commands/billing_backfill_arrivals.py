"""Rebuild missing contracted receipt and putaway fees from verified batch postings."""

from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import TruncDate

from allapp.billing.daily_storage import lock_open_storage_periods
from allapp.billing.enums import CalcMethod, ChargeType
from allapp.billing.models import BillingEvent, BillingServiceContract
from allapp.billing.services import accrue_for_posting
from allapp.billing.services.arrival import posted_arrival_quantity
from allapp.inventory.models import PostingJournal
from allapp.tasking.models import WmsTask


def _missing_tasks(owner, warehouse, start, end):
    method = CalcMethod.PER_QTY_ABSDEL
    contract = BillingServiceContract.objects.filter(
        owner_id=owner,
        warehouse_id=warehouse,
        charge_type=OuterRef("task_type"),
        calc_method=method,
        is_active=True,
        source_type="TASK",
        effective_from__lte=OuterRef("service_day"),
    ).filter(Q(effective_to=None) | Q(effective_to__gte=OuterRef("service_day")))
    event = BillingEvent.objects.filter(
        task_id=OuterRef("pk"), charge_type=OuterRef("task_type"), calc_method=method
    )
    return (
        WmsTask.objects.filter(
            Q(task_type=ChargeType.RECEIVE, arrival_receipt__stage="POSTED")
            | Q(task_type=ChargeType.PUTAWAY, arrival_putaway_receipt__stage="POSTED"),
            owner_id=owner,
            warehouse_id=warehouse,
            posting_status="POSTED",
            posted_at__date__range=(start, end),
        )
        .alias(service_day=TruncDate("posted_at"))
        .filter(Exists(contract), ~Exists(event))
        .order_by("posted_at", "pk")
    )


class Command(BaseCommand):
    help = "预览分批收货、上架缺失的合同计费事件。仅 --apply 会补录，已关账区间禁止补录。"

    def add_arguments(self, parser):
        parser.add_argument("--owner", type=int, required=True)
        parser.add_argument("--warehouse", type=int, required=True)
        parser.add_argument("--date-from", required=True)
        parser.add_argument("--date-to", required=True)
        parser.add_argument("--apply", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        owner, warehouse = options["owner"], options["warehouse"]
        try:
            start = date.fromisoformat(options["date_from"])
            end = date.fromisoformat(options["date_to"])
        except ValueError as exc:
            raise CommandError("日期请使用 YYYY-MM-DD。") from exc
        if start > end or owner <= 0 or warehouse <= 0:
            raise CommandError("请核对货主、仓库和起止日期。")
        apply = options["apply"]
        if apply:
            # Shares the same open-period lock as daily fee corrections and close.
            try:
                lock_open_storage_periods(owner, warehouse, start, end)
            except ValueError as exc:
                raise CommandError(str(exc)) from exc
        missing = events = accruals = 0
        for task in _missing_tasks(owner, warehouse, start, end).iterator(chunk_size=200):
            try:
                journal = PostingJournal.objects.get(
                    src_model="WmsTask", src_id=task.pk, tx_type="POST", status="POSTED"
                )
                quantity = posted_arrival_quantity(task, journal)
                if quantity is None:
                    raise ValueError("缺少分批入库凭证。")
                if apply:
                    created, priced = accrue_for_posting(task, journal, by_user=task.posted_by)
                    events += created
                    accruals += priced
            except (ValueError, PostingJournal.DoesNotExist) as exc:
                raise CommandError(f"任务 {task.task_no} 无法核实，取消整批补录。{exc}") from exc
            missing += 1
            self.stdout.write(f"{task.posted_at.date()} {task.task_type} {task.task_no} {quantity}")
        mode = "APPLY" if apply else "DRY-RUN"
        self.stdout.write(f"{mode} missing={missing} events={events} accruals={accruals}")
