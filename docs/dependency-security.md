# 依赖安全

四个仓库都启用了每周 Dependabot，更新范围包括运行时依赖和 GitHub Actions。

CI 中执行：

- Agent：`npm audit --audit-level=high`，对 `requirements.txt` 执行 `pip-audit`，并用 `pip check` 校验已安装依赖图
- Backend Lab：对 `requirements.txt` 执行 `pip-audit`
- Observability：对 `requirements.txt` 执行 `pip-audit`
- ERP：Dependabot 跟踪 Maven 与 Actions；测试和构建由 `verify.yml` 覆盖

## 当前例外

`orjson 3.13.0` 是 `langgraph-checkpoint-mysql`、`langgraph-sdk` 和 `langsmith` 的间接依赖，已在 `pyproject.toml` 显式固定。Dependabot 可以在出现新版本时发起更新；上游不再依赖或公告修复后应移除该固定。以下 4 条公告目前没有可用的修复版本，CI 显式忽略并在每次依赖升级时重新评估：

- `PYSEC-2026-4403`
- `PYSEC-2026-4404`
- `PYSEC-2026-4405`
- `PYSEC-2026-4406`

`filelock 4.5.0` 是 `huggingface_hub` 的间接依赖，显式固定用于保证解析、扫描和复现一致；升级时继续执行 `pip check` 和 `pip-audit`。

Dependabot 阻止 `PyMySQL >=1.2.0,<2.0.0`，因为 `aiomysql 0.3.2` 与 PyMySQL 1.2.x 的字节转义 API 不兼容。`aiomysql` 支持 PyMySQL 1.2.x 后移除该例外。

不要让 Dependabot 自动合并安全相关 PR；仍要运行相关测试和 OCR。
