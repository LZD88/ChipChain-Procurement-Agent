# 评测认领与恢复

四种队列模式（规则、工作流安全、提示词候选、实验）使用同一套逐任务认领保护。进程心跳只表示 worker 存在，不能授权结果写入。worker 将认领时的原始 token 传入执行入口，不能从运行记录重新取得并冒用后续持有者的 token。有效 token、RUNNING 状态、数据库 UTC 租约和取消状态在每次案例/断言原子写入及终态冻结的事务内核对；过期或已结束的 writer 无法覆盖证据。

每次认领递增 `execution_generation`，案例及断言记录所属代次。当前报告只读取当前代次；完整终态还要求预期案例、重复次数和原始断言全部属于该次执行。恢复前部分结果不能填补恢复后的缺项。认领、恢复动作留下代次审计，不公开原始 token。旧终态默认代次0，继续原样读取，不重算指纹。恢复后重跑仍会使用原安全预算和隔离环境，实验不会取得发布资格。

worker 使用 `EVALUATION_WORKER_LEASE_SECONDS` 同时控制初始租约与续租，续租间隔不超过2秒且不超过租约三分之一。数据库读取/续租失败或取消后停止授权持久化，异步任务被取消。同步规则放在线程中执行：Python 不能强杀线程，所以失租后丢弃结果、不进行后续写入；这不承诺立即终止任意同步代码。进程关闭的取消向上传递，不能被当成成功吞掉。

连续失租时，前两次分别等 30 秒、60 秒再排队。Worker 会跳过仍在等待的任务，继续领取其他评测。第 3 次失租标记为失败，报告记录 `worker_lease_retry_exhausted` 和失租次数。已请求取消的任务在失租后标记为已取消。

有评测维护权限的用户可在失败报告中点击「重新运行」。新任务沿用原套件和配置，原报告继续可查。双臂实验等两组结束后重新建一对。提示词发布评测从发布页重新创建。部署或测试数据已变化时，页面会提示按当前环境新建评测。

## 升级与回退

1. 停止所有旧评测 worker，确认没有在执行的任务；活跃任务按原取消/租约恢复流程核对，不能直接启动新旧混合 writer。
2. 备份代表性旧终态报告与数据定义。API 初始化会给 `evaluation_runs`、`evaluation_cases`、`evaluation_assertion_results` 增量增加 `execution_generation BIGINT UNSIGNED NOT NULL DEFAULT 0`。同时为 `evaluation_runs` 增加可空的 `retry_not_before`，已有排队任务可正常领取。迁移可重复，使用数据库命名锁串行，不改原业务记录。
3. 先升级 API 初始化迁移，再启动同版本 worker。worker 以只读方式检查三表字段齐备，缺失时拒绝启动；专用 worker 账号无需新增 DDL 权限，继续原表级权限。
4. 公开 API 健康不代表 worker 在线；同时检查 worker 心跳和实际进程。Windows 原生启动继续由项目启动器和配置 VM 管理，不需要 Docker Desktop。
5. 回退前先停止 worker；新增字段保留，终态报告/业务事件保留。只能回到具备同样认领和代次保护的版本；旧无保护 writer 不可混跑或作为故障绕过手段。

人工反馈导入是独立、受权的人工来源报告事务，保留 incomplete 标签；不能通过通用队列写接口制造成功结果。纯本地 CLI 生成内存报告，不操作队列。原 `write_case`、`write_assertion` 拆分队列写入口默认拒绝；维护工具应使用有效认领的原子 `persist_execution`，而不是凭进程心跳或直接完成排队任务。

## 验证

`python -m pytest -q src/test/test_execution_integrity.py src/test/test_evaluation_worker.py src/test/test_evaluation_repository_mysql.py src/test/test_evaluation_queue_mysql.py src/test/test_evaluation_end_to_end_mysql.py src/test/test_prompt_lifecycle.py`

数据库测试只创建随机隔离库，使用假模型和固定场景。新增用例验证四模式旧认领拒绝、终态冻结、取消优先、代次不混合、案例/断言事务回滚、重复迁移与旧报告兼容、短租约长任务续租、取消和续租故障。GitHub Actions 包含这些回归，无需生产凭据或真实模型；云端是否通过需以推送后的实际工作流为准。
