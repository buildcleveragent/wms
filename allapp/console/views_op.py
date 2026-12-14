# -*- coding: utf-8 -*-
# 统一“仓库操作员控制台”（CBV）
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Dict, List, Tuple
from uuid import uuid4

from django import forms
from django.apps import apps
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, Value, When
from django.forms import modelform_factory
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import DetailView, ListView, TemplateView
from rest_framework.exceptions import APIException, PermissionDenied

from allapp.accounts.access import AccessScope
from allapp.locations.models import Warehouse
from allapp.outbound.authz import (
    apply_legacy_scope,
    assisted_task_queryset,
    get_assisted_order_for_task,
    is_assisted_operator,
    legacy_authz_mode,
    require_legacy_action,
    strict_pick_queryset,
)
from allapp.tasking import outbound_work
from allapp.tasking import services as tasking_services
from allapp.tasking.models import TaskAssignment, WmsTask, WmsTaskLine
from allapp.tasking.pick_inventory import pick_quantity_text

logger = logging.getLogger(__name__)

# ---- 常量 / 配置 ----
# Sessions map task IDs to line IDs and their staged scan fields.
SESSION_KEY = "operator_sessions"
PARSE_HINT = (
    "L<行ID>;Q<数量>;LOT:批次;EXP:YYYYMMDD;SER:序列;LOC:库位;TOLOC:目标库位;FROMLOC:来源库位"
)

ALLOWED_STATUSES = {
    getattr(WmsTask.Status, "READY", "READY"),
    getattr(WmsTask.Status, "RELEASED", "RELEASED"),
    getattr(WmsTask.Status, "IN_PROGRESS", "IN_PROGRESS"),
}


# ---- 表单（扫码 + 手工 + 确认）----
class ScanForm(forms.Form):
    payload = forms.CharField(label="扫描/粘贴内容", max_length=200)


class ManualForm(forms.Form):
    line_id = forms.IntegerField(label="行ID", min_value=1, max_value=2**63 - 1)
    qty = forms.DecimalField(
        label="数量", max_digits=18, decimal_places=3, min_value=Decimal("0.001")
    )
    lot_no = forms.CharField(label="批次", max_length=40, required=False)
    expiry_date = forms.DateField(
        label="效期", required=False, input_formats=["%Y-%m-%d", "%Y%m%d"]
    )
    serial_no = forms.CharField(label="序列号", max_length=60, required=False)
    location_id = forms.IntegerField(label="库位ID", required=False)
    to_location_id = forms.IntegerField(label="目标库位ID", required=False)

    def clean_qty(self):
        q = self.cleaned_data["qty"]
        return q.quantize(Decimal(1).scaleb(-self.fields["qty"].decimal_places))


class OutboundWorkForm(ManualForm):
    qty = forms.DecimalField(
        label="数量", max_digits=19, decimal_places=4, min_value=Decimal("0.0001")
    )


class ConfirmForm(forms.Form):
    confirm = forms.BooleanField(required=True)


# ---- 会话存储 ----
def _session_bucket(request: HttpRequest, task_id: int) -> Dict[str, Any]:
    store = request.session.setdefault(SESSION_KEY, {})
    return store.setdefault(str(task_id), {})


def _is_wh_operator(user) -> bool:
    return bool(
        getattr(user, "is_superuser", False) or user.has_perm("tasking.claim_task_as_wh_operator")
    )


def _is_wh_manager(user) -> bool:
    return bool(
        getattr(user, "is_superuser", False) or user.has_perm("tasking.taskconfirm_as_wh_manager")
    )


def _assisted_task_queryset(qs):
    return assisted_task_queryset(qs)


def _scope_task_queryset(qs, user, *, endpoint: str):
    strict_qs = strict_pick_queryset(qs, user)
    if legacy_authz_mode() == "enforce" or is_assisted_operator(user):
        return strict_qs

    assisted_base = _assisted_task_queryset(qs)
    assisted_scoped = strict_pick_queryset(assisted_base, user)
    standard_base = qs.exclude(pk__in=assisted_base.order_by().values("pk"))
    standard_scoped = strict_pick_queryset(standard_base, user)
    visible_standard = apply_legacy_scope(
        base_qs=standard_base,
        scoped_qs=standard_scoped,
        user=user,
        endpoint=endpoint,
    )
    return qs.filter(
        Q(pk__in=visible_standard.order_by().values("pk"))
        | Q(pk__in=assisted_scoped.order_by().values("pk"))
    )


def _scope_line_queryset(qs, user, *, endpoint: str):
    task_ids = _scope_task_queryset(WmsTask.objects.all(), user, endpoint=endpoint).values("pk")
    return qs.filter(task_id__in=task_ids)


def _is_assisted_task(task) -> bool:
    if get_assisted_order_for_task(task) is not None:
        return True
    return _assisted_task_queryset(WmsTask.objects.filter(pk=task.pk)).exists()


def _task_action_allowed(user, task, *, endpoint: str, manager_allowed: bool = False) -> bool:
    allowed = _is_wh_operator(user) or (manager_allowed and _is_wh_manager(user))
    if allowed and strict_pick_queryset(WmsTask.objects.filter(pk=task.pk), user).exists():
        return True
    if _is_assisted_task(task):
        return False
    try:
        require_legacy_action(
            user=user,
            allowed=False,
            endpoint=endpoint,
            reason="需要仓库操作权限",
        )
    except PermissionDenied:
        return False
    return True


# ---- 工具 ----
def parse_payload(raw: str) -> Dict[str, Any]:
    """支持 L/Q/LOT/EXP/SER/LOC/TOLOC/FROMLOC 扫码字段。"""
    if not raw:
        return {}
    parts = [p.strip() for p in raw.replace(" ", ";").split(";") if p.strip()]
    data: Dict[str, Any] = {"qty": "1"}
    for p in parts:
        up = p.upper()
        if up.startswith("L") and up[1:].isdigit():
            data["line_id"] = int(up[1:])
        elif up.startswith("Q"):
            data["qty"] = p[1:]
        elif up.startswith("LOT:"):
            data["lot_no"] = p[4:]
        elif up.startswith("EXP:"):
            data["expiry_date"] = p[4:]
        elif up.startswith("SER:"):
            data["serial_no"] = p[4:]
        elif up.startswith("LOC:") and p[4:].isdigit():
            data["location_id"] = int(p[4:])
        elif up.startswith("TOLOC:") and p[6:].isdigit():
            data["to_location_id"] = int(p[6:])
        elif up.startswith("FROMLOC:") and p[8:].isdigit():
            data["location_id"] = int(p[8:])  # 兼容写法：FROMLOC 作为来源库位
    return data


def _get_task_or_404(
    request: HttpRequest,
    pk: int,
    *,
    endpoint: str = "console.op.task_detail",
) -> WmsTask:
    return get_object_or_404(
        _scope_task_queryset(
            WmsTask.objects.select_related("owner", "warehouse"),
            request.user,
            endpoint=endpoint,
        ),
        pk=pk,
    )


def _get_line_or_404(request: HttpRequest, line_id: int, *, endpoint: str) -> WmsTaskLine:
    return get_object_or_404(
        _scope_line_queryset(
            WmsTaskLine.objects.select_related("task", "product"),
            request.user,
            endpoint=endpoint,
        ),
        pk=line_id,
    )


def _add_to_bucket(
    task: WmsTask, bucket: Dict[str, Any], payload: Dict[str, Any]
) -> Tuple[bool, str]:
    work = task.task_type in outbound_work.TYPES
    form = OutboundWorkForm(payload) if work else ManualForm(payload)
    if not form.is_valid():
        places = "四" if work else "三"
        return False, f"请检查行号、数量和可选字段，数量须为正数且最多{places}位小数。"
    data = form.cleaned_data
    line_id = data.pop("line_id")
    qty = data.pop("qty")
    lines = task.lines.filter(pk=line_id)
    if work:
        if task.status not in outbound_work.ACTIVE:
            return False, "该任务已结束，无法继续录入。"
        lines = lines.exclude(status__in=["CANCELLED", "COMPLETED"])
    if not lines.exists():
        return False, f"任务中没有可录入的行 {line_id}。"

    # Django's JSON session serializer cannot store Decimal or date instances.
    if data["expiry_date"]:
        data["expiry_date"] = data["expiry_date"].isoformat()
    fields = {k: v for k, v in data.items() if v not in (None, "")}
    entry = bucket.get(str(line_id), {})
    if work:
        if entry and fields != {k: v for k, v in entry.items() if k in data}:
            return False, "同一行的批次、效期、序列或库位不同，请先保存或清空暂存。"
        # Replays of a saved draft must keep its identifier, even after a lost reply.
        fields["client_seq"] = uuid4().hex
    total = Decimal(entry.get("qty", "0")) + qty
    amount = pick_quantity_text(total) if work else format(total, "f")
    bucket[str(line_id)] = {**entry, **fields, "qty": amount}
    return True, f"L{line_id} +{qty} 已暂存"


# ---- 每类任务的保存策略 ----
SaveResult = Tuple[int, List[str]]  # (成功行数, 消息)


def _save_receive(task: WmsTask, bucket: Dict[str, Any], request: HttpRequest) -> SaveResult:
    """收货：调用 save_receiving_snapshot（幂等覆盖“未过账快照”）。"""
    ok, msgs = 0, []
    for line_id_str, e in bucket.items():
        line_id = int(line_id_str)
        try:
            line = WmsTaskLine.objects.only("id", "task_id").get(pk=line_id, task_id=task.id)
        except WmsTaskLine.DoesNotExist:
            msgs.append(f"行{line_id}不属于任务{task.id}")
            continue
        item = {
            "product": getattr(line, "product", None),  # 服务层可用 line 识别 product
            "location": None,  # 如需，可由 e['location_id'] 查询后传入
            "lot_no": e.get("lot_no"),
            "expiry_date": date.fromisoformat(e["expiry_date"]) if e.get("expiry_date") else None,
            "serial": e.get("serial_no"),
            "qty": Decimal(e.get("qty") or 0),
        }
        tasking_services.save_receiving_snapshot(
            line_id, [item], operator=request.user, source="WEB"
        )
        ok += 1
    return ok, msgs


def _save_via_scan_task(task: WmsTask, bucket: Dict[str, Any], request: HttpRequest) -> SaveResult:
    """上架/拣货/复核：统一走 scan_task；from/to/lot/serial/expiry 由服务层解释。"""
    ok, msgs = 0, []
    for line_id_str, e in bucket.items():
        line_id = int(line_id_str)
        try:
            WmsTaskLine.objects.only("id", "task_id").get(pk=line_id, task_id=task.id)
        except WmsTaskLine.DoesNotExist:
            msgs.append(f"行{line_id}不属于任务{task.id}")
            continue
        item = {
            "qty": Decimal(e.get("qty") or 0),
            "lot_no": e.get("lot_no"),
            "expiry_date": date.fromisoformat(e["expiry_date"]) if e.get("expiry_date") else None,
            "serial": e.get("serial_no"),
            "location_id": e.get("location_id"),  # 来源库位（如拣货/复核）
            "to_location_id": e.get("to_location_id"),  # 目标库位（如上架/移库）
        }
        tasking_services.scan_task(
            task_line_id=line_id, items=[item], operator=request.user, source="WEB"
        )
        ok += 1
    return ok, msgs


@transaction.atomic
def _save_outbound(task: WmsTask, bucket: Dict[str, Any], request: HttpRequest) -> SaveResult:
    """Claim and record the entire draft or roll back every line and the claim."""
    if not bucket:
        return 0, []
    task = outbound_work.begin(request, task)
    for line_id, fields in bucket.items():
        outbound_work.record(request.user, task, {**fields, "line_id": int(line_id)}, source="WEB")
    return len(bucket), []


# ---- 任务类型 -> 面板与保存函数 映射 ----
@dataclass
class OpHandler:
    slug: str
    panel_tpl: str
    save_snapshot: Callable[[WmsTask, Dict[str, Any], HttpRequest], SaveResult]
    parse_hint: str = PARSE_HINT


HANDLERS: Dict[str, OpHandler] = {
    WmsTask.TaskType.RECEIVE: OpHandler("receive", "console/op/panels/receive.html", _save_receive),
    WmsTask.TaskType.PUTAWAY: OpHandler(
        "putaway", "console/op/panels/putaway.html", _save_via_scan_task
    ),
    WmsTask.TaskType.PICK: OpHandler("pick", "console/op/panels/pick.html", _save_via_scan_task),
    WmsTask.TaskType.REVIEW: OpHandler(
        "review", "console/op/panels/review.html", _save_via_scan_task
    ),
    WmsTask.TaskType.PACK: OpHandler("pack", "console/op/panels/pack.html", _save_outbound),
    WmsTask.TaskType.DISPATCH: OpHandler(
        "dispatch", "console/op/panels/dispatch.html", _save_outbound
    ),
}


# ---- CBV：列表页 ----
class OpTaskListView(LoginRequiredMixin, ListView):
    model = WmsTask
    template_name = "console/op/task_list.html"
    paginate_by = 30
    extra_context = {"task_types": [(kind, kind.label) for kind in HANDLERS]}

    def get_queryset(self):
        qs = (
            WmsTask.objects.select_related("warehouse", "owner")
            .filter(task_type__in=HANDLERS.keys(), status__in=ALLOWED_STATUSES)
            .order_by("-id")
        )
        t = self.request.GET.get("type")
        w = self.request.GET.get("warehouse")
        o = self.request.GET.get("owner")
        if t:
            qs = qs.filter(task_type=t)
        for field, value in (("warehouse_id", w), ("owner_id", o)):
            if value:
                if not value.isdecimal() or len(value) > 19:
                    return qs.none()
                qs = qs.filter(**{field: value})
        return _scope_task_queryset(
            qs,
            self.request.user,
            endpoint="console.op.task_list",
        )


# ---- CBV：通用任务页 ----
class OpTaskDetailView(LoginRequiredMixin, DetailView):
    model = WmsTask
    template_name = "console/op/task_detail.html"

    def get_template_names(self):
        if self.object.task_type in outbound_work.TYPES:
            return ["console/op/outbound_work.html"]
        return super().get_template_names()

    def get_object(self, queryset=None):
        return _get_task_or_404(self.request, self.kwargs["pk"])

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        task: WmsTask = ctx["object"]
        handler = HANDLERS.get(task.task_type)
        bucket = _session_bucket(self.request, task.id)
        ctx.update(
            {
                "handler": handler,
                "session_items": bucket,
                "scan_form": ScanForm(),
                "manual_form": (
                    OutboundWorkForm() if task.task_type in outbound_work.TYPES else ManualForm()
                ),
                "confirm_form": ConfirmForm(),
                "parse_hint": handler.parse_hint if handler else PARSE_HINT,
                "lines": WmsTaskLine.objects.only("id").filter(task_id=task.id).order_by("id"),
                # ↓↓↓ 新增：用于预填手工录入的行ID
                "focus_line_id": self.request.GET.get("line") or "",
            }
        )
        if task.task_type in outbound_work.TYPES:
            lines = (
                task.lines.exclude(status="CANCELLED")
                .select_related("product__base_uom", "from_location")
                .order_by("id")
            )
            ctx["lines"] = lines
            ctx["active"] = task.status in outbound_work.ACTIVE
            ctx["can_finish"] = (
                bool(lines)
                and not bucket
                and all(line.qty_plan == line.qty_done > 0 for line in lines)
            )
            if task.task_type == "PACK" and task.status == "COMPLETED":
                ctx["dispatch"] = _scope_task_queryset(
                    WmsTask.objects.filter(
                        task_type="DISPATCH",
                        source_pk=task.source_pk,
                        task_group_no=task.task_no,
                        owner_id=task.owner_id,
                        warehouse_id=task.warehouse_id,
                        status__in=outbound_work.ACTIVE,
                    ),
                    self.request.user,
                    endpoint="console.op.task_detail",
                ).first()
        return ctx


def _session_response(request, task, message, ok=False):
    if task.task_type in outbound_work.TYPES and not request.headers.get("HX-Request"):
        (messages.success if ok else messages.error)(request, message)
        return redirect("op:task_detail", pk=task.pk)
    return render(
        request,
        "console/op/_session_items.html",
        {
            "task": task,
            "session_items": _session_bucket(request, task.pk),
            "message": message,
            "ok": ok,
        },
    )


def _stage(request, task, payload):
    ok, msg = _add_to_bucket(task, _session_bucket(request, task.pk), payload)
    if ok:
        request.session.modified = True
    return _session_response(request, task, msg, ok)


def _work_error(exc):
    detail = exc.detail
    if isinstance(detail, dict):
        detail = next(iter(detail.values()))
    return str(detail[0] if isinstance(detail, list) else detail)


# ---- 交互端点（HTMX）----
class OpScanView(LoginRequiredMixin, View):
    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        task = _get_task_or_404(request, pk, endpoint="console.op.scan")
        if not _task_action_allowed(request.user, task, endpoint="console.op.scan"):
            return HttpResponseForbidden("需要仓库操作权限")
        form = ScanForm(request.POST)
        if not form.is_valid():
            return _session_response(request, task, "请扫描或输入行号和数量。")
        return _stage(request, task, parse_payload(form.cleaned_data["payload"]))


class OpManualView(LoginRequiredMixin, View):
    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        task = _get_task_or_404(request, pk, endpoint="console.op.manual")
        if not _task_action_allowed(request.user, task, endpoint="console.op.manual"):
            return HttpResponseForbidden("需要仓库操作权限")
        return _stage(request, task, request.POST)


class OpSaveSnapshotView(LoginRequiredMixin, View):
    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        task = _get_task_or_404(request, pk, endpoint="console.op.save_snapshot")
        if not _task_action_allowed(
            request.user,
            task,
            endpoint="console.op.save_snapshot",
        ):
            return HttpResponseForbidden("需要仓库操作权限")
        if not ConfirmForm(request.POST).is_valid():
            return _session_response(request, task, "请勾选确认保存")
        handler = HANDLERS.get(task.task_type)
        if not handler:
            return _session_response(request, task, f"未注册的任务类型：{task.task_type}")
        bucket = _session_bucket(request, task.id)
        try:
            ok_count, msgs = handler.save_snapshot(task, bucket, request)
        except APIException as exc:
            return _session_response(request, task, _work_error(exc))
        if task.task_type in outbound_work.TYPES:
            if not ok_count:
                return _session_response(request, task, "没有待保存的数量。")
            bucket.clear()
            request.session.modified = True
            return _session_response(request, task, f"已保存 {ok_count} 行，已更新完成数量。", True)
        msg = f"已保存 {ok_count} 行快照" + (("；" + "；".join(msgs)) if msgs else "")
        return _session_response(request, task, msg, True)


class OpPostView(LoginRequiredMixin, View):
    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        task = _get_task_or_404(request, pk, endpoint="console.op.post")
        if not _task_action_allowed(
            request.user,
            task,
            endpoint="console.op.post",
            manager_allowed=True,
        ):
            return HttpResponseForbidden("需要仓库操作权限")
        work = task.task_type in outbound_work.TYPES
        if not ConfirmForm(request.POST).is_valid():
            return _session_response(request, task, "请勾选确认完工" if work else "请勾选确认过账")
        if work:
            if _session_bucket(request, task.pk):
                return _session_response(request, task, "请先保存或清空暂存明细。")
            try:
                task = outbound_work.finish(request, task)
            except APIException as exc:
                return _session_response(request, task, _work_error(exc))
            return _session_response(request, task, f"{task.get_task_type_display()}已完成。", True)
        try:
            tasking_services._run_posting_handler(task.id, by_user=request.user, note="操作台过账")
            msg, ok = "过账成功", True
        except Exception as e:
            msg, ok = f"过账失败：{e}", False
        return _session_response(request, task, msg, ok)


class OpClearView(LoginRequiredMixin, View):
    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        task = _get_task_or_404(request, pk, endpoint="console.op.clear")
        if not _task_action_allowed(request.user, task, endpoint="console.op.clear"):
            return HttpResponseForbidden("需要仓库操作权限")
        store = request.session.get(SESSION_KEY, {})
        if str(pk) in store:
            store[str(pk)] = {}
            request.session.modified = True
        return _session_response(request, task, "已清空暂存", True)


def _allowed_wh_ids_for(user) -> set[int]:
    if getattr(user, "is_superuser", False):
        return set(Warehouse.objects.values_list("id", flat=True))
    return set(AccessScope.for_user(user).warehouse_ids)


class OpLineListView(LoginRequiredMixin, TemplateView):
    """
    合并“我负责的”和“可抢单”的任务行到一张表：
    - is_mine: 我在该行有活动指派或我在该任务有头级活动指派
    - is_claimable: 任务=RELEASED 且任务没有任何活动指派
    支持 GET ?scope=all|mine|claimable
    """

    template_name = "console/op/line_list.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        allowed_wh = _allowed_wh_ids_for(user)
        scope = (self.request.GET.get("scope") or "all").lower()
        logger.debug(
            "console.op_line_list.begin user_id=%s allowed_wh=%s scope=%s",
            getattr(user, "id", None),
            sorted(allowed_wh),
            scope,
        )
        if not allowed_wh:
            ctx.update(
                {"lines": [], "scope": scope, "totals": {"all": 0, "mine": 0, "claimable": 0}}
            )
            return ctx

        # 子查询：活动指派
        active_assign_task_any = TaskAssignment.objects.filter(
            task_id=OuterRef("task_id"), finished_at__isnull=True
        )

        active_assign_task_for_me = active_assign_task_any.filter(assignee=user)
        active_assign_line_for_me = TaskAssignment.objects.filter(
            line_id=OuterRef("id"), finished_at__isnull=True, assignee=user
        )

        base = (
            WmsTaskLine.objects.select_related("task", "product", "from_location", "to_location")
            .filter(task__warehouse_id__in=allowed_wh)
            .exclude(status=WmsTaskLine.Status.CANCELLED)
        )
        base = _scope_line_queryset(
            base,
            user,
            endpoint="console.op.line_list",
        )

        # 先注入三个布尔注解
        qs = (
            base.annotate(
                _mine_line=Exists(active_assign_line_for_me),
                _mine_task_head=Exists(active_assign_task_for_me.filter(line__isnull=True)),
                _any_assign=Exists(active_assign_task_any),
            ).annotate(
                is_mine=Case(
                    When(_mine_line=True, then=Value(True)),
                    When(_mine_task_head=True, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                ),
                is_claimable=Case(
                    When(
                        Q(task__status=WmsTask.Status.RELEASED) & Q(_any_assign=False),
                        then=Value(True),
                    ),
                    default=Value(False),
                    output_field=BooleanField(),
                ),
            )
            # 只保留“我负责”或“可抢”的行
            .filter(Q(is_mine=True) | Q(is_claimable=True))
        )

        # 统计总数（供顶部筛选显示）
        totals = {
            "all": qs.count(),
            "mine": qs.filter(is_mine=True).count(),
            "claimable": qs.filter(is_claimable=True).count(),
        }

        # 按 scope 过滤
        if scope == "mine":
            qs = qs.filter(is_mine=True)
        elif scope == "claimable":
            qs = qs.filter(is_claimable=True)

        # 排序：我负责的优先，然后按 id 倒序
        qs = qs.order_by("-is_mine", "-id")
        # qs = WmsTaskLine.objects.all()
        logger.debug(
            "console.op_line_list.completed user_id=%s scope=%s count=%s",
            getattr(user, "id", None),
            scope,
            qs.count(),
        )

        ctx.update(
            {
                "lines": qs,
                "scope": scope,
                "totals": totals,
            }
        )
        return ctx


class OpLineDetailRedirectView(LoginRequiredMixin, View):
    """
    行级数据录入 → 复用现有任务详情页：
    将用户带到 op:task_detail，并携带 ?line=<line_id>，以便预填“手工录入”的行号。
    """

    def get(self, request, line_id: int):
        line = _get_line_or_404(
            request,
            line_id,
            endpoint="console.op.line_detail_redirect",
        )
        url = f"{reverse('op:task_detail', args=[line.task_id])}?line={line.id}"
        return redirect(url)


class OpLineClaimView(LoginRequiredMixin, View):
    """抢单（按任务维度）：行所在的任务必须处于 RELEASED，且任务上没有活动指派。"""

    def post(self, request, line_id: int):
        user = request.user
        allowed_wh = _allowed_wh_ids_for(user)
        line = _get_line_or_404(request, line_id, endpoint="console.op.line_claim")
        task = line.task
        if not _task_action_allowed(user, task, endpoint="console.op.line_claim"):
            return HttpResponseForbidden("需要仓库操作权限")
        try:
            tasking_services.claim_task(
                task, by_user=user, allowed_wh_ids=allowed_wh, to_status=WmsTask.Status.IN_PROGRESS
            )
            messages.success(request, f"已抢到任务 {task.task_no}。")
        except Exception as e:
            messages.error(request, f"抢单失败：{e}")
        return redirect(reverse("op:line_list"))


class OpLineUnclaimView(LoginRequiredMixin, View):
    """放回（按任务维度）：把当前用户的活动指派完成（finished_at），可回退任务状态到 RELEASED。"""

    def post(self, request, line_id: int):
        user = request.user
        allowed_wh = _allowed_wh_ids_for(user)
        line = _get_line_or_404(request, line_id, endpoint="console.op.line_unclaim")
        task = line.task
        if not _task_action_allowed(user, task, endpoint="console.op.line_unclaim"):
            return HttpResponseForbidden("需要仓库操作权限")
        try:
            tasking_services.unclaim_task(
                task,
                by_user=user,
                allowed_wh_ids=allowed_wh,
                back_to_status=WmsTask.Status.RELEASED,
            )
            messages.success(request, f"已放回任务 {task.task_no}。")
        except Exception as e:
            messages.error(request, f"放回失败：{e}")
        return redirect(reverse("op:line_list"))


def _extra_model_for(task_type: str):
    """
    约定：RECEIVE -> ReceiveLineExtra, PUTAWAY -> PutawayLineExtra, PICK -> PickLineExtra ...
    在 app 'tasking' 中动态查找；找不到则返回 None。
    """
    if not task_type:
        return None
    want = f"{task_type.title()}LineExtra"
    try:
        tasking_app = apps.get_app_config("tasking")
    except LookupError:
        return None
    for mdl in tasking_app.get_models():
        if mdl.__name__.lower() == want.lower():
            return mdl
    return None


# === 字段白名单（按需再调）===


def _line_form_fields(task_type: str) -> list[str] | None:
    """
    WmsTaskLine 可编辑字段白名单：
    - 返回 None 表示退回“自动生成”（不限制字段）
    - 这里只给出常见的安全小集合，避免把外键/状态/审计等露出来
    """
    common = ["qty_done", "remark"]  # 通用：已执行数量 + 备注
    per_type = {
        "RECEIVE": common,  # 收货：通常行本身只需要 qty_done/remark，其它在 extra
        "PUTAWAY": common,
        "PICK": common,
        "REVIEW": common,
        "PACK": common,
        "LOAD": common,
        "DISPATCH": common,
        "REPLEN": common,
        "RELOC": common,
        "COUNT": common,
        "QC": common,
        "ADJUST": common,
    }
    return per_type.get((task_type or "").upper(), common)


def _extra_form_fields(extra_model_name: str) -> list[str] | None:
    """
    *LineExtra 可编辑字段白名单：
    - 入库 ReceiveLineExtra：批次/效期/三段数/原因/上游容器
    - 其他类型若未配置，则返回 None（退回自动生成）
    """
    return {
        "ReceiveLineExtra": [
            "from_lpn",
            "lot_no",
            "mfg_date",
            "exp_date",
            "qty_ok",
            "qty_damage",
            "qty_reject",
            "damage_reason_code",
            "reject_reason_code",
        ],
        # 需要时再补：比如 PutawayLineExtra / PickLineExtra 等
        # "PutawayLineExtra": [...],
        # "PickLineExtra":    [...],
    }.get(extra_model_name, None)


def _exclude_fields(model_cls, extra_exclude=()):
    """根据存在与否排除常见外键/审计字段，避免自创字段名。"""
    cands = {
        "id",
        "line",
        "task",
        "owner",
        "warehouse",
        "created_at",
        "updated_at",
        "created_by",
        "updated_by",
    }
    cands |= set(extra_exclude)
    present = {f.name for f in model_cls._meta.get_fields() if hasattr(f, "name")}
    return [n for n in cands if n in present]


class OpLineEditView(LoginRequiredMixin, View):
    template_name = "console/op/line_edit.html"

    def _check_wh(self, user, line) -> bool:
        allowed = _allowed_wh_ids_for(user)
        if getattr(user, "is_superuser", False):
            return True
        return bool(allowed and line.task.warehouse_id in allowed)

    def get(self, request, line_id: int):
        line = _get_line_or_404(request, line_id, endpoint="console.op.line_edit")
        if not self._check_wh(request.user, line):
            return HttpResponseForbidden("无权限")

        if line.task.task_type in outbound_work.TYPES:
            return redirect(f"{reverse('op:task_detail', args=[line.task_id])}?line={line.id}")

        # —— 行表单（白名单）——
        lf = _line_form_fields(line.task.task_type)
        LineForm = (
            modelform_factory(WmsTaskLine, fields=lf)
            if lf
            else modelform_factory(
                WmsTaskLine,
                exclude=_exclude_fields(WmsTaskLine, extra_exclude={"product", "task", "status"}),
            )
        )
        line_form = LineForm(instance=line, prefix="line")

        # —— 唯一的 *LineExtra ——
        ExtraModel = _extra_model_for(line.task.task_type)
        extra_form, extra_model_name = None, None
        if ExtraModel:
            ef = _extra_form_fields(ExtraModel.__name__)
            ExtraForm = (
                modelform_factory(ExtraModel, fields=ef)
                if ef
                else modelform_factory(ExtraModel, exclude=_exclude_fields(ExtraModel))
            )
            extra_inst = ExtraModel.objects.filter(line_id=line.id).first()
            extra_form = ExtraForm(instance=extra_inst, prefix="extra")
            extra_model_name = ExtraModel.__name__

        return render(
            request,
            self.template_name,
            {
                "line": line,
                "line_form": line_form,
                "extra_form": extra_form,
                "extra_model_name": extra_model_name,
                "task": line.task,
                "back_to_task_url": (
                    f"{reverse('op:task_detail', args=[line.task_id])}" f"?line={line.id}"
                ),
                "back_to_list_url": reverse("op:line_list"),
            },
        )

    def post(self, request, line_id: int):
        line = _get_line_or_404(request, line_id, endpoint="console.op.line_edit")
        if not self._check_wh(request.user, line):
            return HttpResponseForbidden("无权限")
        if not _task_action_allowed(
            request.user,
            line.task,
            endpoint="console.op.line_edit",
            manager_allowed=True,
        ):
            return HttpResponseForbidden("需要仓库操作权限")

        if line.task.task_type in outbound_work.TYPES:
            return HttpResponseForbidden("请从任务页按行录入打包或发运数量。")

        # 构建两个表单（同一个 <form> 提交，前缀区分）
        lf = _line_form_fields(line.task.task_type)
        LineForm = (
            modelform_factory(WmsTaskLine, fields=lf)
            if lf
            else modelform_factory(
                WmsTaskLine,
                exclude=_exclude_fields(WmsTaskLine, extra_exclude={"product", "task", "status"}),
            )
        )
        line_form = LineForm(request.POST, request.FILES, instance=line, prefix="line")

        ExtraModel = _extra_model_for(line.task.task_type)
        extra_form, extra_model_name = None, None
        if ExtraModel:
            ef = _extra_form_fields(ExtraModel.__name__)
            ExtraForm = (
                modelform_factory(ExtraModel, fields=ef)
                if ef
                else modelform_factory(ExtraModel, exclude=_exclude_fields(ExtraModel))
            )
            instance = ExtraModel.objects.filter(line_id=line.id).first() or ExtraModel(line=line)
            extra_form = ExtraForm(request.POST, request.FILES, instance=instance, prefix="extra")
            extra_model_name = ExtraModel.__name__

        all_valid = line_form.is_valid() and (extra_form.is_valid() if extra_form else True)
        if all_valid:
            with transaction.atomic():
                line_form.save()
                if extra_form:
                    extra_form.save()
            messages.success(request, "已保存：行信息与扩展信息。")
            return redirect(request.path)  # 或改为 back_to_task_url
        else:
            messages.error(request, "保存失败：请检查标红字段。")
            return render(
                request,
                self.template_name,
                {
                    "line": line,
                    "line_form": line_form,
                    "extra_form": extra_form,
                    "extra_model_name": extra_model_name,
                    "task": line.task,
                    "back_to_task_url": (
                        f"{reverse('op:task_detail', args=[line.task_id])}" f"?line={line.id}"
                    ),
                    "back_to_list_url": reverse("op:line_list"),
                },
            )
