# 回答反馈与评测管理

助手回答下方及顶部“回答反馈与证据”可查看请求、决策事件、订单认领与回归关联。点击反馈，选择事实错误、遗漏条件、证据不符或未解决问题，填写说明后提交。仅请求本人最近7天内已结束的 success/failure 可提交；一请求一反馈，网络重试返回原记录。内容有长度限制且先脱敏。问题/回答摘录是用户提供证据，不是服务端认证的完整转录，不直接变成安全断言。

中心评测页展开“反馈审核与评测管理”，维护者填写审核依据，采纳后选择已有检查模板导入。导入保留原反馈、来源请求和已结束的人工问题来源报告，标明 incomplete/人工上报，不伪装成模型实测失败。重跑继续使用冻结 fixture 和原模板断言，不访问真实订单。反馈和源报告一对一，重复导入不会重复创建案例；导入后不可改判审核。原执行状态不变，只有后续完整回放通过原断言才认定回归修复。

套件管理按 suiteId + version 维护分类、难度、来源、回归/验收/训练用途与审核状态。内置目录默认 REVIEWED/regression；自定义发布套件默认 DRAFT。内容版本通过原 `POST /api/evaluations/suites/publish` 发布，指纹与版本仍不可变；管理元数据独立 revision 和审计。创建新任务必须匹配 REVIEWED 和用途，训练用途不能作为验收/回归。执行快照包含审核元数据的身份摘要，不因管理后续修改而覆盖旧套件。可在创建任务时选回归或验收用途，原发布配对评测及安全预算保持原规则。

辅助模型输出记录 `grounded-complete-clear-v1` 标准。校准只看 AVAILABLE 与人工 ACCEPTABLE/NEEDS_WORK 的有效配对；三个维度均≥3为参考可接受，UNCERTAIN 不入分母。按标准版本与模型分组，展示分歧并可进入原场景。该阈值是分歧检索工具，不是业务正确率，不控制发布门禁。

接口均使用现有 Cookie 和写入来源标记 `X-Requested-With: DeepAgent`，数据响应 no-store。本人提交/查看 `/api/feedback`，证据 `/api/feedback/requests/{id}/evidence`；中心 GET `/api/evaluations/feedback|governance|calibration`，PUT `/feedback/{id}/review`、`/governance/{suiteId}/{version}`、POST `/feedback/{id}/import`。中心维护者可看反馈审核列表，普通评测查看者只看本人反馈；订单细节仍需 ERP 重新授权。

API 初始化增量 `answer_feedback`、`evaluation_suite_governance` 表；worker 不增加这两表的写入需求。回滚先中心后 API/worker，保留新表、人工意见和审计，不回填旧诊断原文。诊断7天后仍可查看本人已保存反馈及回归关联；反馈不自动删除，管理员应按项目数据保留政策管理备份和清理。

前端按 ChatWorkspace、提示词管理、反馈/决策详情和图表分包，构建输出为静态文件；实际冷加载受缓存和网络影响，包体积不是响应延迟承诺。

GitHub Actions 在 push/pull_request/workflow_dispatch 运行前端测试构建及随机 MySQL 库后端回归。数据库是 GitHub 托管 Linux runner 上的临时 MySQL 服务，不需要 Docker Desktop。模型地址指向不可用本地占位，测试用假模型，不运行手动真实 provider 或跨项目采购验收。CI 配置只有一次性测试口令，不接收生产秘密；本地等价命令见工作流和测试文件。工作流本次没有推送，云端执行须在用户后续提交后确认。

测试：`python -m pytest src/test/test_quality_loop.py src/test/test_queue_metrics.py -q`，数据库测试仅创建/删除随机隔离库。队列指标每15秒有界采样，读取失败输出 NaN，避免把不可达当作在线或恢复。
