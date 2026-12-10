# 四仓 Release 联调复现

`release-commits.json` 固定本次联调的四个 GitHub 提交。采购助手的发布版本是 `v0.3.0`，清单固定本次发布前的主干提交，ERP、观测中心、后端实验室均按完整 SHA 检出。清单使用本地目录名 `ChipSupply-Teaching-Platform` 与旧验收脚本兼容，对应的 GitHub 仓库是 `ChipSupply-Procurement-Platform`。联调工具与记录随本次 Release 发布。每次发版准备应使用计划发布的源码组合重跑，再附上本次生成的证据。

## 环境

准备 Git、Python 3.12、Node.js 22 或更新版本、Java 17 或更新版本、Maven 3.9、Promtool 2.55.1，以及专用 MySQL 8 测试实例。给 MySQL 临时账号创建和清理测试库的权限，从当前进程注入以下变量。

| 变量 | 值 |
| --- | --- |
| `MYSQL_HOST` | 本机隔离 MySQL 的回环地址，使用 `127.0.0.1` |
| `MYSQL_PORT` | 端口，默认 3306 |
| `MYSQL_USER`、`MYSQL_PASSWORD` | 临时测试账号和密码 |
| `MYSQL_CONNECT_TIMEOUT` | 可选，默认 5 秒 |

从清单指定的提交创建两个 Python 环境。采购助手环境安装 `requirements.txt`、`pytest`、`pytest-asyncio`，后端实验室环境安装其 `requirements.txt`。观测中心的 Python 用例复用采购助手环境中的 PyYAML。两个环境和测试数据库准备好后，将下面的 Python 路径替换为对应环境的解释器。工具已加入 PATH 时可以省略相应参数。Java 要解析为 JDK 下的 `bin/java`，否则用 `--java` 指定路径。

## 从空目录运行

从包含本脚本及清单的 Release 源码目录执行。示例为 Windows PowerShell，JDK、Maven 和 Promtool 路径按本机安装位置填写。

```powershell
python scripts/reproduce_release.py `
  --workspace C:/Temp/chip-release-repro `
  --agent-python C:/Temp/agent-env/Scripts/python.exe `
  --lab-python C:/Temp/lab-env/Scripts/python.exe `
  --java C:/Tools/jdk/bin/java.exe `
  --maven C:/Tools/maven/bin/mvn.cmd `
  --promtool C:/Tools/prometheus/promtool.exe
```

1. 脚本从 GitHub 检出四个固定提交，核对 SHA 和工作树，并从该 ERP 源码重新构建 Jar。
2. 用固定测试输入走比价、助手人工审批、ERP 审核与入库、发票和三单对账。测试启动临时端口的真实 ERP，核对库存只更新一次，退出时关闭 ERP 并清理随机 MySQL 库。
3. 验证 Worker 执行与报告、失租退避和真实进程退出恢复。观测中心跑诊断、告警和代理用例及 Promtool 规则验证，后端实验室跑离线文件契约。
4. 查看工作目录里的 `release-verification.json`。四个 SHA 都匹配且所有规定步骤成功后才是 `passed`。失败时保留已完成的步骤，修好后换一个空目录重跑。

归档时将清单和 `release-verification.json` 随对应 GitHub Release 附上。此次联调使用脚本模型和合成数据，涵盖本地服务与评测队列。真实模型效果、线上告警流量、全量回归和 OpenSandbox VM 属于对应的独立验收。

## 2026-12-10 验收

从 GitHub 逐一检出 [四个固定提交](release-commits.json)，使用新建的 Python 环境和 MySQL 8.0.46 测试实例。ERP 由 Maven 3.9.11 和 Java 21.0.13 重新构建。Python 为 3.12.14，Node.js 为 24.22.1，Promtool 为 2.55.1。

| 检查 | 结果 |
| --- | --- |
| ERP 构建和采购联调 | Jar 构建成功。比价、人工审批、入库和对账用例通过 |
| 评测 Worker | 3 项通过，覆盖评测执行、失租次数上限和进程恢复 |
| 观测中心 | 7 项 Node 用例、9 项告警采样、1 项工作台代理和 Promtool 规则验证通过 |
| 后端实验室 | 22 项离线文件契约用例通过 |

退出后确认测试库已清理。完整结果见 [四仓验收记录](release-verification.json)。