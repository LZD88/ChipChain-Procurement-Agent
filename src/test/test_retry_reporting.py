import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from agent.evaluation.reporting import retry_usage, portable_report
from agent.evaluation.manifest import selected_attempts
from agent.evaluation.workbench import TaskRequest, Workbench
from agent.evaluation.worker import execute_run
from agent.prompt_releases.usage import UsageRecorder
from api_view.api import evaluations
from api_view.auth import require_user
from test_prompt_repository_mysql import prompt_db
from test_targeted_execution import failed_workflow


def sample(priced=True):
    prices = {"demo": {"inputPerMillion": 1, "outputPerMillion": 2, "currency": "CNY"}}
    recorder = UsageRecorder(prices=prices if priced else {})
    recorder.on_chat_model_start({}, [], run_id="one", invocation_params={"model": "demo"})
    message = AIMessage(content="ok", usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})
    recorder.on_llm_end(LLMResult(generations=[[ChatGeneration(message=message)]]), run_id="one")
    return {"result": {"usage": recorder.result(scope="agent-only")}}


def test_skipped_usage_is_estimated_separately_from_observed_child_cost():
    skipped = retry_usage([sample() for _ in range(92)], {})
    assert skipped["totalTokens"] == 1380
    assert skipped["cost"] == pytest.approx(.00184)
    assert skipped["currency"] == "CNY"
    cases = [{**sample(), "status": "PASSED", "scenarioId": "demo", "repetition": n} for n in range(1, 9)]
    selection = {"sourceRunId": "source", "sourceCount": 100, "skippedUsage": skipped,
                 "samples": [{"scenarioId": "demo", "repetition": n, "category": "timeout",
                              "status": "TIMED_OUT"} for n in range(1, 9)]}
    report = portable_report({"manifest": {"retry": selection}, "status": "COMPLETED", "cases": cases})
    retry = report["retrySummary"]
    assert (retry["selectedCount"], retry["recoveredCount"]) == (8, 8)
    assert retry["actual"]["totalTokens"] == 120 and retry["actual"]["cost"] == pytest.approx(.00016)
    assert retry["estimatedSaved"] == skipped
    assert retry_usage([sample(False)], {})["cost"] is None
    assert retry_usage([sample(), {}], {})["totalTokens"] is None


@pytest.mark.asyncio
async def test_original_history_and_child_exports_share_frozen_evidence(prompt_db, monkeypatch):
    wb = Workbench(prompt_db)
    source = await failed_workflow(wb)
    await prompt_db.grant_capability("alice", "evaluation:view", granted_by="alice")
    monkeypatch.setattr(evaluations, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(evaluations.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/evaluations/runs/"
        before = (await client.get(url + source + "/export")).json()
        child = (await wb.retry_failed(source, "alice", categories=None, expected_count=2,
                                       idempotency_key="history-test"))["runId"]
        assert await wb.repository.claim_next_run(worker_id="retry") == child
        await execute_run(wb.repository, child, claim_token="retry", environment={})
        history = (await client.get(url + source + "/retries")).json()["items"]
        assert [(r["runId"], r["sampleCount"], r["status"]) for r in history] == [(child, 2, "COMPLETED")]
        assert (await client.get(url + source + "/export")).json() == before
        detail = (await client.get(url + child)).json()
        assert (await client.get(url + child + "/export")).json() == detail
        result = detail["retrySummary"]
        assert result["recoveredCount"] == 2 and result["estimatedSaved"]["sampleCount"] == 10
        assert {row["status"] for row in result["changes"]} == {"TIMED_OUT", "DEPENDENCY_ERROR"}
        text = (await client.get(url + child + "/export?format=markdown")).text
        assert source in text and detail["exportFingerprint"] in text


@pytest.mark.asyncio
async def test_partial_source_prices_survive_mysql_fingerprint_check(prompt_db):
    wb = Workbench(prompt_db)
    await wb.prompts.initialize("alice")
    source = (await wb.create_task(TaskRequest(scenarioIds=["light-chat"], repetitions=3), "alice"))["runId"]
    repo = wb.repository
    assert await repo.claim_next_run(worker_id="recorded") == source
    for repetition, status in [(1, "PASSED"), (2, "TIMED_OUT")]:
        await repo.persist_execution(source, "recorded", case={
            **sample(), "scenarioId": "light-chat", "repetition": repetition, "status": status})
    await repo.finish_run(source, claim_token="recorded", status="PARTIAL")
    child = await wb.retry_failed(source, "alice", categories=["timeout"], expected_count=1,
                                  idempotency_key="partial-source")
    report = portable_report(await repo.get_report(child["runId"]))
    assert selected_attempts(report["manifest"]) == {("light-chat", 2)}
    assert report["retrySummary"]["actual"] is None
    assert report["retrySummary"]["estimatedSaved"]["cost"] == pytest.approx(.00002)
    assert report["retrySummary"]["sourceCount"] == 2
