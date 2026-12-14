"""Read-only posted count history and opening-stock coverage in the caller's scope."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from itertools import batched

from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from allapp.accounts.access import AccessScope
from allapp.baseinfo.models import Owner, OwnerWarehouseBinding
from allapp.inventory.daily_close_models import InventoryDailyClose
from allapp.inventory.models import InventoryDetail, InventorySnapshotDaily
from allapp.inventory.snapshot_services import trusted_opening_rows
from allapp.locations.models import Location, Warehouse
from allapp.products.models import Product
from allapp.tasking.count_inventory import SNAPSHOT_KEY, with_count_posting_time
from allapp.tasking.count_policy import can_manage_count, can_operate_count
from allapp.tasking.models import CountLineExtra, TaskAssignment, TaskScanLog, WmsTask


class HistoryFilters(serializers.Serializer):
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)
    owner = serializers.IntegerField(min_value=1, required=False)
    warehouse = serializers.IntegerField(min_value=1, required=False)
    q = serializers.CharField(max_length=100, required=False, allow_blank=True)
    time_status = serializers.ChoiceField(
        choices=("conflict", "unknown", "unresolved"), required=False
    )
    page = serializers.IntegerField(min_value=1, default=1)
    view = serializers.ChoiceField(
        choices=(
            "tasks",
            "full",
            "partial",
            "missed",
            "covered",
            "baseline",
            "new",
            "lines",
            "evaluated",
            "first_match",
            "match",
            "diff",
            "gain",
            "loss",
        ),
        default="tasks",
    )
    unit = serializers.CharField(required=False, max_length=30)

    def validate(self, data):
        if data.get("start") and data["start"] == date.min:
            raise serializers.ValidationError("开始日期过早。")
        if data.get("start") and data.get("end") and data["start"] > data["end"]:
            raise serializers.ValidationError("开始日期不能晚于结束日期。")
        return data


def percent(part, total):
    return str((100 * Decimal(part) / total).quantize(Decimal("0.01"))) if total else None


def layer_key(owner, warehouse, row):
    return (
        owner,
        warehouse,
        row["product_id"],
        row["location_id"],
        (row.get("batch_no") or "").strip().upper(),
        str(row.get("production_date") or ""),
        str(row.get("expiry_date") or ""),
        (row.get("serial_no") or "").strip().upper(),
    )


class ReportPage:
    """Retain only the requested rows while calculating totals for the entire selection."""

    def __init__(self, page):
        self.start = (page - 1) * 30
        self.page = page
        self.count = 0
        self.rows = []

    def append(self, row):
        if self.start <= self.count < self.start + 30:
            self.rows.append(row)
        self.count += 1

    def result(self):
        return {
            "results": self.rows,
            "count": self.count,
            "page": self.page,
            "next": self.page + 1 if self.start + 30 < self.count else None,
        }


class PostedCounts:
    def __init__(self, user, params):
        if not can_operate_count(user):
            raise PermissionDenied("无盘点查询权限。")
        form = HistoryFilters(data=params)
        form.is_valid(raise_exception=True)
        self.filters = f = form.validated_data
        self.scope = AccessScope.for_user(user)
        self.manager = can_manage_count(user)
        self.pair_filter = {key + "_id": f[key] for key in ("owner", "warehouse") if key in f}
        self.rounds = self.scoped(WmsTask.objects.filter(task_type="COUNT")).annotate(
            root=Coalesce("counttaskextra__root_task_id", "pk")
        )
        related = self.rounds.filter(
            root=OuterRef("root"),
            owner_id=OuterRef("owner_id"),
            warehouse_id=OuterRef("warehouse_id"),
        )
        tasks = self.rounds.filter(posting_status="POSTED")
        if not self.manager:
            claimed = TaskAssignment.objects.filter(
                task_id=OuterRef("pk"), assignee=user, accepted_at__isnull=False
            )
            recorded = TaskScanLog.objects.filter(task_id=OuterRef("pk"), by_user=user).filter(
                Q(status="OK") | Q(status="IGNORED", remark="SNAPSHOT_REPLACED")
            )
            participated = related.filter(
                Exists(claimed) | Exists(recorded) | Q(lines__finished_by=user)
            )
            tasks = tasks.filter(Exists(participated))
        if f.get("q"):
            tasks = tasks.filter(Exists(related.filter(task_no__icontains=f["q"])))
        tasks = with_count_posting_time(tasks)
        if f.get("time_status"):
            tasks = tasks.filter(post_time__isnull=True)
            if f["time_status"] != "unresolved":
                tasks = tasks.filter(time_conflict=f["time_status"] == "conflict")
        if f.get("start"):
            tasks = tasks.filter(post_time__date__gte=f["start"])
        if f.get("end"):
            tasks = tasks.filter(post_time__date__lte=f["end"])
        self.tasks = tasks.select_related("owner", "warehouse").order_by(
            F("post_time").desc(nulls_last=True), "-pk"
        )

    def scoped(self, qs):
        return self.scope.filter_queryset(qs).filter(**self.pair_filter)

    def options(self):
        fields = ("warehouse_id", "warehouse__name", "owner_id", "owner__name")
        pairs = set(self.tasks.order_by().values_list(*fields).distinct())
        if self.manager:
            for qs in (
                OwnerWarehouseBinding.objects.filter(is_active=True),
                InventoryDailyClose.objects.all(),
            ):
                pairs.update(self.scoped(qs).order_by().values_list(*fields).distinct())
        return [
            {"warehouse_id": wh, "warehouse": wh_name, "owner_id": owner, "owner": owner_name}
            for wh, wh_name, owner, owner_name in sorted(pairs)
        ]

    def documents(self, tasks):
        roots = {t.root for t in tasks}
        rounds = self.rounds.filter(root__in=roots).select_related("counttaskextra")
        groups = defaultdict(list)
        for item in rounds.order_by("counttaskextra__round_no", "pk"):
            groups[(item.root, item.owner_id, item.warehouse_id)].append(item)
        lines = defaultdict(list)
        extras = CountLineExtra.objects.filter(line__task__in=rounds, count_status="COUNTED")
        for extra in extras.select_related(
            "line__product__brand", "line__product__base_uom", "line__from_location"
        ).order_by("line_id"):
            lines[extra.line.task_id].append(extra)
        for task in tasks:
            chain = groups[(task.root, task.owner_id, task.warehouse_id)]
            time_status = "confirmed" if task.post_time else "unknown"
            head = {
                "id": task.pk,
                "task_no": task.task_no,
                "owner": task.owner.name,
                "warehouse": task.warehouse.name,
                "posted_at": task.post_time,
                "time_status": "conflict" if task.time_conflict else time_status,
                "rounds": [r.task_no for r in chain],
            }
            disclose = self.manager or all(
                getattr(r, "counttaskextra", None) and not r.counttaskextra.blind for r in chain
            )
            merged = {}
            for r in chain:
                for extra in lines[r.pk]:
                    line = extra.line
                    source = (line.src_model, line.src_id) if line.src_id else ("line", line.pk)
                    snap = (line.plan_meta or {}).get(SNAPSHOT_KEY) or {}
                    qty = extra.qty_counted
                    dim = layer_key(
                        task.owner_id,
                        task.warehouse_id,
                        {
                            **snap,
                            "product_id": line.product_id,
                            "location_id": line.from_location_id,
                            "batch_no": extra.lot_no,
                            "expiry_date": extra.exp_date,
                        },
                    )
                    prev = merged.get(source)
                    saved_unit = (line.plan_meta or {}).get("count_base_unit")
                    merged[source] = {
                        "id": line.pk,
                        "product": str(line.product),
                        "location": str(line.from_location),
                        "batch": dim[4],
                        "production_date": dim[5],
                        "expiry_date": dim[6],
                        "serial": dim[7],
                        "container": extra.lpn_no,
                        "qty": qty,
                        "unit": saved_unit or line.product.base_uom.code,
                        "unit_inferred": not saved_unit,
                        "dimension": dim,
                        "counted_at": line.finished_at,
                        "in_period": bool(prev and prev["in_period"])
                        or self.counted_in_period(line.finished_at),
                    }
                    if disclose:
                        merged[source].update(
                            carried_from_round=(line.plan_meta or {})
                            .get("count_carried_from", {})
                            .get("round"),
                            book=extra.qty_book,
                            diff=extra.qty_diff,
                            first_match=prev["first_match"] if prev else extra.qty_diff == 0,
                        )
            yield head, merged.values()

    def counted_in_period(self, stamp):
        if stamp is None:
            return False
        day = stamp.date()
        return self.filters.get("start", date.min) <= day <= self.filters.get("end", date.max)

    def opening(self):
        if not self.manager or not self.filters.get("start"):
            return None
        day = self.filters["start"] - timedelta(days=1)
        fields = ("owner_id", "warehouse_id")
        pairs = set(self.tasks.order_by().values_list(*fields).distinct())
        pairs.update(
            self.scoped(OwnerWarehouseBinding.objects.filter(is_active=True)).values_list(*fields)
        )
        pairs.update(
            self.scoped(InventorySnapshotDaily.objects.filter(snapshot_date=day))
            .order_by()
            .values_list(*fields)
            .distinct()
        )
        for qs in (
            InventoryDailyClose.objects.filter(business_date=day),
            InventoryDetail.objects.filter(is_active=True, onhand_qty__gt=0),
        ):
            pairs.update(self.scoped(qs).order_by().values_list(*fields).distinct())
        baseline = {}
        for owner, warehouse in pairs:
            rows = trusted_opening_rows(day, owner_id=owner, warehouse_id=warehouse)
            if rows is None:
                return None
            for row in rows:
                qty = row["onhand_qty"]
                if qty <= 0:
                    continue
                dim = layer_key(owner, warehouse, row)
                if (
                    dim in baseline
                    or not row["base_unit_code"]
                    or row["base_unit_source"] != "VERIFIED"
                ):
                    return None
                baseline[dim] = (qty, row["base_unit_code"])
        return baseline if pairs else None

    def detail(self, pk):
        task = get_object_or_404(self.tasks, pk=pk)
        head, lines = next(self.documents([task]))
        page = ReportPage(self.filters["page"])
        for row in lines:
            page.append(public_line(row))
        return {**head, **page.result()}

    def report(self):
        f = self.filters
        view = f["view"]
        if (view in COVERAGE_VIEWS or view == "new") and not self.manager:
            raise PermissionDenied()
        baseline = self.opening()
        covered = set()
        totals = defaultdict(unit_totals)
        visible_units = set()
        counts = dict(tasks=0, lines=0, evaluated=0, matches=0, first_matches=0, new=0)
        counts["has_inferred_units"] = False
        drill = ReportPage(f["page"])
        for batch in batched(self.tasks.iterator(chunk_size=50), 25):
            for head, lines in self.documents(batch):
                counts["tasks"] += 1
                period_dims = {}
                if view == "tasks":
                    drill.append(head)
                for row in lines:
                    qty, unit, dim = row["qty"], row["unit"], row["dimension"]
                    counts["lines"] += 1
                    counts["has_inferred_units"] |= row["unit_inferred"]
                    amounts = totals[unit]
                    amounts["actual"] += qty
                    kinds = {"lines"}
                    if baseline is not None:
                        if dim not in baseline and row["in_period"]:
                            kinds.add("new")
                            counts["new"] += 1
                        elif dim in baseline:
                            # Opening snapshots combine containers sharing these dimensions.
                            # All counted container lines must fall inside the counting period.
                            period_dims[dim] = period_dims.get(dim, True) and row["in_period"]
                    if "diff" in row:
                        visible_units.add(unit)
                        kinds.add("evaluated")
                        diff = row["diff"]
                        counts["evaluated"] += 1
                        amounts["book"] += row["book"]
                        if row["first_match"]:
                            counts["first_matches"] += 1
                            kinds.add("first_match")
                        if diff:
                            side = "gain" if diff > 0 else "loss"
                            amounts[side] += abs(diff)
                            kinds.update(("diff", side))
                        else:
                            counts["matches"] += 1
                            kinds.add("match")
                    if view in kinds and (not f.get("unit") or unit == f["unit"]):
                        drill.append({**head, **public_line(row), "task_id": head["id"]})
                covered.update(dim for dim, complete in period_dims.items() if complete)
        for unit, amounts in totals.items():
            if not (self.manager or unit in visible_units):
                totals[unit] = {"actual": amounts["actual"]}
                continue
            gain, loss, book = (amounts[k] for k in ("gain", "loss", "book"))
            amounts.update(
                gain_rate=percent(gain, book),
                loss_rate=percent(loss, book),
                net=gain - loss,
                gross=gain + loss,
            )
        has_visible = counts["evaluated"] > 0 or self.manager
        counts.update(
            accuracy=percent(counts["matches"], counts["evaluated"]),
            first_accuracy=percent(counts["first_matches"], counts["evaluated"]),
            differences=counts["evaluated"] - counts["matches"] if has_visible else None,
        )
        coverage = None
        if baseline is not None:
            coverage = coverage_summary(baseline, covered, view, f.get("unit"), drill)
        return {
            **drill.result(),
            "summary": counts,
            "units": {u: decimal_values(a) for u, a in totals.items()},
            "coverage": coverage,
            "manager": self.manager,
        }


COVERAGE_VIEWS = {"partial", "full", "missed", "covered", "baseline"}


def decimal_values(row):
    return {k: format(v, "f") if isinstance(v, Decimal) else v for k, v in row.items()}


def public_line(row):
    return {k: v for k, v in decimal_values(row).items() if k not in ("dimension", "in_period")}


def unit_totals():
    return dict.fromkeys(("actual", "book", "gain", "loss"), Decimal(0))


def coverage_summary(baseline, covered, view, unit, page):
    skus = defaultdict(set)
    quantities = defaultdict(lambda: {"total": Decimal(0), "covered": Decimal(0)})
    for dim, (qty, code) in baseline.items():
        skus[(dim[0], dim[2])].add(dim)
        quantities[code]["total"] += qty
        if dim in covered:
            quantities[code]["covered"] += qty
    counts = dict(full=0, partial=0, missed=0)
    for sku in sorted(skus):
        dims = skus[sku]
        hits = dims & covered
        status = "full" if hits == dims else "partial" if hits else "missed"
        counts[status] += 1
        if view not in COVERAGE_VIEWS:
            continue
        for dim in sorted(dims):
            qty, code = baseline[dim]
            if unit and unit != code:
                continue
            if view == status or view == "baseline" or (view == "covered" and dim in hits):
                page.append((dim, qty, code, dim in hits))
    if view in COVERAGE_VIEWS and page.rows:
        selected = page.rows
        products = Product.objects.select_related("brand").in_bulk({d[2] for d, *_ in selected})
        locations = Location.objects.in_bulk({d[3] for d, *_ in selected})
        warehouses = Warehouse.objects.in_bulk({d[1] for d, *_ in selected})
        owners = Owner.objects.in_bulk({d[0] for d, *_ in selected})
        page.rows = [
            {
                "product": str(products.get(d[2]) or d[2]),
                "location": str(locations.get(d[3]) or d[3]),
                "owner": str(owners.get(d[0]) or d[0]),
                "warehouse": str(warehouses.get(d[1]) or d[1]),
                "batch": d[4],
                "production_date": d[5],
                "expiry_date": d[6],
                "serial": d[7],
                "qty": str(qty),
                "unit": code,
                "covered": hit,
            }
            for d, qty, code, hit in selected
        ]
    for amounts in quantities.values():
        amounts["rate"] = percent(amounts["covered"], amounts["total"])
    return {
        **counts,
        "skus": len(skus),
        "rate": percent(counts["full"], len(skus)),
        "units": {u: decimal_values(a) for u, a in quantities.items()},
    }
