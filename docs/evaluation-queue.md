# 评测执行进程与排队

评测中心显示执行进程心跳、队列数量和最早等待时长。API 在线不代表执行进程在线；worker 每 10 秒更新一次 MySQL 心跳，45 秒未更新视为离线，长任务期间独立更新。心跳在线只说明进程仍可联络，不保证当前任务持续产生进展；任务租约和心跳相互独立。

没有执行进程时任务继续保留在队列。先检查原生 `python -m agent.evaluation.worker` 进程及日志，再恢复 worker；不要重新点“开始评测”创建替代任务。`GET /api/evaluations/queue` 需要原 `evaluation:view` 或维护权限，显示生成时间、执行模式、排队和心跳状态，不提供虚假的完成时间。

任务、配对实验、失败回放支持 `Idempotency-Key`，同一账号同一操作在 24 小时内以相同标识和相同规范化正文重试会返回原运行 ID；正文不同返回 409。实验的两组任务、回放关联和幂等记录原子提交，不会留下半组实验。客户端在本页的一次提交/网络重试中保留标识，确认成功后才开始下一次新操作；刷新页面意味着重新开始，先核对原任务。已过期标识明确拒绝，不把过期重试静默变成新任务。

worker 新增 `evaluation_workers` 的 SELECT/INSERT/UPDATE/DELETE 权限，执行项目 `scripts/grant_prompt_worker.py`；它不授权业务表写入、ERP 凭据或发布状态修改。任务去重表由 API 写入，worker 不需要此权限。

排队取消即终态；运行中的取消保留已完成证据。租约过期由原恢复机制处理，旧 claim 无法因进程心跳在线而继续写入。研究实验、回归回放即使全部通过，也不能代替原配对发布门禁。

隔离故障验证覆盖空闲/长任务心跳、停止/过期、恢复、并发创建和租约失效；运行 `python -m pytest src/test/test_evaluation_operations.py src/test/test_evaluation_queue_mysql.py src/test/test_prompt_lifecycle.py`，数据库测试仅创建并删除随机测试库。
