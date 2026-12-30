# 采购收尾验收

**通过标准**　物料有歧义就先问清，淘汰报价不影响排名，确认后失效的报价不建单，成功重试只返回原单。以下金额均为隔离样例，不代表实际采购节省。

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
| 审批时拒绝 | 没有认领、ERP 派发、订单或幂等占位。 |
| 审批通过后、实际写单前，将单价改成 19 元或 9.99 元 | 两种情况都返回报价冲突。原申请失效，恢复原价也不能重试建单。 |
| 单独变更合作状态、信用、供应商、起订量、交期、封装、型号、单位、温度等级或规格 | 每种变更都要重新比价并确认。不得自动换供应商。 |
| 价格降至 9.99 元后重新比价并批准 | 新决策创建一张待审核订单，100 片、总额 999 元。再调价并重试成功的原请求，订单 ID 和单号不变。 |
| ERP 已提交，助手在收到回执前退出 | [重启验收](../src/test/test_chat_restart.py)核对原单，只能有一次审批和一次派发。 |

每条比价从有签名的 MCP 工具进入，回读 MySQL 证据并按对应版本回放。下单使用真实审批中断、恢复及 ERP 接口。测试脚本指定工具调用和批准或拒绝的选择，不调用付费模型。冲突时校验订单、明细、幂等记录和业务事件都没有增加。

## 如何复验

使用助手开发环境、Java 17 或以上、Maven 和独立的本地 MySQL 8 测试实例。确保两个仓库的 `orders.http` 都为 2.0.0。用测试终端提供 `MYSQL_HOST=127.0.0.1`、`MYSQL_PORT`、`MYSQL_USER`、`MYSQL_PASSWORD`。账号需能创建并清理临时库。不要连接日常库或生产库。为运行重启用例，助手工作树内不放 `.env`。

以下命令从助手仓库根目录执行，假设 ERP 在同级目录。若两个工作树不相邻，只调整第一行。

```powershell
$erp = (Resolve-Path ../ChipSupply-Procurement-Platform).Path
if ($env:MYSQL_HOST -ne '127.0.0.1' -or !$env:MYSQL_PORT -or !$env:MYSQL_USER -or !$env:MYSQL_PASSWORD) {
    throw '请设置隔离 MySQL 实例的连接信息'
}
$env:PYTHON_DOTENV_DISABLED = '1'
Push-Location $erp
try {
    python scripts/run_mysql_tests.py '-Dtest=QuoteCandidateMysqlTest,OrderRecoveryMysqlTest,AgentOrderPolicyTest,OrderIdempotencyServiceTest'
    if ($LASTEXITCODE) { throw 'ERP 定向测试失败' }
    python scripts/run_maven.py -q package -DskipTests
    if ($LASTEXITCODE) { throw 'ERP 打包失败' }
    $jars = @(Get-ChildItem ./target/ChipSupplyProcurementPlatform-*.jar)
    if ($jars.Count -ne 1) { throw '请确认本次构建的 ERP 包唯一' }
    $env:CHIP_QUOTE_ERP_JAR = $jars[0].FullName
} finally { Pop-Location }
$env:PYTHONPATH = 'src;src/test'
$env:CHIP_PLATFORM_ACCEPTANCE = 'true'
python -m pytest -q -rs src/test/test_quote_part_match.py src/test/test_quote_ranking.py src/test/test_policy_equivalence.py src/test/test_procurement_compare.py src/test/test_durable_order.py src/test/test_order_reconciliation.py
if ($LASTEXITCODE) { throw '采购规则测试失败' }
python -m pytest -q -rs src/test/test_procurement_acceptance.py src/test/test_chat_restart.py
```

固定跨仓验收文件包含 15 项，重启用例另有 1 项。出现失败、报错或跳过均不能签收。CI 的 [platform-integration](../.github/workflows/quality.yml) 还会检查接口协议、故障恢复及审批到入库对账。

## 出现冲突时怎么处理

- `QUOTE_REQUIRED` 表示缺少原报价。核对助手和 ERP 的协议版本，重新比价。
- `QUOTE_CHANGED` 表示确认条件与建单时的有效数据不一致。查看原决策和最新报价，确认新方案后再批准。
- `QUOTE_EXPIRED` 表示 ERP 写入前报价已过原有的 15 分钟有效期。重新比价，不能延长旧决策的期限。
- 网络超时不等于建单失败。先按原幂等键核对 ERP 结果，避免重新发起另一笔采购。人工录单沿用原流程。
