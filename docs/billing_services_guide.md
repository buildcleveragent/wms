# 计费服务包技术讲解

- 文档版本：V2.4
- 适用系统版本：2026-12-12 当前工作区业务基线
- 适用读者：后端开发、计费维护和技术支持人员
- 核对依据：当前工作区实现与现有测试；本文不代表数据库测试或生产验收结果。

本文说明计费事件、应计、日指标、关账、开票和收款的技术关系。日常查看账单的角色操作请参阅[货主管理员手册](manuals/金桥融通WMS货主管理员操作手册.md)和[仓库老板手册](manuals/金桥融通WMS仓库老板经营看板手册.md)。


> 配套说明：本次同步五类岗位手册的版本与索引；本专项指南操作内容沿用 2026-10-17 版，未逐项重新验收。岗位分工及新增流程以对应 V2.3 角色分册为准。

## 1. 服务结构与公共入口

原单文件已拆分为 [services 服务包](../allapp/billing/services/)。定位实现时使用模块和函数名，避免依赖易失效的源代码行号。

| 模块 | 主要职责 |
| --- | --- |
| [__init__.py](../allapp/billing/services/__init__.py) | 兼容导出应计、指标、账期、开票及完整性检查的公共入口 |
| [_common.py](../allapp/billing/services/_common.py) | 金额精度、规则选择、指纹、阶梯、最低收费、日封顶和金额调整 |
| [_reconciliation.py](../allapp/billing/services/_reconciliation.py) | 可配置的数据对账门控 |
| [_metrics.py](../allapp/billing/services/_metrics.py) | 库存来源、指标构建器、自定义 resolver 和指标存储 |
| [accrual.py](../allapp/billing/services/accrual.py) | 过账、仓储、日指标和订单处理费的应计生成 |
| [metrics.py](../allapp/billing/services/metrics.py) | 单日、日期范围指标生成及调度作业记录 |
| [integrity.py](../allapp/billing/services/integrity.py) | 关账就绪检查、未定价事件重计价 |
| [period.py](../allapp/billing/services/period.py) | 关账、关账试算、撤销关账及红冲 |
| [invoice.py](../allapp/billing/services/invoice.py) | 从已关账账期生成账单及明细 |
| [receivables.py](../allapp/billing/services/receivables.py) | 收款过账、核销分配和收款冲销 |
| [ledger.py](../allapp/billing/services/ledger.py) | 财务应计汇总的统一有效记录口径 |
| [dashboard.py](../allapp/billing/services/dashboard.py) | 仓库计费总览数据组装 |

既有公共调用可以继续使用：

```python
from allapp.billing.services import (
    accrue_for_posting,
    build_close_readiness,
    generate_invoice_for_period,
    lock_period,
    preview_lock_period,
    unlock_period,
)
```

收款服务当前从 `allapp.billing.services.receivables` 导入；不要假定服务包内所有函数都已由包入口导出。

## 2. 数据流与状态

```text
仓库过账 / 仓储库存 / 日指标 / 订单处理
  → BillingEvent：保留来源、计价状态、规则和计价明细
  → BillingAccrual：OPEN
  → 关账就绪检查 + lock_period
  → BillingAccrual：LOCKED，归属 BillingPeriod：CLOSED
  → 开票就绪检查 + generate_invoice_for_period
  → Bill + BillLine，Accrual：INVOICED，Period：INVOICED
  → PaymentReceipt + PaymentAllocation
  → 收款过账 / 冲销，更新账单收款状态
```

状态定义见 [enums.py](../allapp/billing/enums.py)：

| 对象 / 字段 | 状态 | 含义 |
| --- | --- | --- |
| `BillingEvent.pricing_status` | `PENDING / ACCRUED / NO_CHARGE / UNPRICED / SUPERSEDED` | 待计价、已计费、有依据的无需收费、未定价、已被更正替代 |
| `BillingAccrual.status` | `OPEN / LOCKED / INVOICED / VOID` | 未锁定、已锁定、已开票、作废 |
| `BillingPeriod.status` | `OPEN / CLOSED / INVOICED` | 开账、关账、已开票 |
| `Bill.document_status` | `DRAFT / ISSUED / VOID` | 单据生命周期 |
| `Bill.payment_status` | `UNPAID / PARTIAL / PAID` | 未收款、部分收款、已收清 |
| `PaymentReceipt.status` | `DRAFT / POSTED / REVERSED` | 草稿、已过账、已冲销 |

`Bill.status` 仍保留兼容状态 `DRAFT / ISSUED / PAID / VOID`。解释应收时应同时核对单据状态、收款状态和有效核销金额；“已开票”不代表收款。这里的开票指系统生成 Bill 结算单，不表示已向外部税务系统开具税务发票。

## 3. 规则选择、金额精度与防重

### 3.1 规则匹配

`_select_rule(owner_id, warehouse_id, charge_type, calc_method, service_date)` 筛选启用规则、收费类型、计算方式和生效日期，并允许货主或仓库为空作为通配。

优先级为：

```text
指定货主 + 指定仓库
  > 指定货主 + 通配仓库
  > 通配货主 + 指定仓库
  > 全通配
```

同层级按 `priority` 升序，再按 `id` 升序选第一条。账期打包还通过 `_select_bundle_rule_for_period` 优先考虑本期实际产生应计的规则。

匹配不到规则时，应计生成路径会保留事件并标记 `UNPRICED`，不是默认免费。已计价但最终费用为零的事件以 `NO_CHARGE` 留存规则、原因和明细，供关账就绪检查核验。

### 3.2 指纹

作业事件的 `_event_fp` 组合任务、扫描日志、收费类型、计算方式、服务日期和四位小数数量。仓储日费用单独按货主、仓库、服务日期和计量方式确定归属，数量只用于计价。新版本的事件指纹包含上一版本的事件编号，数量改回原值也不会复用已作废记录。

数据库用 `event_fp` 标识计费事件，用 `acc_fingerprint` 标识单个应计版本。仓储等路径使用的 `_acc_fp` 包含货主、仓库、规则、数量、有效单价、币种和事件指纹。作业过账和订单处理费新生成的应计使用 `_next_charge_fingerprint`，记录事件和上一个应计版本的编号，已作废或红冲的历史也参与确定版本。

同一订单计费事件可以有多条历史记录。计费结果不变时沿用原有效应计。结果变化时，在同一事务内作废原开放应计并按新结果记账。恢复旧价格也要保留这次变更。例如 10 元改为 12 元再改回 10 元，最终只有最后一次的 10 元有效。

### 3.3 定价顺序

`_q` 使用 Decimal 四舍五入；金额通常保留两位小数，数量和有效单价通常保留四位小数。

`_compute_fee_with_rule` 支持普通单价、百分比费率和两种阶梯：

| 方式 | 计算示例：前 100 单位为 1.00，之后为 0.80，数量 300 |
| --- | --- |
| 整档 `WHOLE` | 全部 300 按所在档单价计算：240.00 |
| 累进 `INCREMENTAL` | 100 × 1.00 + 200 × 0.80：260.00 |

百分比规则将计费基数解释为金额，使用配置的费率；普通数量规则按数量计价。

面积月费 `PER_AREA_MONTH` 由 `_compute_daily_fee_with_rule` 按服务日期所在月份的实际天数分摊，再应用最低收费、日封顶及税额；正常日指标计费和未定价事件重计价采用同一口径。例如月单价 31.00 元/平方米、10 平方米，在 31 天月份分摊为每日 10.00 元，在 30 天月份原始日费为 10.33 元。不要在重计价或对账时统一除以 30，最终金额还应结合最低收费与封顶结果。

所有应计路径通过 `_finalize_daily_price` 统一执行：

```text
原始阶梯金额 → 每笔最低收费 → 日规则 CAP → 日打包 CAP → 有效单价
```

最低收费只在计费数量大于零时应用。日 CAP 是最终上限，不能再用最低收费把已封顶的金额抬高。日累计查询排除作废应计。最终价格及调整原因写入事件的计价明细。

规则封顶或打包 CAP 已启用时，明确填写 0 元会将该范围的费用封顶到 0 元，日限额和账期限额都适用。取消限额时选择相应的 `NONE` 口径并清空限额配置。调整前请核对合同，尤其要检查以往是否把 0 元当作无限额填写。

`_save_adjusted_accrual` 在调整金额时同步重算税额及有效单价；`_apply_fixed_bundle_total` 将一组费用调整到固定总价，多余金额从后往前扣，差额追加到最后一笔。

## 4. 作业过账与订单处理费

### 4.1 作业计费

`accrue_for_posting(task, posting_journal, by_user=None)` 按任务类型和实际过账证据生成事件。下表列出该服务使用的计量方式。

| 任务类型 | 收费类型 | 计算方式 |
| --- | --- | --- |
| `RECEIVE` | 收货 | `PER_QTY_ABSDEL` |
| `PUTAWAY` | 上架 | `PER_QTY_ABSDEL` |
| `RELOC` | 移库 | `PER_QTY_ABSDEL` |
| `PICK` | 拣货 | `PER_QTY_ABSDEL` |
| `REVIEW` | 复核 | `PER_LINE` |
| `PACK` | 打包 | `PER_LINE` |
| `LOAD` | 装车 | `PER_TASK` |
| `DISPATCH` | 发运 | `PER_TASK` |
| `COUNT` | 盘点 | `PER_LINE` |

**分批到货验收**按每个已审核、已入账的批次任务计量。收货与上架各生成一笔事件，分别关联任务和过账凭证，服务日取各自的过账日期。收货核对验收行与收货流水，只计良品和残次品。上架核对每一对移入、移出流水，只累计移入量。全部拒收的批次没有库存入账，也不计费。重复执行同一任务不再生成费用。

例如验收 6 件，其中良品 3 件、残次品 2 件、拒收 1 件。收货和上架的计费量各为 5 件。即使良品和残次品分开上架，也只产生一笔上架事件。

其他采用扫描日志的任务仍逐条读取本次过账成功的日志。`PER_LINE`、`PER_TASK` 在每条日志中取数量 1，数量计费取 `qty_base_delta` 的绝对值，缺失时取 `qty_base` 的绝对值。

**处理漏计与重试**

1. 按任务号核对收货、上架和过账凭证。若凭证带有 `BILLING_FAILED`，可先用 `python manage.py billing_retry_failed --dry-run` 核对其待重试范围。该命令去掉 `--dry-run` 后会处理范围内的失败凭证。库存已经入账时不要再次收货、移库或补造扫描记录。
2. 对旧版已成功入账、缺少合同计费事件的批次，按货主、仓库和服务日期预览。下例中的编号和日期需替换为待核对的范围。

   ```bash
   python manage.py billing_backfill_arrivals --owner 12 --warehouse 3 --date-from 2026-12-01 --date-to 2026-12-12
   ```

3. 核对输出的任务号、类型和数量后，在同一命令后加 `--apply`。仅补有效作业合同下缺失的收货、上架事件，已有事件会跳过。已关账或已开票区间禁止补录。任一任务的过账证据不一致时整批回滚。
4. 再次预览并运行关账就绪检查。`missing=0` 只说明合同要求的事件已存在。缺少价格规则时会保留未定价事件，需补齐规则并重新计价，直至账期检查通过。

按行或按任务收费的扫描在补价时仍按一次计费。例如一行 3 件按行计费量为 1，按数量差额计费量为 3。补价试算会为同一天的后续记录扣减已使用的额度。遇到 `POSTING_RECALCULATION_REQUIRED` 时，先核对账期状态、原过账凭证及已有的有效应计，避免再次计提或再次过账。

### 4.2 订单处理费

两个入口用途不同：

- `accrue_order_processing_for_task(task, posting_journal, ...)`：当前任务、本次过账的即时处理。
- `accrue_order_processing_from_posted(owner_id, warehouse_id, start_date, end_date, ...)`：按日期范围处理已过账来源。

通过 `BILLING_TASKLINE_ORDER_RESOLVER` 从任务行提取订单、订单行、包裹数、订单金额和打包键，支持 `PER_ORDER`、`PER_ORDER_LINE`、`PER_PARCEL`、`PERCENT_OF_ORDER_AMOUNT`，可用 `allowed_methods` 限定计算方式。

两个入口按同一套规则识别订单和订单行。包裹数和订单金额沿用原来按任务或按日汇总的范围，同一范围的新小计取代旧小计。若已有整日汇总，单个任务不会改写该汇总，新增事实需要按区间回补。订单金额优先取解析器提供的金额，缺少时按来源任务的订单行去重取数。`ORDER_AMT` 日指标另行核对。

**开放账期的核对步骤**

1. 核实货主、仓库、已过账任务、服务日期和当时适用的价格。先留存规则与原应计明细。重新计提依据当前能匹配该服务日的规则。
2. 执行“按区间回补订单处理费（事实）”或 `POST /api/billing/periods/{id}/accrue-orders-posted/`。系统释放本轮待重算应计原先占用的额度，按固定顺序重新计算每个服务日的规则封顶和共享打包限额。其他仍有效的费用继续占用额度。
3. 按日核对事件、有效应计、税额和关账试算。单价 10 元、日限额 15 元、税率 6% 时，同一订单反复计提应为含税 10.60 元，两单合计应为含税 15.90 元。
4. 如果试算、关账或开票提示 `BILLING_ORDER_PRICING_INCONSISTENT`，查看 `samples` 中的事件编号和原因。检查重复有效应计、规则、数量及账期调整前金额。已关账和已开票账期先走授权的撤销关账或红冲流程。历史应计和计价证据同时记错时，还需依据原始合同和作业记录独立复算。

## 5. 仓储计费与日指标

### 5.1 按在库基本数量收费

`accrue_storage_for_date(owner_id, warehouse_id, service_date, by_user=None)` 使用 `STORAGE / PER_DAY_ONHAND_BASE`：

1. 当天读取活动库存明细；历史日期读取对应的 `InventorySnapshotDaily`。
2. 汇总在库数量，数量不大于零时不生成该项费用。
3. 建立带货主、仓库范围的事件，匹配规则并定价。
4. 创建应计，传播历史快照的来源可信度。

这个函数不能被描述为“历史补算也直接查实时库存”。历史快照缺失的检查、生成和重建应在指标或维护流程中处理。

### 5.2 指标及计费映射

| 日指标 | 构建口径 | 应计计算方式 |
| --- | --- | --- |
| `PALLET` | 有库存的去重库位数，当前实现的托盘位代理口径 | `STORAGE / PER_PALLET_DAY` |
| `CBM` | 在库量 × 单位体积 | `STORAGE / PER_CBM_DAY` |
| `AREA_M2` | 占用库位面积去重合计 | `STORAGE / PER_AREA_MONTH` |
| `ORDER_AMT` | 业务日期下已提交、未删除、未取消出库订单行金额 | `DISPATCH / PERCENT_OF_ORDER_AMOUNT` |

`ORDER_AMT` 优先取大于零的 `final_line_amount`，否则取 `base_qty × base_price`。它与按过账日志提取订单处理费的来源不同，不能把两个入口的结果无条件相加。

面积月价先按当前面积计算月金额，再除以服务日期所在月的天数，最后进入日定价流程。每天的面积变化和按日舍入都会影响整月累计值，不能保证任意月的累计值恰好等于某一天面积的月报价。

### 5.3 历史来源与近似数据

`_inventory_metric_rows` 当天取实时库存，历史日期取快照；快照为空时尝试生成。正常生成依赖快照链和库存事务，链断裂等情形可能回退到 bootstrap。

bootstrap 基于当前库存生成历史日期快照，不能因此声称恢复了真实历史库存。`BOOTSTRAP_DETAIL`、`TX_ROLLFORWARD_APPROX` 等来源会传播为 `APPROXIMATE` 指标或应计，并被关账就绪检查阻断。

历史体积和面积使用快照保存的单位体积、库位面积，避免用现有主数据覆盖历史口径。面积缺失时仅在启用 `allow_area_fallback` 后允许库位数代理；代理数量不等同于已测量平方米，应核对指标的 source、note 和合同约定。

### 5.4 扩展与存储

`BILLING_{TYPE}_METRIC_RESOLVER` 可配置 `module:function`，为指标提供自定义构建器。实际配置名及 resolver 加载规则见 `_load_metric_resolver`。

`_store_generated_metric` 的主要行为：

- `AUTO:` 前缀标识自动指标；手动指标默认保留，显式 `overwrite=True` 才允许覆盖。
- 未计费的自动指标降为零时可以清理。已有仓储计费事件的指标保留零值和关联，供更正和核对。
- 相同值、来源及备注无需重复更新；并发创建按唯一范围恢复读取已有记录。
- 结果保留创建、更新、删除、跳过、无变化等处理信息及来源可信度。

`generate_metrics_for_date` 和 `generate_metrics_for_range` 负责生成指标，`accrue_metrics_for_date` 才负责将指标转为应计。生成指标成功不等同于已经收费或关账成功。

### 5.5 仓储费更正与历史错账排查

以单价 2 元/立方米·天、无税且没有其他调整为例。当天体积从 2 改为 3 后，应只有一笔有效的 6 元。再改回 2 时，应只有一笔 4 元。不同货主、仓库、日期和计量方式分别计费。

1. 核对日指标及其来源。已关联仓储计费事件的指标只更正数值，不能删除或移动到其他范围。
2. 在开放账期执行“仓储计提”或 `POST /api/billing/periods/{id}/accrue-storage/`。此入口会生成指标并调用 `accrue_daily_storage`。自动指标可能被重新生成，需保留人工核定值时应使用人工来源。定时任务更新已计费指标时，会在同一事务内重算已有计费项目。
3. 核对有效应计、税额和日封顶。更正会将被替代事件标为 `SUPERSEDED`，原开放应计标为 `VOID`，不生成负数红冲。原数量、金额和后继事件编号保留。重跑相同结果不会新增计费。正费用改为零时保留 `NO_CHARGE / CORRECTED_TO_ZERO` 依据。
4. 复查关账就绪和对账。未重算的数量变化、重复版本或应计与计价依据不一致会触发 `BILLING_STORAGE_INCONSISTENT`，关账和开票都会阻断。日封顶不重复消耗被替代费用的额度，账期调整按调整前金额核对日费。

升级迁移只增加事件状态选项，不自动修改历史单据。按货主、仓库、账期执行以下只读检查，查看 `billing_daily_storage_consistency` 的异常日期、计量方式、数量和记录编号。

```bash
python manage.py reconcile_data_accuracy --billing-only --owner "$owner_id" --warehouse "$warehouse_id" --period "$period_id" --json
```

开放账期按上述步骤核实并重算。已关账时先按授权流程撤销关账。已开票时先核对原票、收款和核销，按财务流程红冲后再重算和重新开票。保留原票与冲销链，退款和外部税务处理须单独确认。历史指标丢失时先核实原始记录，不能把缺失直接当作零。

## 6. 日调度与失败恢复

`billing_run_scheduler` 调用 `run_scheduled_metric_generation_for_dates`，按日期、货主和仓库范围生成指标。设置见 [settings.py](../wmsmaster/settings.py)：默认时、分为 1:05，回看此前 3 天，轮询 60 秒，运行记录过期阈值 180 分钟。触发时间依据命令使用的 `timezone.now()` 与部署时区设置，不应固定写成 UTC。

`BillingJobRun` 与行锁管理每个范围的执行：

| 结果 | 处理 |
| --- | --- |
| `claimed` | 已取得执行权 |
| `skipped_success` | 本次请求的每项指标均已按相同计算选项处理，可以跳过 |
| `skipped_running` | 未过期的作业仍在运行，跳过 |
| `skipped_closed_period` | 普通调度跳过已关账或已开票的日期 |
| 超时作业 | 新执行者可以接管，旧执行者无法提交过期结果 |
| `--force` | 重算指定指标，同一范围仍在运行时返回 `skipped_running` |

普通全量任务检查订单金额、体积、托盘位和面积。先用 `--metric-type ORDER_AMT` 运行，再运行普通全量，会补算其余三项。旧日任务只有汇总计数，首次普通全量会重新检查四项。管理后台的「日指标执行情况」列按项显示尚未执行、零值、保留人工值、缺少计算来源和近似结果。是否具备关账条件仍由合同和实际计费记录决定。

发布时先让旧版 `billing_run_scheduler` 实例完成正在运行的任务，再切换到新版本，以便后续运行都写入逐项记录。新版将快照准备、指标生成、调度后对账和成功记录放在同一个事务中，本次失败的指标可在下次运行时重试。

维护人员应先核对失败日期、货主、仓库、错误原因和数据来源，再选择有范围的重试。历史可信数据修复可参考 [billing_rebuild_trusted_range](../allapp/billing/management/commands/billing_rebuild_trusted_range.py)，未定价事件可参考 [billing_reprice_unpriced](../allapp/billing/management/commands/billing_reprice_unpriced.py)。这些命令会写业务数据，不属于纯查看操作。

### 6.1 日计费到期告警

经营端“需要立即关注”会列出超过截止时间仍缺日指标的货主、仓库和服务日。每个服务日按生效合同核对订单金额、体积、托盘位和面积中的约定项。例如合同只要求订单金额时，完成该项即可；还约定体积时，须两项都有逐项执行结果。零值和保留的人工值算作已处理。近似数据仍有单独的质量告警。

截止时间为服务日次日的上海调度时间加 `BILLING_METRIC_ALERT_GRACE_MINUTES` 分钟。默认 01:05 启动，宽限 60 分钟，02:05 起由下一轮经营自动检查发现。首次检查回看最近的应跑服务日（默认 3 天），随后补查停机期间跨过截止点的日期，已开告警持续跟踪。

按告警中的服务日、货主和仓库查看日指标执行情况，核实无作业、缺项、待重试或缺少计算来源的原因。补齐合同要求的指标后，下一轮检查会自动解除告警，并保留发现和解除记录。已关账日期免于新建告警；关账前已经发现的缺项仍跟踪到补齐或人工结案。复核应收金额时，还须核对相应费率、计费事件及应计流水。

## 7. 关账就绪与数据对账

下次关账前，用待关账周期的起止日期运行只读核查。可加 `--owner` 和 `--warehouse` 将清单缩小到指定货主、仓库。

```bash
python manage.py billing_audit_daily_metrics --date-from 2026-04-01 --date-to 2026-04-30
```

先核对清单中的单项作业及其后续补算情况。旧记录仅能根据最近一次的动作计数识别单项或部分执行。直接生成指标留下的业务记录也可用于核对合同要求。对财务确认需要补算的开放日期，运行普通调度，再复查指标、计费事件和应计流水。订单金额、立方米和托盘位都是计费依据，实际金额差异须结合合同费率和应计记录核实。

```bash
python manage.py billing_run_scheduler --once --date "$service_date" --owner "$owner_id" --warehouse "$warehouse_id"
```

两类检查相互独立：

| 检查 | 入口 | 行为 |
| --- | --- | --- |
| 关账就绪 | `build_close_readiness / ensure_close_readiness` | 锁账和开票必经；阻断时抛出 `BillingCloseBlocked` |
| 数据对账 | `_reconciliation.py` 中的检查 | 根据配置启用，失败抛出 `BillingAccuracyGateError` |

就绪检查覆盖待计价或未定价事件、已计费事件缺有效应计、免费事件缺计价证据、近似应计或指标、无账期的锁定应计，以及合同要求的计费来源缺失。开票时额外检查账期日期范围内仍未锁定的应计和关账后到达的计费事件。

返回结果包含 `ready`、`blocker_count`、`blockers`、`by_code`，便于从阻断代码定位记录。API 在就绪检查失败时返回 `409 BILLING_CLOSE_BLOCKED` 及 readiness 明细。

可选对账的开关包括 `BILLING_RECONCILIATION_GATE_ENABLED` 及 `DAILY_ENABLED`、`LOCK_ENABLED`、`INVOICE_ENABLED` 对应完整配置名。关闭可选对账不会关闭强制就绪检查；检查失败后应处理来源和计价缺口，不应直接改账单金额掩盖问题。

## 8. 关账、试算与撤销

### 8.1 锁账

`lock_period(owner_id, warehouse_id, label, start_date, end_date, *, by_user=None)` 在事务内执行：

1. 获取或创建账期并加行锁。已有账期须为 OPEN，日期范围须一致。
2. 持锁检查关账就绪并按配置执行数据对账。
3. 将同货主、仓库、日期范围内 `OPEN + period=NULL` 的应计锁定到本期。
4. 对通过就绪检查的历史记录执行锁定应计去重。订单处理费的重复有效应计会在就绪检查时阻断，须先核对和重算。
5. 依次应用账期 FIXED 打包、规则 CAP、打包 CAP，确保 CAP 最终作为硬上限。
6. 首次调整时保存 `pre_adjustment_amount`，记录调整明细；账期变为 CLOSED，写入操作人及关账时间。

已关联其他账期的应计不会被本次锁账抢占。账期业务范围创建后不可通过普通编辑改写，API 只允许删除没有应计、账单关联的 OPEN 账期。

### 8.2 试算

`preview_lock_period` 在内存中模拟关账金额调整，返回原金额、调整金额及调整原因，不锁定应计、不修改账期。API 的 `preview-lock` 仅用于 OPEN 账期。

普通 `preview` 是应计汇总预览，`preview-lock` 是关账调整试算，`close-readiness` 是完整性检查；三者用途不同，试算金额正确不代表就绪检查一定通过。

### 8.3 撤销

`unlock_period(period, *, by_user=None, reason="")` 根据状态处理：

| 原状态 | 结果 |
| --- | --- |
| OPEN | 拒绝，无需撤销 |
| CLOSED | 没有有效账单时恢复封顶前金额，LOCKED → OPEN，解除账期关联，账期回到 OPEN |
| INVOICED | 作废有效账单，创建或复用一致的负数红冲记录，保留审计关系并重开账期 |

红冲指纹发生字段冲突会中止并回滚，不能强行复用不同金额或来源的记录。撤销已开票账期不代表已经向客户退款，也不等同于撤销收款单；资金差异须另走收款冲销和财务核对流程。

## 9. 开票

公共入口：

```python
generate_invoice_for_period(
    period, invoice_no, issue_date=None, due_date=None, *, by_user=None
)
```

虽然签名允许省略 `due_date`，业务校验要求到期日必填，且不得早于开票日。开票日期未提供时取当前日期；账单号必须满足模型唯一性要求。

执行过程：

1. 重新读取并行锁定账期，防止并发重复开票。
2. 校验 CLOSED 状态、有效账单不存在、到期日合法。
3. 强制开票就绪检查，按配置执行数据对账。
4. 读取本期 LOCKED 应计。没有可开票应计时，仅在有仓储正费用更正为零的依据时允许生成零额结算单，不生成虚构收费行。
5. 创建 Bill，用 `bulk_create` 创建一条应计对应一条 BillLine，累计不含税金额和税额。
6. 批量将应计更新为 INVOICED，账单单据状态设为 ISSUED、收款状态设为 UNPAID。
7. 账期更新为 INVOICED，记录开票时间和操作人。

全过程在事务内完成。重复开票限制是“同一账期不能并存有效账单”；作废后的历史账单保留，账期经正式撤销、重新计费和关账后可以重新开票。

## 10. 收款、红冲与财务汇总

`post_receipt` 锁定草稿收款单、核销分配和账单，检查至少有一笔分配、分配不超过收款金额、货主/仓库/币种一致、账单有效且核销不超过未收金额，再将收款单过账并同步账单收款状态。

`reverse_receipt` 保留原收款及核销记录，通过冲销单和反向分配抵消原收款，再计算账单剩余应收。有效收款使用带符号的核销合计，不能仅凭原收款单标记为 REVERSED 就丢弃其历史金额。

`ledger.py` 统一财务应计口径：

- 非 VOID 且不是冲销标记的普通应计纳入汇总。
- VOID、带原记录引用且金额为负、单价和税额不为正的真实红冲纳入带符号汇总。
- 改价去重产生的正金额作废记录不作为真实红冲再次扣减。

经营看板、应计汇总、已出账金额和已收款金额的对象及时间口径不同。追查差异时应保留账期、服务日期、账单号、来源事件和收款核销记录。

## 11. API、后台入口与权限边界

收款与核销维护须遵守当前约束：只有草稿收款单可以新增或修改核销分录；已过账或已冲销单据不能通过改核销行修正金额。错误应按原收款冲销流程处理，再核对账单余额及有效核销，不删除原财务证据。收款修改也重新校验最终货主与仓库范围，不能通过编辑归属跨范围迁移收款。

路由见 [billing/urls.py](../allapp/billing/urls.py)，动作实现见 [views.py](../allapp/billing/views.py)。以下路径挂在项目 `/api/` 下：

| 方法及路径 | 用途 |
| --- | --- |
| `GET /api/billing/periods/{id}/preview/` | 应计汇总预览 |
| `GET /api/billing/periods/{id}/close-readiness/` | 查询阻断项 |
| `POST /api/billing/periods/{id}/preview-lock/` | OPEN 账期关账试算 |
| `POST /api/billing/periods/{id}/lock/` | OPEN → CLOSED |
| `POST /api/billing/periods/{id}/invoice/` | CLOSED → INVOICED |
| `POST /api/billing/periods/{id}/unlock/` | 撤销 CLOSED / INVOICED 账期 |
| `GET /api/billing/bills/{id}/` | 账单及明细查看 |

`lock / unlock` 要求 `change_billingperiod`，`invoice` 要求 `add_bill`，同时受货主、仓库范围限制。Django Admin 的计费账期详情也提供受权限控制的动作。

`BillViewSet` 是只读接口；账单金额不能通过普通更新接口直接修改。仓库老板和货主管理员的前台账单入口用于查询、核对和按权限导出，不能据此推断具备关账、开票、收款或冲销权限。

## 12. 维护核对与验证依据

维护顺序建议为：核对来源和规则 → 检查事件计价状态 → 检查指标可信度 → 查询关账阻断项 → 试算 → 授权关账 → 授权开票 → 收款核销与对账。每一步保留范围、日期、操作人和结果。

现有测试可作为阅读行为边界的依据：

| 测试文件 | 主要核对场景 |
| --- | --- |
| [billing/tests.py](../allapp/billing/tests.py) | 阶梯及封顶、开票条件、金额汇总、事务回滚、并发开票、撤销后重开和红冲冲突 |
| [test_order_repricing.py](../allapp/billing/test_order_repricing.py) | 订单重试、价格恢复、日限额、补价、并发关账前计提及历史数据核对 |
| [test_integrity_unit.py](../allapp/billing/test_integrity_unit.py) | 计价及来源可信度等纯逻辑 |
| [test_p1_receivables.py](../allapp/billing/test_p1_receivables.py) | 收款、核销、状态、应收与账龄相关行为 |
| [test_management_commands.py](../allapp/billing/test_management_commands.py) | 维护命令及范围处理 |

数据库测试遵循仓库 [AGENTS.md](../AGENTS.md)：使用 MySQL 8 和 `.env.test.local`，先有界检查连通性并确认目标恰为 `wms_db_test`；正常迭代复用健康测试库，按需从相关用例扩展。迁移变更、测试库异常或最终发布验证才按规则重建，并执行真实迁移链。业务库 `wms_db` 不用于自动测试写入。

测试库中的计费、关账和开票结果用于验证系统行为。核对历史账单还需使用对应合同、作业凭证和财务记录。
