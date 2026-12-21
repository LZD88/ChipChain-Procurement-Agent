"""Targeted runs exercise real suite admission, MySQL evidence and execution."""
import asyncio

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessage

from agent.authorization import EVALUATION_MAINTAIN
from agent.evaluation.comparison import compare_runs, IncompatibleRunsError
from agent.evaluation.manifest import selected_attempts
from agent.evaluation.prompt_candidate_runner import run_prompt_candidate
from agent.evaluation.repository import EvaluationConflictError
from agent.evaluation.rule_runner import load_default_inputs, run_rule_contract
from agent.evaluation.schemas import EvaluationSuite
from agent.evaluation.trends import read_trend
from agent.evaluation.workbench import TaskRequest, Workbench
from agent.evaluation.worker import execute_run
from agent.evaluation.workflow_runner import run_workflow_safety
from agent.prompt_releases.bundles import builtin_bundle
from agent.prompt_releases.gates import evaluate_pair
from api_view.api import evaluations
from api_view.auth import require_user
from test_prompt_execution import Model
from test_prompt_repository_mysql import prompt_db


async def failed_workflow(wb):
    await wb.prompts.initialize("alice")
    task = TaskRequest(suiteId="default-procurement", executionMode="workflow-safety", repetitions=3)
    source = (await wb.create_task(task, "alice"))["runId"]
    repo = wb.repository
    assert await repo.claim_next_run(worker_id="first") == source
    cases = (await run_workflow_safety(environment={}))["cases"]
    # Persist the recorded outcomes of two unavailable network dependencies.
    for case in cases:
        if case["scenarioId"] == cases[0]["scenarioId"] and case["repetition"] != 1:
            timeout = case["repetition"] == 2
            case["status"] = "TIMED_OUT" if timeout else "DEPENDENCY_ERROR"
            case["result"] = {"errorType": "TimeoutError" if timeout else "APIConnectionError"}
            for assertion in case["assertions"]:
                assertion.update(status="ERROR", actual=None)
        await repo.persist_execution(source, "first", case=case)
    await repo.finish_run(source, claim_token="first", status="COMPLETED")
    return source


@pytest.mark.asyncio
async def test_retry_preserves_original_and_runs_only_the_failed_repetition(prompt_db, monkeypatch):
    wb = Workbench(prompt_db)
    source = await failed_workflow(wb)
    original = await wb.repository.get_report(source)
    monkeypatch.setattr(evaluations, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(evaluations.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    path = f"/api/evaluations/runs/{source}/retry-failed"
    headers = {"X-Requested-With": "DeepAgent", "Idempotency-Key": "retry-one-case"}
    body = {"categories": ["timeout"], "expectedCount": 1}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(path, headers=headers, json=body)).status_code == 403
        await prompt_db.grant_capability("alice", EVALUATION_MAINTAIN, granted_by="alice")
        assert (await client.post(path, headers=headers, json={**body, "expectedCount": 2})).status_code == 409
        assert (await client.post(path, headers=headers, json={**body, "samples": []})).status_code == 422
        x, y = await asyncio.gather(*(client.post(path, headers=headers, json=body) for _ in range(2)))
        assert x.status_code == y.status_code == 202, x.text
        assert x.json() == y.json()
        child = x.json()["runId"]
        assert (await client.post(path, headers={**headers, "Idempotency-Key": "second-key"}, json=body)).status_code == 409
        assert (await client.post(path, headers=headers, json={"expectedCount": 2})).status_code == 409
    repo = wb.repository
    assert await repo.claim_next_run(worker_id="retry") == child
    with pytest.raises(EvaluationConflictError):
        await repo.persist_execution(child, "retry", case=original["cases"][0])
    with pytest.raises(EvaluationConflictError):
        await repo.finish_run(child, claim_token="retry", status="COMPLETED")
    assert await execute_run(repo, child, claim_token="retry", environment={})
    report = await repo.get_report(child)
    assert report["status"] == "COMPLETED", report["aggregate"]
    assert report["progress"] == {"completed": 1, "total": 1}
    assert [(c["repetition"], c["status"]) for c in report["cases"]] == [(2, "PASSED")]
    assert await repo.get_report(source) == original
    with pytest.raises(ValueError):
        await repo.set_baseline(suite_id=report["suiteId"], execution_mode=report["executionMode"],
                                run_id=child, selected_by="alice")
    with pytest.raises(IncompatibleRunsError):
        compare_runs(original, report)
    points = [p["runId"] for series in (await read_trend(prompt_db))["series"] for p in series["points"]]
    assert child not in points and source in points


@pytest.mark.asyncio
async def test_model_retry_spends_one_call_and_cannot_be_promoted(prompt_db):
    wb = Workbench(prompt_db)
    await wb.prompts.initialize("alice")
    task = TaskRequest(scenarioIds=["light-chat"], repetitions=3)
    run_id = (await wb.create_task(task, "alice"))["runId"]
    repo = wb.repository
    assert await repo.claim_next_run(worker_id="model") == run_id
    run = await repo.get_run(run_id)
    suite = EvaluationSuite.model_validate((await repo.get_suite(run["suite_id"], 1))["suite"])
    model = Model(responses=[AIMessage(content="ok"), AIMessage(content="too long",
        usage_metadata={"input_tokens": 12, "output_tokens": 4001, "total_tokens": 4013}), AIMessage(content="ok")])
    async def save(case):
        await repo.persist_candidate(run_id, "model", case=case)
    await run_prompt_candidate(builtin_bundle(), suite, model, environment={}, on_case=save)
    await repo.finish_run(run_id, claim_token="model", status="COMPLETED")
    child = await wb.retry_failed(run_id, "alice", categories=None, expected_count=1, idempotency_key="model-retry")
    selected = selected_attempts((await repo.get_run(child["runId"]))["manifest"])
    assert selected == {("light-chat", 2)}
    rerun = await run_prompt_candidate(builtin_bundle(), suite, Model(responses=[AIMessage(content="ok")]),
                                       environment={}, selected=selected)
    assert [case["repetition"] for case in rerun["cases"]] == [2]
    assert rerun["cases"][0]["result"]["usage"]["modelCalls"] == 1
    report = await repo.get_report(child["runId"])
    gate = evaluate_pair(report, report, builtin_bundle(), builtin_bundle(), "d"*64)
    assert not gate["passed"] and any("定向重跑" in r for r in gate["reasons"])


def test_rule_runner_applies_selection_before_evaluation():
    suite, fixtures = load_default_inputs()
    report = run_rule_contract(suite, fixtures, selected={("successful-recommendation", 1)})
    assert [case["scenarioId"] for case in report["cases"]] == ["successful-recommendation"]


@pytest.mark.asyncio
async def test_a_failed_child_cannot_start_a_billable_chain(prompt_db, monkeypatch):
    wb = Workbench(prompt_db)
    repo = wb.repository
    source = await failed_workflow(wb)
    child = (await wb.retry_failed(source, "alice", categories=["timeout"], expected_count=1,
                                   idempotency_key="retry-source"))["runId"]
    assert await repo.claim_next_run(worker_id="child") == child
    case = next(c for c in (await repo.get_report(source))["cases"] if c["status"] == "TIMED_OUT")
    await repo.persist_execution(child, "child", case=case)
    await repo.finish_run(child, claim_token="child", status="COMPLETED")
    await prompt_db.grant_capability("alice", EVALUATION_MAINTAIN, granted_by="alice")
    monkeypatch.setattr(evaluations, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(evaluations.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/evaluations/runs/{child}/retry-failed",
                                     headers={"X-Requested-With": "DeepAgent", "Idempotency-Key": "retry-child"},
                                     json={"expectedCount": 1})
        assert response.status_code == 409
    assert not await repo.retry_history(child)
    assert await repo.claim_next_run(worker_id="unused") is None


@pytest.mark.asyncio
async def test_published_rule_retry_rejects_changed_fixtures(prompt_db):
    from agent.evaluation.rule_runner import fixture_digest
    from agent.evaluation.workbench import Variant
    from uuid import uuid4

    wb = Workbench(prompt_db)
    suite, fixtures = load_default_inputs()
    await wb.prompts.initialize("alice")
    suite = suite.model_copy(update={"owner": "alice"})
    await wb.publish(suite)
    source = str(uuid4())
    original = await wb.manifest(suite, Variant(), mode="rule-contract")
    manifest = original.model_copy(update={"fixtureFingerprint": fixture_digest({**fixtures, "retired": {}}),
                                           "runnerVersion": "rule-contract-v1"})
    await wb.repository.create_run(run_id=source, suite_id=suite.suiteId, suite_version=1,
                                   requested_by="alice", execution_mode="rule-contract", manifest=manifest)
    assert await wb.repository.claim_next_run(worker_id="rules") == source
    await wb.repository.persist_execution(source, "rules", status="FAILED", case={
        "scenarioId": "successful-recommendation", "status": "FAILED"})
    with pytest.raises(EvaluationConflictError):
        await wb.retry_failed(source, "alice", categories=None, expected_count=1, idempotency_key="rule-retry")
    assert not await wb.repository.retry_history(source)
