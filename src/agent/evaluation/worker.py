"""MySQL-backed evaluation worker with isolated deterministic/safety runners."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4
from dataclasses import dataclass, field

import aiomysql

from agent.evaluation.metrics import calculate_metrics
from agent.evaluation.repository import EvaluationRepository
from agent.evaluation.rule_runner import fixtures_for, run_rule_contract
from agent.evaluation.schemas import EvaluationSuite
from agent.evaluation.workflow_runner import run_workflow_safety
from agent.mysql_storage import MySQLStorage


@dataclass(frozen=True)
class WorkerSettings:
    host: str = "localhost"
    port: int = 3306
    user: str = "chipchain_evaluation"
    password: str = field(default="", repr=False)
    database: str = "evaluation_db"
    poll_seconds: float = 2.0
    lease_seconds: int = 120

    @classmethod
    def from_env(cls):
        return cls(
            host=os.environ.get("EVALUATION_DB_HOST", ""),
            port=int(os.getenv("EVALUATION_DB_PORT", "3306")),
            user=os.getenv("EVALUATION_DB_USER", "chipchain_evaluation"),
            password=os.getenv("EVALUATION_DB_PASSWORD", ""),
            database=os.getenv("EVALUATION_DB_NAME", "evaluation_db"),
            poll_seconds=float(os.getenv("EVALUATION_WORKER_POLL_SECONDS", "2")),
            lease_seconds=int(os.getenv("EVALUATION_WORKER_LEASE_SECONDS", "120")),
        )

    def validate(self):
        if not self.password:
            raise RuntimeError("EVALUATION_DB_PASSWORD is required")
        if not self.host:
            raise RuntimeError("EVALUATION_DB_HOST is required")
        if not 0.1 <= self.poll_seconds <= 60 or not 10 <= self.lease_seconds <= 3600:
            raise RuntimeError("invalid evaluation worker timing configuration")


async def create_worker_storage(settings: WorkerSettings) -> MySQLStorage:
    settings.validate()
    pool = await aiomysql.create_pool(
        host=settings.host, port=settings.port, user=settings.user,
        password=settings.password, db=settings.database, charset="utf8mb4",
        autocommit=True, minsize=1, maxsize=4, pool_recycle=1800,
    )
    storage = MySQLStorage()
    storage.pool = pool
    from agent.evaluation.storage import check_target
    try:
        await check_target(storage)
    except BaseException:
        await storage.close()
        raise
    return storage


async def execute_run(repository: EvaluationRepository, run_id: str, *, claim_token=None, environment=None, lease_seconds=120):
    from agent.evaluation.execution_control import controlled_execution
    run = await repository.get_run(run_id)
    if run is None or not claim_token or run.get('lease_owner') != claim_token or run.get('status') != 'RUNNING':
        return False
    return await controlled_execution(repository, run,
        lambda: _execute_claimed(repository, run, environment=environment, lease_seconds=lease_seconds),
        lease_seconds=lease_seconds)


async def _execute_claimed(repository, run, *, environment=None, lease_seconds=120):
    run_id, token = run['run_id'], run['lease_owner']
    if run["execution_mode"] in {"prompt-candidate", "experiment"}:
        from agent.evaluation.prompt_worker import execute_candidate
        from agent.platform.runtime import runtime_configuration, pin_configuration, reset_configuration
        from agent.platform.telemetry import langfuse_integration, EVALUATION_RUN
        from agent.prompt_releases.repository import PromptRepository
        await runtime_configuration.refresh()
        configuration_token = pin_configuration()
        evaluation_token = EVALUATION_RUN.set(run_id)
        try:
            if langfuse_integration.client:
                bundle = await PromptRepository(repository.storage).get_version(run["manifest"]["promptVersion"])
                await asyncio.to_thread(langfuse_integration.sync_bundle, bundle)
            return await execute_candidate(repository, run, environment=environment, lease_seconds=lease_seconds, controlled=True)
        finally:
            EVALUATION_RUN.reset(evaluation_token)
            reset_configuration(configuration_token)
    if await repository.cancellation_requested(run_id):
        return await repository.finish_run(run_id, claim_token=token, status="CANCELLED", result={
            "incomplete": True, "reason": "cancelled_before_execution", "metrics": [],
        })
    suite_row = await repository.get_suite(run["suite_id"], run["suite_version"])
    if suite_row is None:
        return await repository.finish_run(run_id, claim_token=token, status="FAILED", result={
            "incomplete": True, "reason": "published_suite_missing", "metrics": [],
        })
    suite = EvaluationSuite.model_validate(suite_row["suite"])
    try:
        if run["manifest"].get("fixtureVersion", suite.fixtureVersion) != suite.fixtureVersion:
            raise ValueError("queued evaluation fixture version changed")
        fixtures = fixtures_for(suite.fixtureVersion)
        if run["manifest"].get("runnerVersion") == "workbench-v1":
            from agent.prompt_releases.bundles import digest, deployment_fingerprint
            if (run["manifest"]["deploymentFingerprint"] != deployment_fingerprint()
                    or run["manifest"]["suiteFingerprint"] != suite.content_fingerprint()
                    or run["manifest"]["fixtureFingerprint"] != digest(fixtures)):
                raise ValueError("queued evaluation inputs changed")
        elif run["manifest"].get("retry"):
            from agent.evaluation.rule_runner import fixture_digest
            if (run["manifest"]["fixtureFingerprint"] != fixture_digest(fixtures)
                    or run["manifest"]["suiteFingerprint"] != suite.content_fingerprint()):
                raise ValueError("queued retry inputs changed")
        from agent.evaluation.manifest import selected_attempts
        selected = selected_attempts(run["manifest"])
        configured_repetitions = {
            scenario.repetitions
            for scenario in suite.scenarios
            if scenario.executionMode == run["execution_mode"]
        }
        if configured_repetitions != {run["manifest"]["repetitionCount"]}:
            raise ValueError("run manifest repetition count does not match the published suite")
        if run["execution_mode"] == "rule-contract":
            report = await asyncio.to_thread(run_rule_contract,
                suite, fixtures, policy_version=run["manifest"]["policyVersion"], selected=selected)
            await asyncio.sleep(0)
        elif run["execution_mode"] == "workflow-safety":
            report = await run_workflow_safety(
                environment=environment, suite=suite, fixtures=fixtures, selected=selected,
            )
        else:
            raise ValueError("unsupported execution mode")
        for case in report["cases"]:
            if run['execution_mode'] in {'rule-contract','workflow-safety'} and run['manifest'].get('accountingVersion')=='invocation-v2':
                from agent.prompt_releases.usage import UsageRecorder
                case['usage']=UsageRecorder(prices=run['manifest'].get('priceConfiguration',{})).result(scope='agent-only')
                result=case.get('result',case.get('actual'))
                if isinstance(result,dict):result['usage']=case['usage']
            if await repository.cancellation_requested(run_id):
                return await repository.finish_run(run_id, claim_token=token, status="CANCELLED", result={
                    "incomplete": True, "reason": "cancelled_during_persistence", "metrics": [],
                })
            scenario = next(item for item in suite.scenarios if item.id == case["scenarioId"])
            repetition = int(case.get("repetition", 1))
            output = case.get("result", case.get("actual"))
            await repository.persist_execution(run_id, token, case={
                'scenarioId':case['scenarioId'], 'repetition':repetition,
                'status':case['status'], 'input':{'fixture':scenario.fixture},
                'result':output, 'durationMs':case.get('durationMs'),
                'assertions':case.get('assertions',[])})
        metric_result = calculate_metrics(report)
        return await repository.finish_run(run_id, claim_token=token, status="COMPLETED", result={
            **metric_result,
            "reportFingerprint": report.get("reportFingerprint"),
            "productionMutations": report.get("productionMutations"),
            "intendedCalls": report.get("intendedCalls", []),
        })
    except Exception as exc:
        return await repository.finish_run(run_id, claim_token=token, status="FAILED", result={
            "incomplete": True,
            "reason": "runner_failure",
            "errorType": type(exc).__name__,
            "metrics": [],
        })


async def run_worker(*, once: bool | None = None):
    settings = WorkerSettings.from_env()
    storage = await create_worker_storage(settings)
    repository = EvaluationRepository(storage)
    once = (os.getenv("EVALUATION_WORKER_ONCE", "false").lower() == "true"
            if once is None else once)
    from agent.platform.runtime import runtime_configuration
    from agent.platform.telemetry import langfuse_integration
    runtime_configuration.load_cache()
    langfuse_integration.initialize()
    from agent.evaluation.operations import WorkerHeartbeat
    heartbeat = WorkerHeartbeat(storage)
    await heartbeat.start()
    try:
        while True:
            await repository.recover_expired_leases()
            claim_token = uuid4().hex
            run_id = await repository.claim_next_run(
                worker_id=claim_token, lease_seconds=settings.lease_seconds,
            )
            if run_id:
                runtime_configuration.load_cache()
                heartbeat.current_run = run_id
                await heartbeat.beat()
                try:
                    await execute_run(repository, run_id, claim_token=claim_token, environment=os.environ, lease_seconds=settings.lease_seconds)
                finally:
                    heartbeat.current_run = None
                    await heartbeat.beat()
            if once:
                return
            await asyncio.sleep(settings.poll_seconds)
    finally:
        await heartbeat.close()
        await runtime_configuration.close()
        await asyncio.to_thread(langfuse_integration.shutdown)
        await storage.close()


def main():
    # CLI workers use the same project-level configuration as the Web and MCP
    # launchers.  Keep this in ``main`` so imported tests can still provide an
    # isolated environment explicitly.
    from dotenv import dotenv_values
    from pathlib import Path
    from agent.evaluation.workflow_runner import PRODUCTION_CREDENTIAL_KEYS
    settings = {} if os.getenv("PYTHON_DOTENV_DISABLED", "").lower() in {"true", "1", "yes"} else dotenv_values(
        Path(__file__).resolve().parents[3] / ".env", encoding="utf-8",
    )
    from agent.platform.gateway import gateway_enabled
    allowed = {
        "EVALUATION_MODEL_API_KEY", "DEEPSEEK_BASE_URL", "MODEL_PRICES_JSON",
        "MCP_GATEWAY_ENABLED", "MCP_GATEWAY_BASE_URL", "LLM_GATEWAY_ENABLED",
        "LLM_GATEWAY_BASE_URL", "LLM_GATEWAY_EVALUATION_KEY",
    }
    for key, value in settings.items():
        if value is not None and (key in allowed or key.startswith((
            "EVALUATION_DB_", "EVALUATION_WORKER_", "EVALUATION_PRICE_", "NACOS_", "LANGFUSE_",
        ))):
            os.environ.setdefault(key, value)
    # A later SDK import must not reload the online service's .env into this process.
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    for key in (*PRODUCTION_CREDENTIAL_KEYS, "LLM_GATEWAY_API_KEY", "MCP_GATEWAY_API_KEY"):
        os.environ.pop(key, None)
    for key in tuple(os.environ):
        if key.startswith(("MYSQL_", "RELEASE_SOURCE_", "EVALUATION_API_", "EVALUATION_SOURCE_",
                           "EVALUATION_ADMIN_", "EVALUATION_RELEASE_")):
            os.environ.pop(key, None)
    direct = os.environ.pop("EVALUATION_MODEL_API_KEY", "")
    if gateway_enabled():
        os.environ.pop("DEEPSEEK_API_KEY", None)
    else:
        os.environ.pop("LLM_GATEWAY_EVALUATION_KEY", None)
        os.environ["DEEPSEEK_API_KEY"] = direct
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
