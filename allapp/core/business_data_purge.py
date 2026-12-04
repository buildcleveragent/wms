"""Safety-focused service for purging volatile WMS business data.

The manifest in this module is intentionally explicit.  Adding a managed model
without classifying it as preserved or purged makes the preflight fail closed.
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from dataclasses import dataclass

from django.apps import apps as django_apps
from django.db import connections, transaction

from allapp.accounts.audit import record_audit_event
from allapp.accounts.models import AuditEvent
from allapp.inventory.daily_close_storage import evidence_path, private_close_root
from allapp.inventory.models import InventoryCloseAttachment
from allapp.reports.models import OwnerArchiveJob
from allapp.reports.owner_archive_jobs import (
    archive_root,
    discard_archive_artifacts,
    owner_archive_worker_lock,
)

PURGE_MANIFEST_VERSION = "2026-11-25.2"
PURGE_BUSINESS_DATA_NEW_MANIFEST_VERSION = "2026-11-25.2"


PRESERVED_MODEL_LABELS = frozenset(
    {
        # Django schema, authorization, and audit state.
        "accounts.auditevent",
        "accounts.systemlog",
        "accounts.user",
        "accounts.user_groups",
        "accounts.user_user_permissions",
        "accounts.userrolescope",
        "admin.logentry",
        "auth.group",
        "auth.group_permissions",
        "auth.permission",
        "contenttypes.contenttype",
        # Core configuration and document numbering.
        "core.docsequence",
        "core.printconfig",
        "core.systemsetting",
        # Stable tenant and master data.
        "baseinfo.carriercompany",
        "baseinfo.customer",
        "baseinfo.dictcategory",
        "baseinfo.dictitem",
        "baseinfo.driver",
        "baseinfo.employee",
        "baseinfo.owner",
        "baseinfo.ownercustomeraddress",
        "baseinfo.ownercustomerbinding",
        "baseinfo.ownerwarehousebinding",
        "baseinfo.route",
        "baseinfo.supplier",
        "baseinfo.vehicle",
        "locations.container",
        "locations.location",
        "locations.location_product_categories",
        "locations.subwarehouse",
        "locations.warehouse",
        # Product master data, packaging, and reusable dictionaries.
        "products.brand",
        "products.product",
        "products.productbarcode",
        "products.productcategory",
        "products.productexternalidentifier",
        "products.productidentifierregistry",
        "products.productpackage",
        "products.productuom",
        "products.temperaturezone",
        "products.transferproductbinding",
        # Reusable inventory and cross-owner product configuration.
        "inventory.inventoryclosepilot",
        "inventory.ownerinventoryalertpolicy",
        "inventory.productinventoryalertpolicy",
        "outbound.ownerproductmapping",
        # Reusable billing and strategy definitions.
        "billing.billingrule",
        "billing.billingruletier",
        "billing.billingservicecontract",
        "strategies.strategy",
        "strategies.strategycategory",
        "strategies.strategylog",
        "strategies.strategyparameter",
        "strategies.strategytemplate",
        # Stable POS, sales, device, and report configuration.
        "pos.poscustomer",
        "pos.posreceiptwarehouseinfo",
        "salesapp.bizorg",
        "salesapp.channel",
        "salesapp.creditpolicy",
        "salesapp.customerchannel",
        "salesapp.minicustomeraddress",
        "salesapp.miniprogramuser",
        "salesapp.phototype",
        "salesapp.pricegroup",
        "salesapp.pricelist",
        "salesapp.saleminibanner",
        "salesapp.saleminicoupontemplate",
        "salesapp.salesperson",
        "driverapp.driverdevice",
        "driverapp.trackingdevice",
        "reports.datedim",
        "reports.operatingtarget",
        "reports.reasondim",
        "reports.tempzonedim",
    }
)


PURGED_MODEL_LABELS = frozenset(
    {
        # Login state.  JWTs remain valid until their configured expiry.
        "accounts.loginthrottlecacheentry",
        "authtoken.token",
        "sessions.session",
        "token_blacklist.blacklistedtoken",
        "token_blacklist.outstandingtoken",
        # Ephemeral product lookup and provider coordination state.
        "products.gs1lookupcache",
        "products.gs1providerratelimit",
        # Inbound.
        "inbound.arrivalcommand",
        "inbound.arrivalevent",
        "inbound.arrivalphoto",
        "inbound.customerreturn",
        "inbound.customerreturncommand",
        "inbound.customerreturnevent",
        "inbound.customerreturnline",
        "inbound.customerreturnphoto",
        "inbound.customerreturnreceipt",
        "inbound.customerreturnreceiptline",
        "inbound.inboundorder",
        "inbound.inboundorderline",
        "inbound.inboundorderreturninfo",
        "inbound.inboundreceipt",
        "inbound.inboundreceiptline",
        "inbound.lot",
        "inbound.lotwarehouse",
        "inbound.noorderreceiverequest",
        "inbound.returninspection",
        # Inventory.
        "inventory.inventoryclosescope",
        "inventory.inventorydailyclose",
        "inventory.inventoryopeningversion",
        "inventory.inventoryclosereview",
        "inventory.inventorycloseattachment",
        "inventory.inventorydetail",
        "inventory.inventoryholdbalance",
        "inventory.inventorycostadjustment",
        "inventory.inventorycostlayer",
        "inventory.inventorylayermovement",
        "inventory.inventorylayerposition",
        "inventory.inventorysnapshotdaily",
        "inventory.inventorysummary",
        "inventory.inventorytransaction",
        "inventory.postingjournal",
        "inventory.reviewdifference",
        "inventory.reviewdifferenceline",
        # Outbound.
        "outbound.assistedownershiptransfer",
        "outbound.assistedownershiptransferline",
        "outbound.assistedtransferreservation",
        "outbound.orderlinesourcelink",
        "outbound.outboundorder",
        "outbound.outboundorderextra",
        "outbound.outboundorderline",
        "outbound.returnevent",
        "outbound.returnline",
        "outbound.returnorder",
        # Task execution and scans.
        "tasking.adjustlineextra",
        "tasking.adjusttaskextra",
        "tasking.containerusage",
        "tasking.countlineextra",
        "tasking.countscopelock",
        "tasking.counttaskextra",
        "tasking.dispatchlineextra",
        "tasking.dispatchtaskextra",
        "tasking.loadlineextra",
        "tasking.loadtaskextra",
        "tasking.packlineextra",
        "tasking.packtaskextra",
        "tasking.picklineextra",
        "tasking.picktaskextra",
        "tasking.putawaylineextra",
        "tasking.putawaytaskextra",
        "tasking.qclineextra",
        "tasking.qctaskextra",
        "tasking.receivelineextra",
        "tasking.receivetaskextra",
        "tasking.reloclineextra",
        "tasking.relocationrequest",
        "tasking.relocationrequestline",
        "tasking.relocationreservation",
        "tasking.reloctaskextra",
        "tasking.replenishmentpolicy",
        "tasking.replenishmentrequest",
        "tasking.replenishlineextra",
        "tasking.replenishtaskextra",
        "tasking.reviewlineextra",
        "tasking.reviewtaskextra",
        "tasking.taskassignment",
        "tasking.taskscanlog",
        "tasking.taskstatuslog",
        "tasking.wmstask",
        "tasking.wmstaskline",
        # Billing operations and settlement.
        "billing.bill",
        "billing.billingaccrual",
        "billing.billingevent",
        "billing.billingjobrun",
        "billing.billingmetricdaily",
        "billing.billingperiod",
        "billing.billline",
        "billing.collectionactivity",
        "billing.paymentallocation",
        "billing.paymentreceipt",
        "billing.receivablecollectioncase",
        # POS operations.
        "pos.posauditlog",
        "pos.poscustomerrepayment",
        "pos.pospayment",
        "pos.pospaymentline",
        "pos.posprintlog",
        "pos.posrefund",
        "pos.posreturn",
        "pos.posreturnline",
        "pos.possale",
        "pos.possaleline",
        "pos.possaleorder",
        "pos.posshift",
        "pos.posshiftpaymentsummary",
        # Sales catalog links and business history.
        "salesapp.arledger",
        "salesapp.attendancerecord",
        "salesapp.channelproductpolicy",
        "salesapp.customerproductpolicy",
        "salesapp.customerspecialprice",
        "salesapp.expenseadvance",
        "salesapp.expensewriteoff",
        "salesapp.gpstrackpoint",
        "salesapp.merchandisingagreement",
        "salesapp.merchandisingaudit",
        "salesapp.merchandisingplan",
        "salesapp.priceitem",
        "salesapp.pricememory",
        "salesapp.promotion",
        "salesapp.promotiondiscountstep",
        "salesapp.promotiongiftitem",
        "salesapp.promotionspecialprice",
        "salesapp.rebatepayout",
        "salesapp.saleminiaftersalerequest",
        "salesapp.saleminicart",
        "salesapp.saleminicartitem",
        "salesapp.saleminicheckoutsubmission",
        "salesapp.saleminicoupon",
        "salesapp.saleminidistributionrecord",
        "salesapp.saleminiorderadjustment",
        "salesapp.saleminiordermapping",
        "salesapp.saleminipayment",
        "salesapp.saleminipaymentevent",
        "salesapp.saleminipointledger",
        "salesapp.saleminiproductreview",
        "salesapp.saleminiproductreviewimage",
        "salesapp.saleminirefund",
        "salesapp.saleproductconfig",
        "salesapp.salesorder",
        "salesapp.salesorderline",
        "salesapp.visitphoto",
        "salesapp.visitplan",
        "salesapp.visitrecord",
        # Delivery operations; device masters are preserved.
        "driverapp.deliverypresign",
        "driverapp.deliverytask",
        "driverapp.drivershift",
        "driverapp.exceptionreport",
        "driverapp.taskstop",
        "driverapp.trackingpoint",
        # Reporting warehouse and ETL state.
        "reports.aggbillingdaily",
        "reports.agginventoryaging",
        "reports.aggotifdaily",
        "reports.aggthroughputdaily",
        "reports.carrierdim",
        "reports.customerdim",
        "reports.dedupledger",
        "reports.etljobrun",
        "reports.etlwatermark",
        "reports.alertcase",
        "reports.alertcasehistory",
        "reports.bosscheckstate",
        "reports.bossreadprogress",
        "reports.businessreviewsnapshot",
        "reports.factbilling",
        "reports.factinboundline",
        "reports.factinventorysnapshotdaily",
        "reports.factinventorytxn",
        "reports.factoutboundline",
        "reports.factoutboundordersla",
        "reports.ownerarchivejob",
        "reports.ownerdim",
        "reports.productdim",
        "reports.reportsnapshot",
        "reports.supplierdim",
        "reports.taskstatesnapshotdaily",
        "reports.warehousedim",
        # Assignments can contain logical IDs for records purged above.
        "strategies.strategyassignment",
    }
)


PRODUCT_MASTER_MODEL_LABELS = frozenset(
    {
        "inventory.productinventoryalertpolicy",
        "outbound.ownerproductmapping",
        "products.product",
        "products.productbarcode",
        "products.productexternalidentifier",
        "products.productidentifierregistry",
        "products.productpackage",
        "products.transferproductbinding",
    }
)

NEW_PURGE_PRESERVED_MODEL_LABELS = frozenset(PRESERVED_MODEL_LABELS - PRODUCT_MASTER_MODEL_LABELS)
NEW_PURGE_PURGED_MODEL_LABELS = frozenset(PURGED_MODEL_LABELS | PRODUCT_MASTER_MODEL_LABELS)


EXTRA_PRESERVED_TABLES = frozenset({"django_migrations"})


class PurgeConfigurationError(RuntimeError):
    """The checked-in manifest does not classify the current model registry."""


class PurgeBlockedError(RuntimeError):
    """Database preflight found state that makes the purge unsafe."""


class PurgeLockError(RuntimeError):
    """Another purge command already owns the database advisory lock."""


@dataclass(frozen=True)
class ForeignKeyBlocker:
    child_table: str
    parent_table: str
    constraint_name: str


@dataclass(frozen=True)
class ResolvedManifest:
    preserved_tables: frozenset[str]
    purged_tables: frozenset[str]
    label_to_table: dict[str, str]

    @property
    def classified_tables(self) -> frozenset[str]:
        return self.preserved_tables | self.purged_tables


@dataclass(frozen=True)
class PurgePreflightReport:
    database_alias: str
    target: str
    manifest: ResolvedManifest
    actual_tables: frozenset[str]
    present_preserved_tables: frozenset[str]
    present_purged_tables: frozenset[str]
    missing_preserved_tables: frozenset[str]
    missing_purged_tables: frozenset[str]
    unknown_tables: frozenset[str]
    foreign_key_blockers: tuple[ForeignKeyBlocker, ...]
    estimated_rows: dict[str, int | None]

    @property
    def blocking_messages(self) -> tuple[str, ...]:
        messages = [f"未分类数据库表: {table}" for table in sorted(self.unknown_tables)]
        messages.extend(
            (f"外键阻塞: {item.child_table} -> {item.parent_table} " f"({item.constraint_name})")
            for item in self.foreign_key_blockers
        )
        return tuple(messages)


def canonical_target(connection) -> str:
    """Return the exact confirmation string for a database connection."""

    config = connection.settings_dict
    host = str(config.get("HOST") or "localhost")
    port = str(config.get("PORT") or "3306")
    name = str(config.get("NAME") or "")
    return f"{host}:{port}/{name}"


def resolve_manifest(
    apps_registry=django_apps,
    *,
    preserved_model_labels=None,
    purged_model_labels=None,
) -> ResolvedManifest:
    """Resolve model labels to tables and fail when classification drifts."""

    preserved_model_labels = frozenset(
        PRESERVED_MODEL_LABELS if preserved_model_labels is None else preserved_model_labels
    )
    purged_model_labels = frozenset(
        PURGED_MODEL_LABELS if purged_model_labels is None else purged_model_labels
    )

    overlap = preserved_model_labels & purged_model_labels
    if overlap:
        raise PurgeConfigurationError("模型同时出现在保留和清理清单: " + "、".join(sorted(overlap)))

    models_by_label = {
        model._meta.label_lower: model
        for model in apps_registry.get_models(include_auto_created=True)
        if model._meta.managed and not model._meta.proxy
    }
    registered = frozenset(models_by_label)
    declared = preserved_model_labels | purged_model_labels
    unclassified = registered - declared
    stale = declared - registered
    errors = []
    if unclassified:
        errors.append("未分类模型: " + "、".join(sorted(unclassified)))
    if stale:
        errors.append("清单包含不存在模型: " + "、".join(sorted(stale)))
    if errors:
        raise PurgeConfigurationError("；".join(errors))

    label_to_table = {label: models_by_label[label]._meta.db_table for label in sorted(registered)}
    preserved_tables = frozenset(
        {label_to_table[label] for label in preserved_model_labels} | set(EXTRA_PRESERVED_TABLES)
    )
    purged_tables = frozenset(label_to_table[label] for label in purged_model_labels)
    table_overlap = preserved_tables & purged_tables
    if table_overlap:
        raise PurgeConfigurationError(
            "数据库表同时出现在保留和清理清单: " + "、".join(sorted(table_overlap))
        )
    return ResolvedManifest(
        preserved_tables=preserved_tables,
        purged_tables=purged_tables,
        label_to_table=label_to_table,
    )


def resolve_new_purge_manifest(apps_registry=django_apps) -> ResolvedManifest:
    """Resolve the variant that also purges product master data."""

    return resolve_manifest(
        apps_registry,
        preserved_model_labels=NEW_PURGE_PRESERVED_MODEL_LABELS,
        purged_model_labels=NEW_PURGE_PURGED_MODEL_LABELS,
    )


def _actual_tables(connection) -> frozenset[str]:
    with connection.cursor() as cursor:
        table_info = connection.introspection.get_table_list(cursor)
    return frozenset(item.name for item in table_info if item.type in {"t", "p"})


def _foreign_key_blockers(
    connection,
    *,
    actual_tables: frozenset[str],
    purged_tables: frozenset[str],
) -> tuple[ForeignKeyBlocker, ...]:
    query = (
        "SELECT TABLE_NAME, REFERENCED_TABLE_NAME, CONSTRAINT_NAME "
        "FROM information_schema.KEY_COLUMN_USAGE "
        "WHERE CONSTRAINT_SCHEMA = DATABASE() "
        "AND REFERENCED_TABLE_NAME IS NOT NULL"
    )
    with connection.cursor() as cursor:
        cursor.execute(query)
        foreign_keys = cursor.fetchall()
    return tuple(
        ForeignKeyBlocker(
            child_table=str(child_table),
            parent_table=str(parent_table),
            constraint_name=str(constraint_name),
        )
        for child_table, parent_table, constraint_name in foreign_keys
        if child_table in actual_tables
        and parent_table in purged_tables
        and child_table not in purged_tables
    )


def _estimated_rows(connection) -> dict[str, int | None]:
    query = (
        "SELECT TABLE_NAME, TABLE_ROWS FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = DATABASE()"
    )
    with connection.cursor() as cursor:
        cursor.execute(query)
        return {
            str(table): (int(rows) if rows is not None else None)
            for table, rows in cursor.fetchall()
        }


def _prepare_purge(database_alias: str, manifest: ResolvedManifest) -> PurgePreflightReport:
    connection = connections[database_alias]
    if connection.vendor != "mysql":
        raise PurgeConfigurationError("purge_business_data 仅支持 MySQL。")

    actual_tables = _actual_tables(connection)
    present_preserved = manifest.preserved_tables & actual_tables
    present_purged = manifest.purged_tables & actual_tables
    unknown_tables = actual_tables - manifest.classified_tables
    blockers = _foreign_key_blockers(
        connection,
        actual_tables=actual_tables,
        purged_tables=present_purged,
    )
    return PurgePreflightReport(
        database_alias=database_alias,
        target=canonical_target(connection),
        manifest=manifest,
        actual_tables=actual_tables,
        present_preserved_tables=frozenset(present_preserved),
        present_purged_tables=frozenset(present_purged),
        missing_preserved_tables=frozenset(manifest.preserved_tables - actual_tables),
        missing_purged_tables=frozenset(manifest.purged_tables - actual_tables),
        unknown_tables=frozenset(unknown_tables),
        foreign_key_blockers=blockers,
        estimated_rows=_estimated_rows(connection),
    )


def prepare_purge(database_alias: str = "default") -> PurgePreflightReport:
    """Inspect the standard purge scope without mutating the database."""

    return _prepare_purge(database_alias, resolve_manifest())


def prepare_new_purge(database_alias: str = "default") -> PurgePreflightReport:
    """Inspect the product-master purge scope without mutating the database."""

    return _prepare_purge(database_alias, resolve_new_purge_manifest())


def ensure_preflight_allows_execution(report: PurgePreflightReport) -> None:
    if report.blocking_messages:
        raise PurgeBlockedError("；".join(report.blocking_messages))


def _lock_name(target: str) -> str:
    target_hash = hashlib.sha256(target.encode("utf-8")).hexdigest()[:24]
    return f"wms:purge-business-data:{target_hash}"


@contextmanager
def acquire_database_maintenance_lock(database_alias: str, target: str):
    """Serialize destructive or snapshot-style maintenance for one database."""

    connection = connections[database_alias]
    lock_name = _lock_name(target)
    with connection.cursor() as cursor:
        cursor.execute("SELECT GET_LOCK(%s, 0)", [lock_name])
        acquired = cursor.fetchone()[0]
    if acquired != 1:
        raise PurgeLockError("已有数据库维护任务正在运行，未取得数据库命名锁。")
    try:
        yield lock_name
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT RELEASE_LOCK(%s)", [lock_name])


@contextmanager
def acquire_purge_lock(database_alias: str, target: str):
    """Backward-compatible purge wrapper around the shared maintenance lock."""

    try:
        with acquire_database_maintenance_lock(database_alias, target) as lock_name:
            with owner_archive_worker_lock(database_alias) as acquired:
                if not acquired:
                    raise PurgeBlockedError("货主归档工作进程正在运行，请停机并等待当前任务结束。")
                yield lock_name
    except PurgeLockError as exc:
        raise PurgeLockError("已有清理任务正在运行，未取得数据库命名锁。") from exc


def _delete_table(cursor, quoted_table: str) -> int:
    # quoted_table is derived only from the closed model manifest and quote_name().
    cursor.execute(f"DELETE FROM {quoted_table}")  # nosec B608
    return max(cursor.rowcount, 0)


def _reset_owner_sku_sequences(database_alias: str) -> int:
    owner_model = django_apps.get_model("baseinfo", "Owner")
    manager = getattr(owner_model, "all_objects", owner_model._base_manager)
    return manager.using(database_alias).exclude(next_sku_sequence=1).update(next_sku_sequence=1)


class PurgeArchiveCleanupPending(RuntimeError):
    """The database purge committed and its archive cleanup can be retried independently."""


def retry_purge_archive_cleanup(*, alias, target, audit_action, audit_id, operator):
    """Replay only the committed job IDs from a successful purge under the worker lock."""
    event = (
        AuditEvent.objects.using(alias)
        .filter(pk=audit_id, action=audit_action, module="core.operations", succeeded=True)
        .first()
    )
    if event is None or event.metadata.get("target") != target:
        raise PurgeBlockedError("未找到当前目标库和清理模式对应的成功审计。")
    plan = event.metadata.get("archive_cleanup")
    evidence_plan = event.metadata.get("close_evidence_cleanup")
    if not (plan or evidence_plan):
        raise PurgeBlockedError("该审计没有待处理的归档文件清单。")
    if (
        AuditEvent.objects.using(alias)
        .filter(
            action="PURGE_ARCHIVES_CLEANED",
            module="core.operations",
            object_type=event._meta.label_lower,
            object_id=str(event.pk),
            succeeded=True,
        )
        .exists()
    ):
        return
    ids = plan["job_ids"] if plan else []
    if plan:
        root = archive_root()
        if str(root) != plan["root"] or (plan["root_required"] and not root.is_dir()):
            raise PurgeBlockedError("当前私有归档目录与清理审计记录不一致，请核对挂载。")
        if OwnerArchiveJob.objects.using(alias).filter(pk__in=ids).exists():
            raise PurgeBlockedError("清单中存在当前有效的归档任务，请核对恢复状态。")
        for job_id in ids:
            discard_archive_artifacts(root, job_id)
    keys = evidence_plan["keys"] if evidence_plan else []
    if evidence_plan:
        root = private_close_root()
        if str(root) != evidence_plan["root"] or not root.is_dir():
            raise PurgeBlockedError("日结凭据目录与清理审计记录不一致，请核对挂载。")
        if InventoryCloseAttachment.objects.using(alias).filter(storage_key__in=keys).exists():
            raise PurgeBlockedError("清单中存在当前有效的日结凭据，请核对恢复状态。")
        for key in keys:
            evidence_path(key).unlink(missing_ok=True)
    record_audit_event(
        action="PURGE_ARCHIVES_CLEANED",
        module="core.operations",
        user=operator,
        obj=event,
        metadata={"target": target, "job_count": len(ids), "close_attachment_count": len(keys)},
        using=alias,
    )


def execute_purge(
    report: PurgePreflightReport,
    *,
    operator,
    backup_reference: str,
    manifest_version: str = PURGE_MANIFEST_VERSION,
    audit_action: str = "BUSINESS_DATA_PURGE",
    audit_source: str = "purge_business_data",
    reset_owner_sku_sequences: bool = False,
) -> dict[str, int]:
    """Delete all present purge tables atomically and write the success audit."""

    ensure_preflight_allows_execution(report)
    alias = report.database_alias
    connection = connections[alias]
    deleted_counts: dict[str, int] = {}
    reset_owner_count = 0

    archive_table = OwnerArchiveJob._meta.db_table
    if not transaction.get_autocommit(using=alias):
        raise PurgeBlockedError("正式清理需要独立提交的数据库连接。")
    with transaction.atomic(using=alias, durable=True):
        attachment_table = InventoryCloseAttachment._meta.db_table
        evidence_plan = {}
        keys = []
        if attachment_table in report.present_purged_tables:
            attachments = (
                InventoryCloseAttachment.objects.using(alias).select_for_update().order_by("pk")
            )
            for key, close_id in attachments.values_list(
                "storage_key", "review__close_id"
            ).iterator():
                evidence_path(key, close_id=close_id)
                keys.append(key)
            if keys:
                root = private_close_root()
                if not root.is_dir():
                    raise PurgeBlockedError("日结凭据目录不可用，请核对挂载。")
                evidence_plan = {"root": str(root), "keys": keys}
        archive_ids = []
        archive_plan = {}
        if archive_table in report.present_purged_tables:
            jobs = (
                OwnerArchiveJob.objects.using(alias)
                .select_for_update()
                .order_by("pk")
                .values_list("pk", "status")
            )
            started = False
            for job_id, status in jobs.iterator():
                archive_ids.append(job_id)
                started = started or status in {"running", "ready"}
            if archive_ids:
                root = archive_root()
                root_present = root.is_dir()
                if started and not root_present:
                    raise PurgeBlockedError("归档任务已开始生成文件，私有目录不可用，请核对挂载。")
                archive_plan = {
                    "root": str(root),
                    "root_required": root_present,
                    "job_ids": archive_ids,
                }
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@SESSION.FOREIGN_KEY_CHECKS")
            original_fk_checks = int(cursor.fetchone()[0])
            try:
                cursor.execute("SET SESSION FOREIGN_KEY_CHECKS = 0")
                for table in sorted(report.present_purged_tables):
                    quoted_table = connection.ops.quote_name(table)
                    deleted_counts[table] = _delete_table(cursor, quoted_table)
                if deleted_counts.get(attachment_table, 0) != len(keys):
                    raise PurgeBlockedError("日结凭据清单在清理期间发生变化，请停止所有写入方。")
                if deleted_counts.get(archive_table, 0) != len(archive_ids):
                    raise PurgeBlockedError("归档任务清单在清理期间发生变化，请停止所有写入方。")

                nonempty_tables = []
                for table in sorted(report.present_purged_tables):
                    quoted_table = connection.ops.quote_name(table)
                    # Same closed, quoted manifest identifier used by _delete_table.
                    cursor.execute(f"SELECT COUNT(*) FROM {quoted_table}")  # nosec B608
                    if int(cursor.fetchone()[0]):
                        nonempty_tables.append(table)
                if nonempty_tables:
                    raise PurgeBlockedError("清理后仍有数据: " + "、".join(nonempty_tables))
            finally:
                cursor.execute(f"SET SESSION FOREIGN_KEY_CHECKS = {original_fk_checks}")

        if reset_owner_sku_sequences:
            reset_owner_count = _reset_owner_sku_sequences(alias)

        after = {"deleted_rows": deleted_counts}
        if reset_owner_sku_sequences:
            after["reset_owner_sku_sequences"] = reset_owner_count

        event = record_audit_event(
            action=audit_action,
            module="core.operations",
            user=operator,
            succeeded=True,
            before={
                "estimated_rows": {
                    table: report.estimated_rows.get(table)
                    for table in sorted(report.present_purged_tables)
                }
            },
            after=after,
            metadata={
                "source": audit_source,
                "database_alias": alias,
                "target": report.target,
                "backup_reference": backup_reference,
                "manifest_version": manifest_version,
                "owner_sku_sequence_reset": reset_owner_sku_sequences,
                "archive_cleanup": archive_plan,
                "close_evidence_cleanup": evidence_plan,
            },
            using=alias,
        )

    if archive_plan or evidence_plan:
        try:
            retry_purge_archive_cleanup(
                alias=alias,
                target=report.target,
                audit_action=audit_action,
                audit_id=event.pk,
                operator=operator,
            )
        except Exception as exc:
            raise PurgeArchiveCleanupPending(
                f"数据库清理已提交，归档或日结凭据文件待核对。请使用 {audit_source} "
                f"--retry-archive-cleanup {event.pk} 及原维护确认参数重试：{exc}"
            ) from exc
    return deleted_counts
