# 四仓协议与联调

每个仓库的 `contracts/platform.json` 只声明该仓库提供或消费的协议。独立发布时，用本次候选代码的四个目录校验，避免工作目录中旧分支混入结果。检查过程不拉取代码、不连数据库、不修改 Release 锁文件。

在助手仓运行。四个目录同级且采用默认仓库名时可省略所有路径参数。

```powershell
python scripts/verify_contracts.py --agent . --erp ../ChipSupply-Procurement-Platform --center ../ChipSupply-Observability --lab ../DeepAgents-Backend-Lab
```

退出码 0 表示四份清单兼容。退出码 1 表示清单缺失、解析失败、仓库角色不匹配或供应方未履行调用方要求。校验会列出对应的协议和缺项。清单匹配后还要在各仓运行行为测试。

| 协议 | 提供方与调用方 | 关键行为 |
|---|---|---|
| `chat.sse` | 助手 API → 助手网页 | 发问与恢复都使用 POST。新会话先通知会话编号。工具增量按调用编号归属。审批中断后沿用会话恢复。错误与结束分开处理。 |
| `orders.http` | ERP → 助手审批服务和 MCP 工具 | 4.0.0 要求所有助手改单携带审批时的 `orderRevision`。候选报价仍使用 `orderQuoteVersion=3`。修改明细须重新比价并遵守原预算。冲突返回 409。详见[采购验收](procurement-acceptance.md)。 |
| `evaluation.http` | 独立评测 API → 中心 | 评测写请求保留会话、来源校验头和幂等键。队列任务返回 202 和 runId。评测不可用时禁止把写入切回聊天。 |
| `diagnostics.http` | 助手 API → 中心 | 1.1.0 增加 GET /api/diagnostics/business-value。分母为零时比率为空，已知费用分币种返回。诊断使用原登录态和 no-store。跨用户统计需要 diagnostics:view。 |
| `sandbox.files` | 后端实验室的参考行为 → 助手沙箱适配器 | 同步参考方法对应助手的异步方法。绝对路径、无效相对路径、按输入顺序逐项返回，二进制与空文件保持原样。线上助手不调用实验室服务。 |

## 订单写入与重试

- 评分策略仍为 `supplier-score-v2`。候选中的物料和供应商各自提供 `quoteRevision`，助手把它们保存为 `partQuoteRevision` 和 `supplierQuoteRevision`。关键字段更改后再恢复，版本仍有变化。旧决策可回放，缺少版本时需重新比价才能新写单。
- `POST /api/orders/create` 写入建单决策和原预算。`PUT /api/orders/update/{id}` 替换明细时，报价带原建单的 `originalDecisionId` 和新比价的 `decisionId`。仅改备注、预计交期时沿用人工确认，不提交明细和报价。
- 建单与明细变更分别使用 `agent-order:` 和 `agent-update:` 前缀。相同幂等键只能重试相同申请。丢失响应时调用 `GET /api/orders/idempotency/{key}`，状态为 `COMPLETED` 时找回原结果，`PROCESSING` 时等待核对。仅当状态为 `ABSENT` 且部署允许时才重发原请求。
- 生成审批卡前，助手 Web 服务验证订单归属，使用 `GET /api/orders/get/{id}` 查询当前单号和版本。写入只使用审批时保存的版本。订单号可能更改，改单回执按原订单 ID 核对。已成功的同一请求可重放，未执行的旧版申请需重新确认。
- ERP 需先完成 Flyway V4 至 V6，确保报价和订单三个更新触发器生效。Web 与 MCP 的 `JAVA_API_BASE_URL`、`JAVA_API_USERNAME`、`JAVA_API_PASSWORD` 应指向同一 ERP 及服务账号。联调期间暂停旧版本写单。

## 变更规则

- `format` 表示清单结构版本。`provides` 记录当前可提供版本，`requires` 记录调用方接受的最低版本。两端主版本必须一致，提供版本需大于等于最低版本。按数字比较各段。
- 向后兼容的新增接口或能力提升次版本，修正实现提升修订版本。改变已有行为或移除接口提升主版本，相关方一起验证。新增依赖需同步登记在校验脚本的绑定表中。
- `operations` 表示可调用的方法和地址，`guarantees` 表示调用方依赖的字段、响应头与行为。先由提供方支持扩展，再提高调用方最低版本。现有基线覆盖表中关键流程，不是所有 API 的完整目录。

## 行为验证

助手仓的 `platform-integration` 在推送、拉取请求和手动触发时校验当前助手版本与另外三仓的 `main`，构建对应 ERP 并记录四个提交号。GitHub 托管运行器只在回环端口 3307 和 3308 暴露两个临时 MySQL 实例。测试使用独立的随机库和临时角色，覆盖跨进程评测、提示词发布与回滚、耗时导入、比价、订单确认和故障恢复，不需要真实模型密钥。未找到唯一的 ERP 包、用例跳过或任一检查失败都会阻断 `isolated-mysql`。本地原生 MySQL 不需要配置 CI 容器专用的 `ISOLATED_DB_ACCOUNT_HOST`。

| 目录 | 定向命令与验证内容 |
|---|---|
| 助手 | `python -m pytest -q src/test/test_platform_contracts.py src/test/test_chat_stream_contract.py` 检查实际 FastAPI 路由归属、主版本冲突、幂等保证缺失和 SDK 二进制传输。使用助手开发依赖，设置 PYTHONPATH 为 src。 |
| 助手网页 | `node --test frontend/src/api/chat.test.js` 覆盖分片解析、并行工具、取消和提前结束。 |
| ERP | `python scripts/run_mysql_tests.py -Dtest=OrderRecoveryMysqlTest` 用隔离 MySQL 运行真实控制器、幂等与订单事务。 |
| 中心 | `python -m unittest discover -s tests -p test_workbench_proxy.py` 用两个回环上游验证清单中的请求转发、权限头和故障隔离。 |
| 实验室 | `python -m unittest discover -s tests -p test_backend_contract.py` 覆盖文件行为、分页和并发编辑。回环或临时目录仅代替外部传输边界。 |

真实 ERP 和聊天审批恢复的验收使用 [隔离环境说明](evidence/README.md) 中的 JAR 和回环 MySQL 设置。再设 `CHIP_PLATFORM_ACCEPTANCE=true`，运行 `python -m pytest -q src/test/test_platform_acceptance.py src/test/test_independent_evaluation.py`。审批用例使用脚本化的模型返回，独立服务测试运行规则评测，均无需付费模型。
