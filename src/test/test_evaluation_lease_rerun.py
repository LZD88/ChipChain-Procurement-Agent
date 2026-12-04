"""Lease-exhausted tasks restart with new identities in disposable MySQL."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from agent.authorization import EVALUATION_MAINTAIN
from agent.evaluation.repository import EvaluationConflictError
from agent.evaluation.workbench import CaptureRequest, ExperimentRequest, TaskRequest, Variant, Workbench
from api_view.api import evaluations
from api_view.auth import require_user
from test_prompt_repository_mysql import prompt_db


RULE_TASK = TaskRequest(
    suiteId="default-procurement",
    executionMode="rule-contract",
    scenarioIds=["successful-recommendation"],
)


async def exhaust(repository, run_id):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for generation, delay in enumerate((30, 60, 0), start=1):
        assert await repository.claim_next_run(worker_id=f"crash-{generation}", lease_seconds=5, now=now) == run_id
        expired_at = now + timedelta(seconds=5)
        assert await repository.recover_expired_leases(now=expired_at) == [run_id]
        now = expired_at + timedelta(seconds=delay)


@pytest.mark.asyncio
async def test_rerun_api_requires_maintenance_and_preserves_failed_run(prompt_db, monkeypatch):
    workbench = Workbench(prompt_db)
    await workbench.prompts.initialize("alice")
    source = (await workbench.create_task(RULE_TASK, "alice"))["runId"]
    await exhaust(workbench.repository, source)
    original = await workbench.repository.get_run(source)

    monkeypatch.setattr(evaluations, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(evaluations.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    path = f"/api/evaluations/runs/{source}/rerun"
    headers = {"X-Requested-With": "DeepAgent", "Idempotency-Key": "rerun-one-task"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(path, headers=headers)).status_code == 403
        await prompt_db.grant_capability("alice", EVALUATION_MAINTAIN, granted_by="alice")
        assert (await client.post(path, headers={"Idempotency-Key": "rerun-one-task"})).status_code == 403
        first, second = await asyncio.gather(*(client.post(path, headers=headers) for _ in range(2)))
        assert first.status_code == second.status_code == 202
        assert first.headers["Cache-Control"] == "no-store"
        assert first.json() == second.json()
        retry = first.json()["runId"]
        assert retry != source
        assert (await client.post(f"/api/evaluations/runs/{retry}/rerun", headers=headers)).status_code == 409

    assert await workbench.repository.get_run(source) == original
    restarted = await workbench.repository.get_run(retry)
    assert restarted["status"] == "QUEUED"
    assert restarted["execution_generation"] == 0
    for field in ("suiteId", "suiteFingerprint", "fixtureFingerprint", "policyFingerprint"):
        assert restarted["manifest"][field] == original["manifest"][field]


@pytest.mark.asyncio
async def test_exhausted_arm_restarts_a_new_complete_pair(prompt_db):
    workbench = Workbench(prompt_db)
    await workbench.prompts.initialize("alice")
    pair = await workbench.experiment(
        ExperimentRequest(
            task=TaskRequest(scenarioIds=["light-chat"]),
            baseline=Variant(),
            candidate=Variant(skillVariant="without-skills"),
        ),
        "alice",
    )
    baseline, candidate = pair["baselineRunId"], pair["candidateRunId"]
    # Leave the baseline active so an exhausted candidate cannot start a second pair yet.
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute(
            "UPDATE evaluation_runs SET status='FAILED',finished_at=UTC_TIMESTAMP(6),"
            "result_json=JSON_OBJECT('reason','worker_lease_retry_exhausted') WHERE run_id=%s",
            (candidate,),
        )
    with pytest.raises(EvaluationConflictError, match="两组原实验都结束"):
        await workbench.rerun(candidate, "alice", idempotency_key="rerun-pair")
    assert await workbench.repository.request_cancel(baseline)
    retry = await workbench.rerun(candidate, "alice", idempotency_key="rerun-pair")
    assert await workbench.rerun(candidate, "alice", idempotency_key="rerun-pair") == retry
    assert retry["experimentId"] != pair["experimentId"]
    assert (await workbench.repository.get_run(retry["runId"]))["manifest"]["experimentArm"] == "candidate"

    for experiment_id in (pair["experimentId"], retry["experimentId"]):
        async with prompt_db.cursor() as cur:
            await cur.execute(
                "SELECT status FROM evaluation_runs WHERE JSON_UNQUOTE(JSON_EXTRACT(manifest_json,'$.experimentId'))=%s",
                (experiment_id,),
            )
            statuses = sorted(row["status"] for row in await cur.fetchall())
        assert statuses == (["CANCELLED", "FAILED"] if experiment_id == pair["experimentId"] else ["QUEUED", "QUEUED"])
    async with prompt_db.cursor() as cur:
        await cur.execute(
            "SELECT r.manifest_json, e.metadata_json FROM evaluation_audit_events e "
            "JOIN evaluation_runs r ON r.run_id=e.resource_id WHERE e.action='RUN_RERUN'",
        )
        by_arm = {}
        for row in await cur.fetchall():
            event = json.loads(row["metadata_json"])
            assert event["sourceExperimentId"] == pair["experimentId"]
            by_arm[json.loads(row["manifest_json"])["experimentArm"]] = event["sourceRunId"]
    assert by_arm == {"baseline": baseline, "candidate": candidate}


@pytest.mark.asyncio
async def test_exhausted_failure_replay_keeps_its_original_case_link(prompt_db):
    workbench = Workbench(prompt_db)
    await workbench.prompts.initialize("alice")
    repo = workbench.repository
    source = (await workbench.create_task(RULE_TASK, "alice"))["runId"]
    assert await repo.claim_next_run(worker_id="failed-rule") == source
    await repo.persist_execution(
        source, "failed-rule", case={"scenarioId": "successful-recommendation", "status": "FAILED"},
        status="FAILED",
    )
    failure = await workbench.capture(
        CaptureRequest(runId=source, scenarioId="successful-recommendation", title="Regression"), "alice",
    )
    failure_id = failure["failureId"]
    replay = (await workbench.replay(failure_id, Variant(), "alice"))["runId"]
    await exhaust(repo, replay)
    retry = await workbench.rerun(replay, "alice", idempotency_key="rerun-replay")
    assert (await workbench.failures())[0]["latestRunId"] == retry["runId"]
    assert (await repo.get_run(retry["runId"]))["manifest"]["failureCaseId"] == failure_id
    with pytest.raises(EvaluationConflictError, match="已有重跑任务"):
        await workbench.rerun(replay, "alice", idempotency_key="second-replay")
