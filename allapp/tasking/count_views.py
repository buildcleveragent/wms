from __future__ import annotations

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from allapp.accounts.access import AccessScope
from allapp.core.choices import ZoneType
from allapp.tasking import count_excel, count_results_excel, counting
from allapp.tasking.count_history import PostedCounts
from allapp.tasking.count_inventory import SNAPSHOT_KEY
from allapp.tasking.count_options import can_manage_count, count_options, count_scope_details
from allapp.tasking.count_policy import (
    COUNT_PENDING_REVIEW,
    COUNT_WORK_STATUSES,
    can_operate_count,
    hide_count_book,
    visible_count_tasks,
)
from allapp.tasking.models import WmsTask, WmsTaskLine


class CountContextSerializer(serializers.Serializer):
    owner_id = serializers.IntegerField(min_value=1)
    warehouse_id = serializers.IntegerField(min_value=1)


class CountTaskCreateSerializer(CountContextSerializer):
    scope = serializers.ChoiceField(choices=["ALL", "ZONE", "LOC", "SKU", "EXCEL"], default="ALL")
    subwarehouse_id = serializers.IntegerField(required=False, allow_null=True)
    zone_type = serializers.ChoiceField(choices=ZoneType.choices, required=False, allow_null=True)
    location_id = serializers.IntegerField(required=False, allow_null=True)
    location_prefix = serializers.CharField(required=False, allow_blank=True)
    product_id = serializers.IntegerField(required=False, allow_null=True)
    batch_no = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    exclude_zero_onhand = serializers.BooleanField(default=False)
    max_lines = serializers.IntegerField(default=1000, min_value=1, max_value=10000)
    blind = serializers.BooleanField(default=True)
    recount_threshold = serializers.DecimalField(max_digits=14, decimal_places=4, default=0)
    preview_token = serializers.CharField(required=False, max_length=100000)
    confirm_skip = serializers.BooleanField(default=False)
    task_remark = serializers.CharField(required=False, allow_blank=True, max_length=200)


class CountRecordSerializer(serializers.Serializer):
    line_id = serializers.IntegerField()
    qty_counted = serializers.DecimalField(max_digits=18, decimal_places=4, min_value=0)
    client_seq = serializers.CharField(max_length=100)
    barcode = serializers.CharField(required=False, allow_blank=True, max_length=128)
    device_id = serializers.CharField(required=False, allow_blank=True, max_length=64)


class CountDecisionSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, max_length=200)


class CountTaskSerializer(serializers.ModelSerializer):
    owner_name = serializers.CharField(source="owner.name", read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    round_no = serializers.IntegerField(source="counttaskextra.round_no", read_only=True)
    blind = serializers.BooleanField(source="counttaskextra.blind", read_only=True)
    scope = serializers.SerializerMethodField()
    has_active_assignment = serializers.SerializerMethodField()
    assigned_to_me = serializers.SerializerMethodField()
    can_record = serializers.SerializerMethodField()
    can_claim = serializers.SerializerMethodField()

    class Meta:
        model = WmsTask
        fields = [
            "id",
            "task_no",
            "task_group_no",
            "status",
            "review_status",
            "posting_status",
            "owner_id",
            "owner_name",
            "warehouse_id",
            "warehouse_name",
            "scope",
            "blind",
            "round_no",
            "has_active_assignment",
            "assigned_to_me",
            "can_record",
            "can_claim",
            "remark",
            "released_at",
            "finished_at",
        ]

    def get_scope(self, obj):
        extra = getattr(obj, "counttaskextra", None)
        if extra and (extra.scope_payload or {}).get("excel_items"):
            return "EXCEL"
        return extra.scope if extra else None

    def _active_assignments(self, obj):
        return obj.assignments.filter(finished_at__isnull=True, line__isnull=True)

    def get_has_active_assignment(self, obj):
        return self._active_assignments(obj).exists()

    def get_assigned_to_me(self, obj):
        request = self.context.get("request")
        return bool(
            request and self._active_assignments(obj).filter(assignee=request.user).exists()
        )

    def get_can_record(self, obj):
        request = self.context.get("request")
        if (
            not request
            or not can_operate_count(request.user)
            or obj.status not in {WmsTask.Status.RELEASED, WmsTask.Status.IN_PROGRESS}
        ):
            return False
        if can_manage_count(request.user):
            return True
        return self._active_assignments(obj).filter(assignee=request.user).exists()

    def get_can_claim(self, obj):
        request = self.context.get("request")
        return bool(
            request
            and can_operate_count(request.user)
            and obj.status == WmsTask.Status.RELEASED
            and not self._active_assignments(obj).exclude(assignee=request.user).exists()
        )


class CountLineSerializer(serializers.ModelSerializer):
    product_sku = serializers.CharField(source="product.sku", read_only=True)
    product_name = serializers.CharField(source="product.name", read_only=True)
    brand_model = serializers.CharField(source="product.brand_model", read_only=True)
    product_display_name = serializers.CharField(source="product.display_name", read_only=True)
    product_spec = serializers.CharField(source="product.spec", read_only=True)
    product_code = serializers.CharField(source="product.code", read_only=True)
    unit_barcode = serializers.CharField(source="product.unit_barcode", read_only=True)
    carton_barcode = serializers.CharField(source="product.carton_barcode", read_only=True)
    gtin = serializers.CharField(source="product.gtin", read_only=True)
    location_code = serializers.CharField(source="from_location.code", read_only=True)
    lot_no = serializers.CharField(source="countlineextra.lot_no", read_only=True)
    exp_date = serializers.DateField(source="countlineextra.exp_date", read_only=True)
    container_no = serializers.CharField(source="countlineextra.lpn_no", read_only=True)
    production_date = serializers.CharField(
        source=f"plan_meta.{SNAPSHOT_KEY}.production_date", read_only=True, default=None
    )
    serial_no = serializers.CharField(
        source=f"plan_meta.{SNAPSHOT_KEY}.serial_no", read_only=True, default=None
    )
    carried_from_round = serializers.IntegerField(
        source="plan_meta.count_carried_from.round", read_only=True, default=None
    )
    qty_counted = serializers.DecimalField(
        source="countlineextra.qty_counted",
        max_digits=18,
        decimal_places=4,
        read_only=True,
    )
    qty_book = serializers.DecimalField(
        source="countlineextra.qty_book",
        max_digits=18,
        decimal_places=4,
        read_only=True,
    )
    qty_diff = serializers.DecimalField(
        source="countlineextra.qty_diff",
        max_digits=18,
        decimal_places=4,
        read_only=True,
    )
    count_status = serializers.CharField(source="countlineextra.count_status", read_only=True)
    countorder = serializers.CharField(source="countlineextra.countorder", read_only=True)

    class Meta:
        model = WmsTaskLine
        fields = [
            "id",
            "task_id",
            "product_id",
            "product_sku",
            "product_name",
            "brand_model",
            "product_display_name",
            "product_spec",
            "product_code",
            "unit_barcode",
            "carton_barcode",
            "gtin",
            "from_location_id",
            "location_code",
            "lot_no",
            "exp_date",
            "container_no",
            "production_date",
            "serial_no",
            "qty_counted",
            "qty_book",
            "qty_diff",
            "count_status",
            "countorder",
            "carried_from_round",
            "status",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if hide_count_book(instance.task, request.user if request else None, context=self.context):
            data.pop("qty_book", None)
            data.pop("qty_diff", None)
            data.pop("carried_from_round", None)
        return data


class CountTaskViewSet(viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = CountTaskSerializer

    def get_queryset(self):
        qs = visible_count_tasks(self.request.user).select_related(
            "owner", "warehouse", "counttaskextra"
        )
        stage = self.request.query_params.get("stage") if self.action == "list" else None
        if stage:
            stages = {
                "draft": Q(status__in=["DRAFT", "READY"]),
                "work": Q(status__in=COUNT_WORK_STATUSES),
                "review": COUNT_PENDING_REVIEW,
                "posting": Q(
                    status="COMPLETED",
                    review_status="APPROVED",
                    posting_status__in=["PENDING", "FAILED"],
                ),
            }
            if stage not in stages:
                raise serializers.ValidationError({"stage": "无效的盘点阶段。"})
            if stage != "work" and not self._manager():
                from rest_framework.exceptions import PermissionDenied

                raise PermissionDenied("无盘点管理权限。")
            qs = qs.filter(stages[stage])
        requested = self.request.query_params.getlist("status")
        if requested:
            qs = qs.filter(status__in=requested)
        elif self.action == "list" and not stage:
            qs = qs.filter(Q(status__in=COUNT_WORK_STATUSES) | COUNT_PENDING_REVIEW)
        return qs.order_by("-id")

    def _task(self, pk, *, for_update=False):
        qs = self.get_queryset()
        if for_update:
            qs = qs.select_for_update()
        return get_object_or_404(qs, pk=pk)

    def _manager(self):
        return can_manage_count(self.request.user)

    def _run(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except DjangoPermissionDenied as exc:
            from rest_framework.exceptions import PermissionDenied

            raise PermissionDenied(str(exc)) from exc
        except DjangoValidationError as exc:
            detail = (
                getattr(exc, "message_dict", None) or getattr(exc, "messages", None) or str(exc)
            )
            raise serializers.ValidationError(detail) from exc

    @action(methods=["get"], detail=False, url_path="posted-history")
    def posted_history(self, request):
        return Response(PostedCounts(request.user, request.query_params).report())

    @action(methods=["get"], detail=False, url_path="posted-history/options")
    def posted_options(self, request):
        return Response(PostedCounts(request.user, {}).options())

    @action(methods=["get"], detail=False, url_path=r"posted-history/(?P<task_id>[0-9]+)")
    def posted_detail(self, request, task_id):
        return Response(PostedCounts(request.user, request.query_params).detail(task_id))

    def list(self, request):
        data = CountTaskSerializer(
            self.get_queryset(), many=True, context={"request": request}
        ).data
        return Response(data)

    def retrieve(self, request, pk=None):
        task = self._task(pk)
        data = CountTaskSerializer(task, context={"request": request}).data
        data.update(count_scope_details(task))
        return Response(data)

    @action(methods=["get"], detail=False, url_path="options")
    def creation_options(self, request):
        return Response(count_options(request.user, request.query_params))

    def _creation_values(self, request):
        if not self._manager():
            raise PermissionDenied("无盘点创建权限。")
        if self.action == "excel_template":
            serializer = CountContextSerializer(data=request.query_params)
        else:
            serializer = CountTaskCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        if not AccessScope.for_user(request.user).allows(
            values["owner_id"], values["warehouse_id"]
        ):
            raise PermissionDenied("盘点范围超出当前用户的数据权限。")
        return values

    @action(methods=["get"], detail=False, url_path="excel-template")
    def excel_template(self, request):
        values = self._creation_values(request)
        return self._run(count_excel.template_response, **values)

    @action(methods=["post"], detail=False, url_path="excel-preview")
    def excel_preview(self, request):
        values = self._creation_values(request)
        result = self._run(count_excel.preview, request.FILES.get("file"), values, request.user)
        return Response(result)

    def create(self, request):
        values = self._creation_values(request)
        if values["scope"] == "EXCEL":
            create = count_excel.save_draft
        else:
            if values.get("preview_token"):
                raise serializers.ValidationError("导入清单只能用于 Excel 货品清单范围。")
            create = counting.create_count_task
        task, created, truncated = self._run(create, created_by=request.user, **values)
        data = CountTaskSerializer(task, context={"request": request}).data
        data.update({"created_lines": created, "truncated": truncated})
        return Response(data, status=status.HTTP_201_CREATED)

    @action(methods=["get"], detail=True)
    def lines(self, request, pk=None):
        task = self._task(pk)
        qs = (
            WmsTaskLine.objects.filter(task=task)
            .select_related(
                "task",
                "task__counttaskextra",
                "product",
                "product__brand",
                "from_location",
                "countlineextra",
            )
            .order_by("id")
        )
        return Response(CountLineSerializer(qs, many=True, context={"request": request}).data)

    @action(methods=["post"], detail=True)
    def release(self, request, pk=None):
        self._task(pk)
        task = self._run(counting.release_count_task, int(pk), by_user=request.user)
        return Response(CountTaskSerializer(task, context={"request": request}).data)

    @action(methods=["post"], detail=True)
    def claim(self, request, pk=None):
        self._task(pk)
        assignment = self._run(counting.claim_count_task, int(pk), by_user=request.user)
        return Response({"detail": "claimed", "assignment_id": assignment.id})

    @action(methods=["get"], detail=True, url_path="result-template")
    def result_template(self, request, pk=None):
        return self._run(count_results_excel.template, self._task(pk), request.user)

    @action(methods=["post"], detail=True, url_path="result-preview")
    def result_preview(self, request, pk=None):
        return Response(
            self._run(
                count_results_excel.preview, self._task(pk), request.user, request.FILES.get("file")
            )
        )

    @action(methods=["post"], detail=True, url_path="result-confirm")
    def result_confirm(self, request, pk=None):
        result = self._run(
            count_results_excel.confirm,
            self._task(pk),
            request.user,
            request.FILES.get("file"),
            request.data.get("preview_token"),
        )
        return Response(result, status=409 if result["errors"] else 200)

    @action(methods=["post"], detail=True)
    def record(self, request, pk=None):
        self._task(pk)
        serializer = CountRecordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = self._run(
            counting.record_count,
            int(pk),
            by_user=request.user,
            source="PDA",
            **serializer.validated_data,
        )
        return Response(result)

    @action(methods=["post"], detail=True)
    def submit(self, request, pk=None):
        self._task(pk)
        return Response(self._run(counting.submit_count_task, int(pk), by_user=request.user))

    @action(methods=["post"], detail=True)
    def approve(self, request, pk=None):
        self._task(pk)
        serializer = CountDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        task = self._run(
            counting.approve_count_task,
            int(pk),
            by_user=request.user,
            note=serializer.validated_data.get("note", ""),
        )
        return Response(CountTaskSerializer(task, context={"request": request}).data)

    @action(methods=["post"], detail=True)
    def reject(self, request, pk=None):
        self._task(pk)
        serializer = CountDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        task = self._run(
            counting.reject_count_task,
            int(pk),
            by_user=request.user,
            note=serializer.validated_data.get("note", ""),
        )
        return Response(CountTaskSerializer(task, context={"request": request}).data)

    @action(methods=["post"], detail=True)
    def post(self, request, pk=None):
        self._task(pk)
        serializer = CountDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(
            self._run(
                counting.post_count_task,
                int(pk),
                by_user=request.user,
                note=serializer.validated_data.get("note", ""),
            )
        )

    @action(methods=["post"], detail=True)
    def cancel(self, request, pk=None):
        self._task(pk)
        serializer = CountDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        task = self._run(
            counting.cancel_count_task,
            int(pk),
            by_user=request.user,
            note=serializer.validated_data.get("note", ""),
        )
        return Response(CountTaskSerializer(task, context={"request": request}).data)
