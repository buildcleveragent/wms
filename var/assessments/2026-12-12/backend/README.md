# MySQL、业务反例与浏览器验证账本

[系统评价](../wms-assessment.md) · [分组命令、时间及计数](runs.json) · [客户端离线专项](../frontend/README.md) · [工程无库专项](../engineering/review.md)

## 环境与计数方法

2026 年 12 月 12 日在 `/wms` 执行，Python 3.12.3、Django 5.2.17、pytest 9.1.1、MySQL 8.0.46。APP_ENV 为 test，使用本机测试配置。执行前限时检查 TCP、校验 Django 配置与实际库身份。全程串行启动测试组，使用 `--reuse-db` 复用 **wms_db_test**，单个并发用例自行创建线程。不重建数据库，不使用 SQLite、跳迁移开关、生产库、客户原单或真实商户。测试场景使用合成数据。

[预检](preflight.json)、[升级测试后](postflight.json)及[结束复查](completion.json)均为同一测试库。检查 259 张受管理表包含的 3,765 个模型列，未发现缺列，已应用 173 条迁移，迁移图一致、无待执行项。列名检查没有覆盖所有索引与数据约束。实际运行了 tasking 0010 到 0011 的非空升级并恢复当前迁移末端。此次范围为定向评估，未执行从零建库的全历史迁移和整套发布门槛。Django 系统检查和工作区已跟踪差异的空白检查无异常。

下表以 pytest 主测试节点计数。参数化数据点分行计数，子测试不重复累加。项目回归、本次补充断言、重复验证分别计算。每组 JSON 含节点、阶段、结果和事件文件位置。同名 `.events.jsonl` 保留逐步记录。项目自带 422 项通过，另有 76 个通过的子测试。评估初测和对照共 8 项通过、17 项失败，5 项失败的重复运行单列。通过数不能用于估算线上差错率或代码覆盖率。

| 分组与证据 | 用途 | 主节点 | 通过 | 失败 | 跳过 / 错误 | 子测试通过 |
|---|---|---:|---:|---:|---:|---:|
| [core](core.json) | 业务全链、效期、退回、库存并发、货权转移、POS 争用和还款 | 146 | 146 | 0 | 0 / 0 | 23 |
| [trade](trade.json) | 账号、账务、收款并发、退费与商城支付回调 | 125 | 125 | 0 | 0 / 0 | 38 |
| [browser](browser.json) | 真实浏览器联机及落库，含失败注入 | 7 | 7 | 0 | 0 / 0 | 0 |
| [stock](stock.json) | 入库、复盘、Excel、升级、日结、移动作业、仓库审核 | 80 | 80 | 0 | 0 / 0 | 2 |
| [operations](operations.json) | 建档、分批收货、代发、签核、班次与报表 | 49 | 49 | 0 | 0 / 0 | 13 |
| [profile](profile.json) | 查询、千行盘点、过账负载 | 3 | 3 | 0 | 0 / 0 | 0 |
| [extended](extended.json) | 历史占用与快照、跨货主账单导出、POS 金额 | 12 | 12 | 0 | 0 / 0 | 0 |
| [probes](probes.json) | 评估初测 | 17 | 5 | 12 | 0 / 0 | 0 |
| [confirmation](confirmation.json) | 评估补充对照 | 8 | 3 | 5 | 0 / 0 | 0 |
| [repeat](repeat.json) | 已计过的 5 项再验证 | 5 | 0 | 5 | 0 / 0 | 0 |

## 如何解读额外失败

[初测代码](assessment_cases.py)与[补充对照](confirmation_cases.py)仅在评估目录，显式指定才运行。断言按可交付业务结果编写。用例包含故意施加的冲突和异常初始数据，与项目已有回归的抽样目的不同。多条失败可能指向同一原因。

| 初测中的观察 | 主用例结果与证据 | 解释 |
|---|---|---|
| 收货 → 上架 → 仓储账单 | 1 通过，[库存和金额](probes.ledger.json) | 5 件与 2.50 元相符，库存及计费检查都通过 |
| 同日手工指标重算 | 1 通过，2 失败。[原量](probes.cbm-3-3.json)、[上调](probes.cbm-2-3.json)、[下调](probes.cbm-3-2.json) | 旧量直接重试未重复，改量后新旧事件并计。已检查更正、二次计提、锁账和开票的 HTTP 状态 |
| 同货主跨仓核账 | 1 失败，[范围实验](probes.scope.json) | 账期单仓与显式指定仓库给出不同结果，非跨货主访问证据 |
| 商城重放与追溯 | 2 通过，1 失败。[重试](probes.checkout.json)、[补号](probes.serial-gap-False.json)、[缺号](probes.serial-gap-True.json) | 同一请求只占用一次。另一个存量异常样本能预留，项目[已有测试](/wms/allapp/salesapp/tests.py:972)本身接受缺号时仍可展示。应由业务决定是否要求更严格的售前限制 |
| 盘点历史冲突时间 | 1 失败，[双日期](probes.count-date.json) | 评估按迁移的“证据一致才归日”设定预期。查询采用最近扫描，属于口径差异 |
| 库位已冻结后，退货出库、冲销、分批验收入账 | 3 失败。[确认](probes.return-confirm.json)、[冲销](probes.return-reverse.json)、[入账](probes.arrival-receive.json) | 同范围检查本身报冻结。实际入口仍改变在库量，锁未解除 |
| 在上架来源库位发起盘点 | 1 失败，[初测节点](probes.json) | 尚有在途上架任务，盘点先被拒绝，未到实际写入断言。**初测前提不成立，保留失败记录，排除出产品缺陷数**。补测区分来源和目标 |
| 打包、发运 | 2 失败，1 通过。[Web 手工与扫码](probes.console-PACK.json)、[发运](probes.console-DISPATCH.json)、[预建任务的接口对照](probes.dispatch-api.json) | 两类 Web 任务详情可读，录入均报 500。API 对照按数据库数量与关单结果通过，响应状态滞后属于额外观察 |
| 分批路径计费 | 1 失败，[收货和上架](probes.arrival-fees.json) | 作业和库存均完成，两个按量合同均缺事件，准备检查阻断结算 |

### 有效合同、来源与目标位、分币复查

[补充组](confirmation.json)共 8 项，3 项通过、5 项失败。独立创建有效 DAILY_METRIC 合同与费率。空指标时确认合同检查确实会阻断，录入并重算后五例均显示可关账、实际开票，系统对账异常均为 0。按最终量对照后只有原量重跑符合预期。

| 日指标修改序列 | 正确金额 | 账单金额 | 断言 |
|---|---:|---:|---|
| [3 → 3](confirmation.contract-33.json) | 6 | 6 | 通过 |
| [2 → 3](confirmation.contract-23.json) | 6 | 10 | 失败 |
| [3 → 2](confirmation.contract-32.json) | 4 | 10 | 失败 |
| [3 → 0](confirmation.contract-30.json) | 0 | 6 | 失败 |
| [2 → 3 → 2](confirmation.contract-232.json) | 4 | 10 | 失败 |

- [上架来源位](confirmation.putaway-source-True.json)有在途任务，盘点被先行拦截，补测通过。[只冻结目标位](confirmation.putaway-source-False.json)时可发布盘点，上架仍写入 5 件，目标从 5 增到 10，锁仍生效，入库单关闭，断言失败。
- [POS 小数](confirmation.pos-half.json)用当前按单价结算的请求，1.23 × 0.500 得 0.62，HTTP 201，库存减少 0.5。该样本验证小数计价，未接电子秤。
- [单独复跑](repeat.json)复核五个高影响场景，复跑不再计入主样本。五项均再现原结果。见[改量重算](repeat.cbm-2-3.json)、[退货确认](repeat.return-confirm.json)、[分批收货](repeat.arrival-receive.json)、[发运录入](repeat.console-DISPATCH.json)、[分批计费](repeat.arrival-fees.json)。

## 浏览器与真实测试后端

[7 项联机测试](browser.json)使用 Chromium 和 Django 测试服务器。五端 H5 新构建连接本机合成业务接口，另有 Admin 会话。与[27 项模拟前端场景](../frontend/README.md)互相补充。以下每一项按测试脚本计一次。

- [货主端、商城及 Admin](/wms/scripts/test_real_browser_acceptance.py:24)在同一项内登录。商城从搜索到购物车和线下支付下单，核对 1 件及单价 9.50。货主端仅验证登录与落地页。
- [移动与补货](/wms/scripts/test_real_browser_acceptance.py:61)在测试开关已启用时由 PDA 和 Android H5 各跑移库与补货。4、4、2 分次扫码，模拟写入后回执丢失，改量重试受阻，原请求重放与最终过账通过。
- [老板端](/wms/scripts/test_boss_browser_acceptance.py:23)在 390 和 1440 像素检查账单、应计、价税、跨仓权限、切换账号及两份 Excel。核对金额 110.00，各表只有目标货主和仓库范围。
- [PDA 混合明细部分退货](/wms/scripts/test_pos_return_browser_acceptance.py:50)中断响应并重启，原请求恢复不额外退款或回库，另一次有意退货有独立记录。没有向支付机构发款。
- [手机与桌面盘点](/wms/scripts/test_count_browser_acceptance.py:188)占两项。390 和 1280 像素下，丢响应重试、复盘、审核、过账失败恢复，5 件变 4 件，只有一条 −1 流水且解冻。Android 390 像素分层盘点占一项，验证两个库存层分别记录 4 与 9，待审核时没有流水。

[联机摘要与临时产物哈希](browser-details.json)保留了控制台诊断。丢响应产生网络错误，盘点主动注入一次失败产生 500 后恢复。老板端出现 401、403、404，包含登录状态、拒绝跨仓与切换账号后不可见的账单，未出现 5xx。Android 还记录资源阻断与失败，业务断言通过，未逐条确认资源来源。Web 打包发运的 500 来自单独的真实请求测试，未注入故障。货主商城登录脚本和老板端脚本都写同一临时 results.json，后者覆盖前者。前者的 pytest 结果和数据库断言仍有记录。原始图片和表格仅存在本机临时目录。

## 性能与容量边界

[盘点三轮](count-performance.json)新增到 1,000 个合成库存层，创建和发布合计 3.269、3.257、3.856 秒，中位 3.269 秒，低于仓库测试设定的 20 秒。排除迁移、造数、口令哈希和取消。没有包含全员实盘、导入和审核时间。

[老板端查询](queries.json)在新增 1,000 条库存明细后，20 条和 100 条分页各测一次，分别执行 15 和 13 条 SQL，耗时 437 与 86 毫秒。先后次序和预热可能影响用时。今日、账期汇总、运营接口各 3 次，中位分别为 204、421、254 毫秒。长日期区间采用稀疏合成数据，不能等同多年的真实单据量。

[过账实验](posting-capacity.json)每个线程使用不同的商品，每次收货 1 件，每组每线程预热 1 次后计时 5 次。四组共 120 次计时、24 次预热，逐笔核对库存明细、汇总和交易流水。时延是服务函数耗时，仓库锁查询包括数据库往返和等待。P95 表示将耗时排序后第 95 百分位的数值。

| 线程 | 仓库 | 计时次数 | 每秒过账 | 过账 P95 | 仓库锁查询 P95 | 库存 / 流水差异 |
|---:|---:|---:|---:|---:|---:|---:|
| 4 | 1 | 20 | 3.25 | 1,493 毫秒 | 1,192 毫秒 | 0 / 0 |
| 4 | 2 | 20 | 4.59 | 1,183 毫秒 | 620 毫秒 | 0 / 0 |
| 8 | 1 | 40 | 3.08 | 3,169 毫秒 | 2,830 毫秒 | 0 / 0 |
| 8 | 2 | 40 | 2.59 | 4,413 毫秒 | 3,404 毫秒 | 0 / 0 |

[11 月 25 日旧样本](/wms/var/assessments/2026-11-25/posting-capacity.json)在 8 线程下，单仓和双仓分别约 1,922 和 1,245 毫秒。本次 4 线程分仓有改善，8 线程却相反。缺少相同硬件、同时段干扰、数据库资源和多轮对照，不能据此给版本性能定性。实验能支持的结论是库存和流水核对通过，写入等待值得优先排查。脚本只对数量差异设置通过条件，通过不代表达到生产延迟目标。两组 8 线程时延已经高于项目对外部写请求提出的 1,500 毫秒目标，压测方法与统计对象不同，仍需[候选环境混合负载](../actions.md)验证。

## 复核方式

从 [runs.json](runs.json) 取各组完整 pytest 选择器和实测时间。在仓库根目录使用已配置的测试环境，执行前先完成上述身份与架构检查，只允许 MySQL 8 的 `wms_db_test`。每组设置新的 `WMS_TEST_MANIFEST` 路径，避免覆盖本次证据。评估脚本在其旁生成 JSON，原文件存在时拒绝覆盖。普通定向组使用快速测试哈希，性能组及补充合同对照采用常规设置。浏览器测试要求五端同源 H5 构建和仓库外新目录。性能组需要单独的盘点目录和过账报告文件。

```bash
export APP_ENV=test PYTHONPATH="$PWD"
evidence_dir="$(mktemp -d /tmp/wms-review-XXXXXXXX)"
export WMS_BROWSER_ARTIFACTS="$evidence_dir/browser"
export WMS_COUNT_PERFORMANCE_ARTIFACTS="$evidence_dir/stock"
export WMS_POSTING_BENCHMARK_REPORT="$evidence_dir/posting.json"
export WMS_TEST_MANIFEST="$evidence_dir/one-case.json"
.venv/bin/pytest --reuse-db --fast-password-hashers -q --tb=short \
  'var/assessments/2026-12-12/backend/assessment_cases.py::test_correct_one_storage_day[2-3]'
```

此示例在本次工作区应触发金额断言失败。对应的无改量对照为同组 `[3-3]`。生产订单、商户、正式账期均不在该验证范围内。
