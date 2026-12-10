"""Reproduce the four pinned repositories in a fresh, native test workspace."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from xml.etree import ElementTree


AGENT = "ChipChain-Procurement-Agent"
ERP = "ChipSupply-Teaching-Platform"
OBSERVABILITY = "ChipSupply-Observability"
LAB = "DeepAgents-Backend-Lab"
REPOSITORIES = (AGENT, ERP, OBSERVABILITY, LAB)
LOCK_FILE = Path(__file__).resolve().parents[1] / "docs" / "release-commits.json"
MYSQL_REQUIRED = ("MYSQL_HOST", "MYSQL_USER", "MYSQL_PASSWORD")
MYSQL_OPTIONAL = ("MYSQL_PORT", "MYSQL_CONNECT_TIMEOUT")


def run(command, cwd: Path, *, env=None, capture=False, timeout=180):
    result = subprocess.run(
        command, cwd=cwd, env=env, check=True, text=True, timeout=timeout,
        stdout=subprocess.PIPE if capture else None,
    )
    return result.stdout.strip() if capture else None


def fetch_commit(git: str, path: Path, sha: str, env: dict, *, attempts: int = 3) -> None:
    for attempt in range(1, attempts + 1):
        try:
            run([git, "fetch", "--quiet", "--depth=1", "--no-tags", "origin", sha],
                path, env=env, timeout=600)
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == attempts:
                raise
            print(f"[checkout] fetch transient failure; retry {attempt}/{attempts - 1}", flush=True)
            time.sleep(attempt * 2)

def load_lock() -> dict:
    lock = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
    repositories = lock["repositories"]
    if lock["schemaVersion"] != 1 or set(repositories) != set(REPOSITORIES):
        raise ValueError("The release lock must name the four required repositories.")
    for name, item in repositories.items():
        if not re.fullmatch(r"[0-9a-f]{40}", item["sha"]):
            raise ValueError(f"{name} must use a full lowercase Git SHA.")
        if not re.fullmatch(r"https://github\.com/LZD88/[A-Za-z0-9-]+\.git", item["url"]):
            raise ValueError(f"{name} must use a GitHub repository URL under LZD88.")
    return repositories


def resolve_tool(value: str) -> str:
    path = shutil.which(value)
    if path is None:
        raise ValueError(f"Required executable not found: {value}")
    return str(Path(path).resolve())


def test_environment(java: str, java_home: Path) -> dict[str, str]:
    missing = [name for name in MYSQL_REQUIRED if name not in os.environ]
    if missing or not (os.environ.get("MYSQL_HOST") and os.environ.get("MYSQL_USER")):
        raise ValueError("Set MYSQL_HOST, MYSQL_USER and MYSQL_PASSWORD for a disposable MySQL test server.")
    excluded = (
        "CHIP_", "CHIPSUPPLY_", "MYSQL_", "EVALUATION_", "NACOS_", "LANGFUSE_", "LANGSMITH_", "LANGCHAIN_",
        "LLM_GATEWAY_", "MCP_", "SANDBOX_", "DEEPSEEK_", "OPENAI_", "PYTEST_", "SPRING_", "SERVER_", "OTEL_",
    )
    launch_options = {"JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "MAVEN_ARGS", "MAVEN_OPTS",
                      "NODE_OPTIONS", "NO_PROXY", "PYTHONHOME", "PYTHONPATH"}
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(excluded) and key.upper() not in launch_options
    }
    env.update({key: os.environ[key] for key in MYSQL_REQUIRED + MYSQL_OPTIONAL if key in os.environ})
    env.setdefault("MYSQL_PORT", "3306")
    env.update({
        "CHIP_PLATFORM_ACCEPTANCE": "true",
        "SERVER_ADDRESS": "127.0.0.1",
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "CHIP_REDIS_HOST": "127.0.0.1",
        "CHIP_REDIS_PORT": "1",
        "CHIP_RABBITMQ_HOST": "127.0.0.1",
        "CHIP_RABBITMQ_PORT": "1",
        "CHIPSUPPLY_EVENTS_DISPATCH_INITIAL_DELAY_MS": "3600000",
        "SPRING_RABBITMQ_LISTENER_SIMPLE_AUTO_STARTUP": "false",
        "JAVA_BIN": java,
        "JAVA_HOME": str(java_home),
        "PYTHONPATH": "src",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONUTF8": "1",
        "NACOS_ENABLED": "false",
        "LANGFUSE_ENABLED": "false",
        "LANGSMITH_TRACING": "false",
        "LANGCHAIN_TRACING_V2": "false",
        "LLM_GATEWAY_ENABLED": "false",
        "MCP_GATEWAY_ENABLED": "false",
        "INPUT_GUARD_ENABLED": "false",
        "DEEPSEEK_API_KEY": "fixture-no-network",
        "DEEPSEEK_BASE_URL": "http://127.0.0.1:9/v1",
    })
    return env


def checked_pytest(python: str, cases: list[str], cwd: Path, env: dict, report: Path) -> int:
    run([python, "-m", "pytest", "-p", "pytest_asyncio.plugin", "-q", "--junitxml", str(report), *cases],
        cwd, env=env, timeout=None)
    root = ElementTree.parse(report).getroot()
    executed = root.findall(".//testcase")
    if len(executed) != len(cases) or any(case.find("skipped") is not None for case in executed):
        raise ValueError(f"Expected {len(cases)} executed cases without skips in {report.name}.")
    report.unlink()
    return len(executed)


def reproduce(args):
    repositories = load_lock()
    git, node = map(resolve_tool, ("git", "node"))
    agent_python, lab_python, maven, java, promtool = map(
        resolve_tool, (args.agent_python, args.lab_python, args.maven, args.java, args.promtool),
    )
    java_bin = Path(java)
    java_home = java_bin.parent.parent
    javac = java_bin.with_name("javac.exe" if os.name == "nt" else "javac")
    if java_bin.parent.name.lower() != "bin" or not javac.is_file() or not (java_home / "release").is_file():
        raise ValueError("--java must point to the java executable in a JDK bin directory.")
    env = test_environment(java, java_home)
    workspace = args.workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    if any(workspace.iterdir()):
        raise ValueError("Choose an empty workspace so no checkout or ERP artifact can be reused.")
    evidence = {"schemaVersion": 1, "status": "running", "repositories": {}, "checks": {}}
    evidence_path = workspace / "release-verification.json"
    stage = "checkout"

    def save():
        evidence["recordedAt"] = datetime.now(timezone.utc).isoformat()
        pending = evidence_path.with_suffix(".json.tmp")
        pending.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pending.replace(evidence_path)

    def check(name, action):
        nonlocal stage
        stage = name
        print(f"[{name}]", flush=True)
        evidence["checks"][name] = {"status": "running"}
        save()
        count = action()
        evidence["checks"][name] = {"status": "passed"}
        if isinstance(count, int):
            evidence["checks"][name]["tests"] = count
        save()

    try:
        git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        for folder in REPOSITORIES:
            stage = f"checkout:{folder}"
            repository = repositories[folder]
            path = workspace / folder
            print(f"[checkout] {folder} {repository['sha']}", flush=True)
            run([git, "init", "--quiet", folder], workspace, env=git_env)
            run([git, "remote", "add", "origin", repository["url"]], path, env=git_env)
            fetch_commit(git, path, repository["sha"], git_env)
            run([git, "checkout", "--quiet", "--detach", "FETCH_HEAD"], path, env=git_env)
            head = run([git, "rev-parse", "HEAD"], path, env=git_env, capture=True)
            dirty = run([git, "status", "--porcelain"], path, env=git_env, capture=True)
            if head != repository["sha"] or dirty:
                raise ValueError(f"{folder} did not check out the pinned commit cleanly.")
            evidence["repositories"][folder] = {"url": repository["url"], "sha": head}
            save()

        other_env = {key: value for key, value in env.items() if not key.startswith("MYSQL_")}
        erp = workspace / ERP
        check("erp-package", lambda: run([maven, "-B", "-DskipTests", "package"], erp, env=other_env, timeout=900))

        agent = workspace / AGENT
        check("procurement-approval-receipt", lambda: checked_pytest(agent_python, [
            "src/test/test_platform_acceptance.py::test_question_approval_real_erp_storage_reconciliation_and_diagnostic",
        ], agent, env, workspace / "procurement.xml"))
        check("evaluation-worker", lambda: checked_pytest(agent_python, [
            "src/test/test_evaluation_end_to_end_mysql.py::test_default_runs_reports_comparison_and_quality_payload_agree_end_to_end",
            "src/test/test_evaluation_queue_mysql.py::test_workers_skip_backoff_and_stop_recovering_after_three_expirations",
            "src/test/test_evaluation_operations.py::test_actual_worker_process_exit_restart_and_lease_fencing",
        ], agent, env, workspace / "evaluation.xml"))

        center = workspace / OBSERVABILITY
        center_env = {**other_env, "PYTHONPATH": ""}
        check("observability-diagnostics", lambda: run(
            [node, "--test", "tests/diagnostics.test.mjs", "tests/monitoring-window.test.mjs"], center, env=center_env))
        check("observability-alert-sampling", lambda: run(
            [agent_python, "-m", "unittest", "discover", "-s", "tests", "-p", "test_alerts.py"], center, env=center_env))
        check("observability-workbench-proxy", lambda: run(
            [agent_python, "-m", "unittest", "discover", "-s", "tests", "-p", "test_workbench_proxy.py"],
            center, env=center_env))
        check("prometheus-alert-rules", lambda: run(
            [promtool, "check", "rules", "ops/prometheus/quality-alerts.yml"], center, env=center_env))
        check("prometheus-alert-cases", lambda: run(
            [promtool, "test", "rules", "tests/prometheus/monitoring.test.yml"], center, env=center_env))

        lab_env = {**other_env, "PYTHONPATH": os.pathsep.join((".", "tests"))}
        check("backend-file-contracts", lambda: run(
            [lab_python, "-m", "unittest", "test_backend_contract", "test_file_responses", "test_vm_check"],
            workspace / LAB, env=lab_env, timeout=600))
    except (OSError, ValueError, subprocess.SubprocessError, ElementTree.ParseError, KeyboardInterrupt) as error:
        evidence["status"] = "failed"
        failure = {"stage": stage, "reason": type(error).__name__}
        if isinstance(error, subprocess.CalledProcessError):
            failure["exitCode"] = error.returncode
        elif isinstance(error, subprocess.TimeoutExpired):
            failure["timeoutSeconds"] = error.timeout
        evidence["failure"] = failure
        for item in evidence["checks"].values():
            if item["status"] == "running":
                item.update(status="failed", reason=type(error).__name__)
        save()
        raise
    evidence["status"] = "passed"
    save()
    print(f"Evidence: {evidence_path}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True, help="New or empty test directory.")
    parser.add_argument("--agent-python", default=sys.executable, help="Python with Agent test dependencies.")
    parser.add_argument("--lab-python", default=sys.executable, help="Python with Backend Lab dependencies.")
    parser.add_argument("--maven", default="mvn", help="Maven executable.")
    parser.add_argument("--java", default="java", help="JDK java executable.")
    parser.add_argument("--promtool", default="promtool", help="Prometheus rule tool.")
    args = parser.parse_args(argv)
    try:
        reproduce(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
            ElementTree.ParseError, KeyboardInterrupt) as error:
        print(f"Verification failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
