# 评测数据库隔离

在线库负责会话、权限、原始反馈、提示词发布状态和脱敏失败收件箱。评测库保存版本化套件、历史运行、任务、断言、基线、失败案例、复核记录和只读提示词快照。两者使用不同的 MySQL 进程及独立数据盘。用同一实例中的两个库会在启动检查时被拒绝。

## 新环境

- 在 Linux 虚拟机按观测中心仓库的 Compose 配置准备独立的 `evaluation-mysql`，只在内部网络开放。原生部署可以使用独立 MySQL 8 实例和空库 `evaluation_db`。设置 `EVALUATION_DB_HOST`、`EVALUATION_DB_PORT`、`EVALUATION_DB_NAME`。所有命令在助手项目目录用 `PYTHONPATH=src` 执行。
- 在线库管理员在初始化会话表后单独运行一次 `python -m agent.schema_init`，仅这一次设置 `EVALUATION_PROVISION_SOURCE=1` 以及 `EVALUATION_SOURCE_USER`、`EVALUATION_SOURCE_PASSWORD`、`RELEASE_SOURCE_USER`、`RELEASE_SOURCE_PASSWORD`。评测的在线账号只能读取会话、授权、回放原文和提示词，更新审核字段、写审核记录和确认已送达的脱敏草稿。
- 对空评测库运行 `python -m agent.evaluation.database_init --grants`。仅本次进程提供 `EVALUATION_ADMIN_DB_USER`、`EVALUATION_ADMIN_DB_PASSWORD`，并分别设置 `EVALUATION_DB_*`、`EVALUATION_API_DB_*`、`EVALUATION_RELEASE_DB_*` 的 USER 与 PASSWORD。使用新的专属账号，脚本不回收其他软件历史授予的权限。默认账号来源为 localhost，容器部署在专用网络内用 `EVALUATION_DB_ACCOUNT_HOST=%`。
- API 只需在线库地址、来源账号和评测 API 账号。Worker 仅需评测地址、Worker 账号及其实际使用的模型配置。发布进程读取在线发布状态和离线报告。不要将管理员密码传入这三个常驻进程。
- 已经初始化过独立评测库的环境，升级后以评测管理员再执行一次 `python -m agent.evaluation.database_init --grants`。原报告保留，Worker 需要读回当前执行批次的审计信息才能生成报告。命令行、原生启动器和 Compose 的评测进程直连时只使用 `EVALUATION_MODEL_API_KEY`。切换前配置专属密钥，规则检查不需要填写。原生网关模式仅使用 `LLM_GATEWAY_EVALUATION_KEY`，不会切回直连。

## 线上失败案例同步

打开待审页会优先同步当前账号最近 100 条草稿。后台按创建时间从早到晚处理，每轮先取 100 条，满批时依次增至 200、400、500 条，整轮最多 1200 条，投递与清理共用 5 秒预算。评测库提交成功后才确认来源。重复投递保留已审核的结果。

评测服务的 `/metrics` 提供未同步数量 `agent_failure_inbox_pending` 和最久等待秒数 `agent_failure_inbox_oldest_seconds`，只统计 30 天保留期内的数据。观测中心对最久等待超过 300 秒、持续 120 秒的情况告警。来源不可读时指标未知，排查时先检查评测库连通性和来源账号权限。

## 从单库迁移

1. 备份源库，停止旧评测 API、Worker、发布操作和旧版助手写入。等运行中的任务完成后再切换。保留原库，先准备空目标库，不要提前执行空库初始化。
2. 在迁移进程额外设置源库的 `MYSQL_*` 只读连接和 `PYTHON_DOTENV_DISABLED=1`。执行 `python -m agent.evaluation.database_init --copy-legacy --grants`。源端使用一致性快照，按 128 行读取。目标事务原子复制评测表、提示词版本和配对审计。跳过临时心跳、登录态与业务数据。新库记录源实例、库名及各表行数。
3. 对账各表行数，抽查历史报告、原任务编号、审计关联和幂等键。重复执行同源迁移只返回初次结果，不能增量同步。遇到活动任务、不同来源或目标已有数据时先查明原因。不要清空已有库。
4. 关闭旧进程后启用新配置。访问评测服务 `/health` 并核对 Worker 心跳、原报告、本人反馈和发布门禁。启动初期如需撤回，先停写，确认目标端没有新增任务再恢复旧版连接。有新增记录时保留两个库，对账补齐后再回退。

## 故障边界

评测数据库中断不会阻塞在线比价。线上失败以脱敏内容暂存在在线库，送达确认后删除，最多保留 30 天。评测端以请求编号去重，重复投递不会覆盖复核结论。离线报告不可用时禁止按旧证据发布。在线库故障会影响评测登录和选取新线上样本，已冻结输入的离线任务仍由 Worker 处理。单台虚拟机故障仍可能同时中断两个实例。

## 独立提示词发布服务

- 在线聊天进程监听 8090，只读写在线数据。评测 API 监听 8091，评测 Worker 单独运行。发布 API 监听 8092，处理 `/api/prompt-releases/`，保留原登录态和操作权限。Vite、助手容器和观测中心分别代理到对应进程，观测中心只允许读取发布数据。
- 本机用 `python -m uvicorn api_view.release_main:app --host 127.0.0.1 --port 8092`。在线端按 `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE` 定位，账号为 `RELEASE_SOURCE_USER` 和 `RELEASE_SOURCE_PASSWORD`。只有这次连接需要发布状态和审计写权限。离线证据端用 `EVALUATION_RELEASE_DB_USER` 和 `EVALUATION_RELEASE_DB_PASSWORD`。无需传入模型密钥。各进程使用同一代码、策略、公开模型地址与版本配置。
- 启动和回滚只检查在线库。配对、门禁、灰度和转正读取独立评测证据，断库或证据过期均不得发布。恢复后可重新发起。聊天仍按在线状态选版本并执行自动止损。
