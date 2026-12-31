# 采购固定验收

**通过标准**　买对物料和单位，按有效报价写单，改单不超原预算，成功重试不重复写。以下金额只用于隔离验收。

[本轮验收结果与性能数据](evidence/procurement-freeze.md) · [5 分钟答辩演示](procurement-evidence-demo.md) · [采购助手操作图解](user-guide/README.md#修改待审核订单)

## 固定场景

在[跨仓验收](../src/test/test_procurement_acceptance.py)中输入「标准比价：100片AX100，预算1600元，10天内交付」。测试使用专用数据，日常库不需要录入这些物料。

| 物料 | 型号和封装 | 单价 | 交期 | 预期 |
|---|---|---:|---:|---|
| P-1 | AX100 QFN | 10 元 | 10 天 | 推荐，总额 1000 元 |
| P-2 | AX100 QFN | 15 元 | 8 天 | 合格，排第二 |
| P-3 | AX100 QFN | 1 元 | 9 天 | 供应商已停供，保留淘汰原因，不能影响排名 |
| P-4 | AX1000 SOP | 1 元 | 1 天 | 型号不同，不进入本次候选排名 |

| 操作 | 必须看到的结果 |
|---|---|
| 只输入 AX10，或让 AX100 同时有 BGA 和 QFN | 先列物料编码和规格，不给推荐。指定 P-1 或 AX100 BGA 后可以重新比价。 |
| 外形相同，温度等级不同 | 仍需确认。可按物料编码选择。 |
| P-1 改为按套供货，仍请求 100 片 P-1 | 保留原需求的“片”，提示确认单位，不将 100 片自动换算为 100 套。明确改为 100 套后再比价。 |
| 审批时拒绝 | 没有认领、ERP 派发、订单或幂等占位。 |
| 审批通过后、实际写单前，将单价改成 19 元或 9.99 元 | 两种情况都返回报价冲突。原申请失效，恢复原价也不能重试建单。 |
| 单独变更合作状态、信用、供应商、起订量、交期、封装、型号、单位、温度等级或规格 | 每种变更都要重新比价并确认。不得自动换供应商。 |
| 第一次写单前发生 10 → 19 → 10 元，或停供后恢复 | 即使最终值相同，旧报价也失效。用新的决策重新批准后才建单。 |
| 价格降至 9.99 元后重新比价并批准 | 新决策创建一张待审核订单，100 片、总额 999 元。再调价并重试成功的原请求，订单 ID 和单号不变。 |
| ERP 已提交，助手在收到回执前退出 | [重启验收](../src/test/test_chat_restart.py)核对原单，只能有一次审批和一次派发。 |

## 待审核订单怎么验

每个场景都从独立的待审核单开始。原单为 100 片 × 10 元，共 1000 元，**预算上限为 1600 元**。审批与 ERP 审核分开。下表验证助手审批及 ERP 写入，订单不得自动进入采购中。

| 操作 | 必须看到的结果 |
|---|---|
| 改成 200 片，共 2000 元 | 即使新比价给出 3000 元预算，也只能使用原预算 1600 元。卡片阻止提交，服务端同样拒绝。原单仍为 1000 元。 |
| 改成 160 片，恰好 1600 元 | 在当前会话重新比价并批准后修改原单。重试只返回原结果，订单数和采购成效中的建单数不增加。 |
| 没有新决策、未批准、拒绝，或拿另一张订单的审批来提交 | 拒绝变更，不占用该比价决策，不改原单。 |
| 改成 120 片，批准后单价从 10 元变为 12 元 | 要求重新比价。原明细仍为 100 片、单价 10 元。 |
| 120 片申请获批后延迟送达，另一会话先完成 140 片改单 | 旧申请返回 `ORDER_REVISION_CONFLICT`，ERP 保留 140 片，只产生一次修改。 |
| ERP 改号后发起 120 片改单 | 审批卡、回执和重试结果均使用新号，原订单 ID 不变。 |
| 改成 120 片，ERP 已提交但响应丢失 | 按改单幂等键找回同一张 1200 元订单。仅增加一条改单记录和一个业务事件。 |
| 改单请求未送达 ERP | 提示暂未查到本次改单记录。再次核对不重发修改，原单仍为 100 片、1000 元。 |
| 只改备注和预计交期 | 仍需确认，无需新报价。拒绝不写入。批准后金额及原明细 ID 保持不变。 |
| 从另一个会话发起备注修改，审批前刷新 | 只有发起变更的会话恢复该卡片，显示原订单号及原预算。拒绝后刷新不再出现。 |

固定文件共 **27 项**，含物料与单位 2 项、报价条件变化 12 项、条件恢复 2 项、重新下单与拒绝 2 项、改单与会话恢复 9 项。每次比价都经签名 MCP 工具，回读 MySQL 证据并按对应版本回放。审批中断、恢复和 ERP 写入使用真实实现。测试脚本指定模型选择的工具及批准或拒绝的操作，不调用付费模型。

## 如何复验

使用助手开发环境、Java 21、Maven 和独立的本地 MySQL 8 测试实例。助手和 ERP 的 [订单协议](platform-contracts.md) 均需为 `4.0.0`。使用不含 `.env` 的助手工作树，避免重启用例跳过。用测试终端提供 `MYSQL_HOST=127.0.0.1`、`MYSQL_PORT`、`MYSQL_USER`、`MYSQL_PASSWORD`。请核对端口确实属于独立测试实例，账号能创建、迁移、清理临时库和创建触发器。禁止指向日常库或生产库。

以下命令从助手仓库根目录执行，假设 ERP 在同级目录。若两个工作树不相邻，只调整第一行。

```powershell
$erp = (Resolve-Path ../ChipSupply-Procurement-Platform).Path
if (Test-Path -LiteralPath .env) { throw '请使用不含 .env 的隔离工作树' }
if ($env:MYSQL_HOST -ne '127.0.0.1' -or !$env:MYSQL_PORT -or !$env:MYSQL_USER -or !$env:MYSQL_PASSWORD) {
    throw '请设置隔离 MySQL 实例的连接信息'
}
$env:PYTHON_DOTENV_DISABLED = '1'
Push-Location $erp
try {
    python scripts/run_mysql_tests.py '-Dtest=AgentOrderPolicyTest,OrderRecoveryMysqlTest,OrderIdempotencyServiceTest,DocumentConsistencyMysqlTest,FlywayMigrationMysqlTest,QuoteCandidateMysqlTest'
    if ($LASTEXITCODE) { throw 'ERP 定向测试失败' }
    python scripts/run_maven.py -q package -DskipTests
    if ($LASTEXITCODE) { throw 'ERP 打包失败' }
    $jars = @(Get-ChildItem ./target/ChipSupplyProcurementPlatform-*.jar)
    if ($jars.Count -ne 1) { throw '请确认本次构建的 ERP 包唯一' }
    $env:CHIP_QUOTE_ERP_JAR = $jars[0].FullName
} finally { Pop-Location }
$env:PYTHONPATH = 'src;src/test;.'
$env:CHIP_PLATFORM_ACCEPTANCE = 'true'
python -m pytest -q -rs src/test/test_quote_part_match.py src/test/test_quote_ranking.py src/test/test_policy_equivalence.py src/test/test_procurement_compare.py src/test/test_durable_order.py src/test/test_order_reconciliation.py
if ($LASTEXITCODE) { throw '采购规则测试失败' }
python -m pytest -q -rs src/test/test_procurement_acceptance.py src/test/test_chat_restart.py
if ($LASTEXITCODE) { throw '跨仓验收失败' }
```

最后一条 pytest 应显示 **28 passed**，含固定 27 项和进程重启 1 项。出现失败、报错或跳过均不能签收。CI 的 [platform-integration](../.github/workflows/quality.yml) 会检出 ERP 主分支的代码构建 JAR，发布前要确认两边的协议已配套。

## 出现冲突时怎么处理

- `QUOTE_REQUIRED` 表示缺少原报价。核对助手和 ERP 的协议版本，重新比价。
- `QUOTE_CHANGED` 表示报价条件、版本或申请明细不符。查看原决策和最新报价，确认新方案后再批准。
- `QUOTE_EXPIRED` 表示 ERP 写入前报价已过原有的 15 分钟有效期。重新比价，不能延长旧决策的期限。
- `ORIGINAL_BUDGET_EXCEEDED` 表示超过原预算。减少采购量或调整方案后重新比价。提高新报价的预算不能修改原额度。
- `ORIGINAL_ORDER_REQUIRED` 表示原单、建单决策或原预算无法核对。请在 ERP 核实。旧单不从备注推算预算。
- `ORDER_STATE_CONFLICT` 表示原单已不允许修改。刷新并核对 ERP 状态。
- `ORDER_REVISION_CONFLICT` 表示当前版本与审批时不符或旧审批缺少版本。核对订单后重新确认，修改明细需重新比价。
- 网络超时先按建单或改单各自的幂等键核对 ERP 结果，避免重复提交。人工录单沿用原流程。
