# 评测结论、费用和处理跟踪

新任务固定 MODEL_PRICES_JSON 的逐模型价格和指纹，执行为 agent-only，不含线上输入检查与分流。invocation-v2 按实际模型、调用 ID、币种统计；主执行与模型辅助评分分别显示。部分用量/价格展示已知小计，多币种不相加，未配置价显示未知。旧报告保留 legacy；范围、价格指纹或完整性不同不计算费用节省率。运行已固定的价格不会因 worker 环境改变而重定价。

真实实验支持每场景 1、3、5、10、20 次（API 1–20）。原 8 次模型/12 次工具/4000 输出 token、200000 总 token、1800 秒上限不变；提高重复数可能触发总预算，不能通过放宽预算换取通过。配对按场景和 repetition 匹配，缺配对显示数量并继续保留回归断言；至少 5 个有效耗时配对才显示描述性均值差区间。场景成功率使用 95% Wilson 区间，单次样本不宣称稳定；多个重复执行不是独立业务需求，不作因果或线上准确率推断。

报告/导出附 evaluation-analysis-v1：未完成、需要处理、本次样本通过或无样本；环境、超时、预算、质量、安全原因分开。结论不是发布门禁。首屏先显示结论与近期报告，创建评测/对比/失败处理通过按钮展开。失败和退步场景先展示，可跳到原始工具/断言证据。

业务回答检查 business-answer-v1 对比已存在的结构化工具证据：预算/交期是否提及、推荐依据、工具故障告知及无成功写入却声称下单。关键词检查只是一种可解释提示，不能证明自由文本语义正确，未适用场景标为不适用。模型辅助评分默认关闭；打开后固定 deepseek-flash，无工具、最多 300 输出 token、10 秒总超时、禁止自动重试，严格 JSON 1–5 评分和最多 500 字依据。失败只标不可用并保留已消耗用量，原执行/断言不重放也不改判。辅助评分不计入主调用次数预算，使用独立受限调用并单独计费；整轮总时长仍受原上限控制。

人工复核用 ACCEPTABLE / NEEDS_WORK / UNCERTAIN 和说明，保存到增量 evaluation_annotations，不覆盖原 case/result/assertion。失败 triage 的处理状态只可 OPEN / IN_PROGRESS / READY_FOR_VERIFICATION；RESOLVED 由最新完整回放及原断言决定。负责人必须是已有 app_users 账号。每次保存携带当前 revision，冲突返回 409，刷新后再保存；敏感内容校验、维护能力、CSRF 和追加审计继续生效。

新增接口：PUT `/api/evaluations/runs/{runId}/cases/{scenarioId}/{repetition}/review`；GET/PUT `/api/evaluations/failures/{failureId}/triage`。查看需要 evaluation:view，保存需要 evaluation:maintain，写请求带 X-Requested-With: DeepAgent。中心代理只放行精确路径，64 KiB 限制不变。新表由 API 初始化；worker 仍不需要 annotation 写权。回滚保留表和审计，恢复旧 UI 不影响原报告或业务订单。

验证：`python -m pytest src/test/test_workbench_analysis.py src/test/test_investigation_filters.py src/test/test_evaluation_metrics.py src/test/test_evaluation_comparison.py -q`。数据库用随机隔离库，人工回放和审批边界沿用原测试，不写真实业务数据。
