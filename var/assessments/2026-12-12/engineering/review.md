# 工程架构、发运打印与发布运维

2026 年 12 月 12 日，基于 `2d8b20e4a92f` 及本地工作区。**系统对上线前停写、备份和启动检查已有有效约束。下一步最值得验证的是恢复写入后的故障处置、支付补偿任务能否按期执行，以及多页发运单能否逐页追溯。**

本分项完成 123 项无库测试，全部通过。另做了合成发运单渲染、验收规则对照及临时锁实验。发布脚本由替身命令驱动。本分项没有运行实际部署、数据库操作、负载测试或真实商户交易。MySQL 实测与本机过账负载另见[后端验证](../backend/README.md)。以下结果不能授予上线许可。

## 面向业务的发现

| 优先顺序 | 证据、影响及边界 | 责任与验收条件 |
|---|---|---|
| 发布前 · 明确恢复写入后的回退方法 | 重现了 11 月的观察期风险。模拟事件顺序为数据库和附件备份（编号 19、20）、迁移（21）、Web 启动（24）、后台启动（32）、支付补偿（51）、心跳失败后停写（71）。脚本退出 1 并提示恢复迁移前备份。支付补偿本身能更新订单和退款。若按早期快照覆盖，期间的新业务可能丢失。脚本没有自动执行恢复，未发现实际丢单证据。[发布流程](/wms/docker/production_release.sh:82) · [补偿任务](/wms/allapp/salesapp/management/commands/reconcile_sale_mini_payments.py:71) | 运维、仓储与财务区分首次恢复写入前后的失败。写入后先保存故障现场、核对增量并决定前向修复或恢复重放。隔离验收中录入新订单、支付通知和附件，再触发观察失败，验证原业务号、库存、资金与附件逐一对应，重复重放也只记一次。 |
| 涉及微信支付的部署前 · 防止定时补偿漏跑 | 过期单任务每分钟第 0 秒触发，支付退款核对每 5 分钟第 0 秒触发。两者使用同一个非阻塞文件锁。用同样的锁参数和空操作在临时目录验证，锁被占用时返回 1，释放后返回 0。若任务重叠，后到的这轮可能无法执行。实际运行先后与延迟频率未知，未证明重复扣款或资金损失。[过期调度](/wms/deploy/systemd/wms-sale-mini-expire.timer:5) · [核对调度](/wms/deploy/systemd/wms-sale-mini-reconcile.timer:5) · [过期任务锁](/wms/deploy/systemd/wms-sale-mini-expire.service:12) · [核对任务锁](/wms/deploy/systemd/wms-sale-mini-reconcile.service:12) | 支付与运维保留互斥，错开触发时刻，增加有限等待或补跑，以及上次成功时间和最老待处理退款告警。观察连续重叠触发时两种工作都能完成，并核对实际执行镜像与 Web 一致。 |
| 多单混打前 · 给签字页保留单据身份 | 100 行中文长品名样本共 7 页，各页明细数依次为 15、17、17、17、17、17、0。单号与客户仅在首页。末页只有合计 1,900 元、100 行及五个签字栏，缺少单号、客户和页码。1,000 行单据也仅首页能按单号识别。分拣、签收或扫描归档时，散页难以归属。[真实模板](/wms/templates/reports/dispatch_note.html:49) · [逐页核对与末页原文](measurements.json) | 报表与仓管让每页保留单号、客户简称和页码。签字区优先与末行同页，独立成页也要能追到原单。用长短品名、跨页临界行数、有价与未计价单混打，拆散后仍能逐页归单。 |
| 容量验收前 · 统一证据要求 | 11 月的空遥测问题本次已验证修正。4 组各 12 项全空得到 48 条错误，读 P95 为 801 毫秒也被拒绝。但只含合成摘要、缺少原始归档引用的同一文件，在专用命令中被拒绝，发布总评的容量单项却为 PASS。总评只核摘要，专用命令还从原始资料重算。该实验中其余门禁没有提交，整体未获放行。[专用规则](/wms/scripts/validate_external_acceptance.py:174) · [总评规则](/wms/scripts/release_readiness.py:55) · [对照结果](offline_checks.json) | 研发效能让两个入口调用同一套归档校验。缺少请求记录、底层指标、对账证据或汇总与重算不符时，两处都应阻断。部署决策还要检查 `release_permitted`，总评进程的退出码只反映 `local_complete`。 |

## 性能与容量边界

本机 Python 3.12.3、WeasyPrint 70.0，使用项目真实模板与受限子进程，每个规模测一次。耗时包含模板与渲染，未包含 API 查询、网络及实物打印。三个 PDF 均完整保留按序且各出现一次的商品编码、中文及正确合计。

| 合成行数 | 页数 | 耗时 | 渲染子进程峰值 RSS | 含单号的页 |
|---:|---:|---:|---:|---|
| 1 | 1 | 7.604 秒 | 162.7 MiB | 第 1 页 |
| 100 | 7 | 23.901 秒 | 163.0 MiB | 第 1 页 |
| 1,000 | 59 | 115.715 秒 | 270.1 MiB | 第 1 页 |

[渲染控制](/wms/allapp/reports/pdf_rendering.py:17)限制同一容器一次一份。忙时 [PDF 接口](/wms/allapp/reports/views.py:103)返回 503，并建议 5 秒后重试。6 项子进程回归覆盖中文、抢占、超时回收、内存及输入输出限制。三组量测日志均报告 `::note-call`、`::note-marker`、`::note-callback` 不受支持，抽查的商品编码与金额完整。共享主机单次结果不能推导生产 P95，也不宜与 9 月的旧版渲染器直接比较快慢。候选环境需复测多名操作员同时打印大单时，普通扫码接口延迟、渲染失败率和重试能否接受。

[库存写锁](/wms/allapp/inventory/locking.py:52)对采用该函数的入口按仓库编号排序取行锁。它有助于协调跨仓写入，也让同仓不同商品的并发作业存在等待的可能性。建议按[既定容量档案](/wms/docs/external-acceptance-profile.json)对比同仓热点和跨仓，预热后 50 人持续 30 分钟、100 人持续 5 分钟，读写 P95 分别不超过 800 与 1,500 毫秒，意外错误率低于 1%，库存及财务差错均为零。保留等待时间、积压与吞吐量，先查实际瓶颈再调整锁范围。

## 工程演进与可运维性

- **跨模块规则值得集中维护。** 按路径排除测试与迁移后，`allapp` 各子目录共 457 个 Python 文件、134,177 物理行，含注释与空行。26 个文件达到 1,000 行。静态解析发现 35 对目录有双向显式导入，库存引用任务的源文件 8 个，反向 16 个。例见[过账检查盘点锁](/wms/allapp/inventory/services.py:1511)和[盘点调用库存服务](/wms/allapp/tasking/counting.py:973)。这些数字描述变更影响面，不能证明运行时循环异常。优先把盘点冻结、可售资格和任务过账的共同约束放入有明确调用方向的服务，并用多入口一致性测试保护。
- **发布可追溯性有基础。** [CI](/wms/.github/workflows/ci.yml:463)将 10 项任务汇入必过检查，功能和迁移覆盖分片共同计入总覆盖率。8 项回归用合成分片验证丢失、损坏、空分片和阈值。当前[门槛](/wms/docs/release-gates.json)为总体 72.38%、移库和补货 API 各 80%。本次未量全库覆盖率。11 月提出的构建来源证明、扫描报告上传权限与预发布编排版本问题仍需核实。[构建任务](/wms/.github/workflows/ci.yml:499)声明的权限清单没有 `attestations` 和 `security-events` 写权限，[远端部署](/wms/.github/workflows/ci.yml:617)传递镜像摘要并使用主机已有脚本。未运行远端 CI，不能据此判定实际失败。验收应能从同一候选追到证明、扫描结果及部署脚本版本。
- **恢复要求已提高。** [挂载检查](/wms/docker/check_volume_access.py:8)覆盖 6 个卷，[备份回执](/wms/docker/create_release_backup.py:21)要求同一恢复点下的数据库、公共媒体、到货、退货及日结附件。静态资源可重新收集，货主导出另按归档流程处理。[旧隔离记录](/wms/var/assessments/2026-11-18/isolated-recovery.json)曾验证 5 对合成单据，记录的 RPO 为 26.33 秒、RTO 为 205.80 秒。现行校验器回读该文件仅报缺少日结附件校验项。[当前演练脚本](/wms/scripts/dr_drill_workload.py:281)已包含日结凭据与文件哈希校验。本次未重做实际恢复，需用候选版本验证恢复点差距不超过 24 小时、业务恢复不超过 1 小时。
- **进程存活与作业成功分别监控。** [发布检查](/wms/docker/release_services.sh:71)核对 5 个常驻容器的数量、运行状态与镜像，并检验 Web 就绪和经营端心跳。建议补充计费、日结、货主导出各自最近成功时间、最长积压与失败范围，现场验证进程存活但业务停滞时能告警。

## 可复核记录

[按用例列出的结果与 PDF 量测](measurements.json)含测试节点、JUnit 摘要和三组分页指标。工程组 117 项，PDF 组 6 项，共 123 通过，失败、错误和跳过均为 0。独立对照实验未计入该通过数。[离线实验](offline_checks.txt)及[结果](offline_checks.json)覆盖临时文件锁、模拟发布、合成容量摘要、旧恢复记录与源码统计。初次离线统计未处理源码字节顺序标记，改以 UTF-8-SIG 解码后完成；未改产品代码。

以下命令在仓库根目录使用独立临时目录。测试均为无库用例，`--reuse-db` 仅作参数约束，本分项没有连接、复用或重建 MySQL 数据库。

```bash
umask 077
export APP_ENV=test PYTHONPATH="$PWD" PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$(mktemp -d /tmp/wms-engineering-XXXXXXXX)"
report=var/assessments/2026-12-12/engineering
WMS_TEST_MANIFEST="$TMPDIR/engineering.json" .venv/bin/pytest --reuse-db -p no:cacheprovider \
  --basetemp="$TMPDIR/eng-tmp" -m 'not django_db and not migrations' -q --tb=short \
  --junitxml="$TMPDIR/engineering.xml" allapp/core/test_coverage_gate.py \
  allapp/core/test_external_acceptance.py allapp/core/test_wms_capacity.py \
  allapp/core/test_release_readiness.py allapp/core/test_release_configuration.py \
  allapp/core/test_release_orchestration.py
WMS_TEST_MANIFEST="$TMPDIR/pdf.json" .venv/bin/pytest --reuse-db -p no:cacheprovider \
  --basetemp="$TMPDIR/pdf-tmp" -m 'not django_db and not migrations' -q --tb=short \
  --junitxml="$TMPDIR/pdf.xml" allapp/reports/test_pdf_resource_limits.py
.venv/bin/python scripts/measure_pdf_resource.py --output "$TMPDIR/pdf-local"
.venv/bin/python "$report/measurements.txt" "$TMPDIR"
.venv/bin/python "$report/offline_checks.txt"
```
