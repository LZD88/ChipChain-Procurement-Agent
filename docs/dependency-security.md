# 依赖安全

四个仓库都启用了每周 Dependabot，更新范围包括运行时依赖和 GitHub Actions。

CI 中执行：

- Agent：`npm audit --audit-level=high`，对 `requirements.txt` 执行 `pip-audit`，并用 `pip check` 校验已安装依赖图
- Backend Lab：对 `requirements.txt` 执行 `pip-audit`
- Observability：对 `requirements.txt` 执行 `pip-audit`
- ERP：Dependabot 跟踪 Maven 与 Actions；测试和构建由 `verify.yml` 覆盖

## Pillow 正式版复验

输入护栏通过 `nemoguardrails → fastembed` 引入 Pillow。[上游公告](https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9) 指定的修复版本为 13.1.0。保留原有推送和 PR 审计，未给 Pillow 增加例外。

`Pillow stable recheck` 进入默认分支后，每天北京时间 09:17 查询 PyPI，也可在 Actions 中手动运行。只有 13.1.0 或更高正式版存在未撤回的发行文件时，才会调用与主流程相同的依赖审计，并验证实际安装版本。查询失败会报错。只有发布检查成功、复验作业跳过，表示仍在等正式版。

复验只读，不修改依赖、不部署，也不会改变之前失败的检查。复验通过后，在 `Agent quality checks` 重新运行失败的作业。确认项目已采用修复版后，可移除临时复验工作流及脚本，保留共用的审计步骤。

## 当前例外

`orjson 3.13.0` 是 `langgraph-checkpoint-mysql`、`langgraph-sdk` 和 `langsmith` 的间接依赖，已在 `pyproject.toml` 显式固定。Dependabot 可以在出现新版本时发起更新；上游不再依赖或公告修复后应移除该固定。以下 4 条公告目前没有可用的修复版本，CI 显式忽略并在每次依赖升级时重新评估：

- `PYSEC-2026-4403`
- `PYSEC-2026-4404`
- `PYSEC-2026-4405`
- `PYSEC-2026-4406`

`filelock 4.5.0` 是 `huggingface_hub` 的间接依赖，显式固定用于保证解析、扫描和复现一致；升级时继续执行 `pip check` 和 `pip-audit`。

Dependabot 阻止 `PyMySQL >=1.2.0,<2.0.0`，因为 `aiomysql 0.3.2` 与 PyMySQL 1.2.x 的字节转义 API 不兼容。`aiomysql` 支持 PyMySQL 1.2.x 后移除该例外。

不要让 Dependabot 自动合并安全相关 PR；仍要运行相关测试和 OCR。
