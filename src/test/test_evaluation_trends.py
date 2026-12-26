from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agent.evaluation.repository import EvaluationRepository
from agent.evaluation.trends import build_trend, read_trend
from agent.evaluation.schemas import EvaluationSuite, publish_suite
from api_view.api import evaluations
from api_view.auth import require_user
from test_evaluation_manifest import manifest
from test_evaluation_schema import payload
from test_prompt_repository_mysql import prompt_db


def test_trend_preserves_distinct_configs_of_the_same_model():
    runs, cases = [], []
    fingerprints = ["a"*64, "a"*63+"b"]
    for i, fingerprint in enumerate(fingerprints):
        config = manifest(executionMode="experiment", modelId="deepseek-flash", providerId="gateway",
                          modelConfigFingerprint=fingerprint, promptVersion="v1", deploymentFingerprint="d"*64)
        runs.append(dict(run_id=str(i), suite_id="suite", suite_version=1, title="suite",
                         execution_mode="experiment", created_at=datetime.now(timezone.utc),
                         manifest_json=config, metrics_json=[]))
        cases.append(dict(run_id=str(i), scenario_id="same", repetition=1, status="PASSED"))
    segment, = build_trend(runs, cases)
    assert [(p["variant"]["providerId"], p["variant"]["modelConfigFingerprint"]) for p in segment["points"]] == [
        ("gateway", fingerprint) for fingerprint in fingerprints
    ]
    assert not segment["points"][1]["passConnects"]


def test_pass_trend_breaks_on_timeout_and_changed_rated_samples():
    steps = [("PASSED", "PASSED"), ("TIMED_OUT", "TIMED_OUT"), ("PASSED", "TIMED_OUT"),
             ("TIMED_OUT", "PASSED"), ("TIMED_OUT", "FAILED")]
    runs, cases = [], []
    for i, statuses in enumerate(steps):
        runs.append(dict(run_id=str(i), suite_id="s", suite_version=1, title="s",
                         execution_mode="rule-contract", created_at=datetime.now(timezone.utc),
                         manifest_json=manifest(), metrics_json=[]))
        for scenario, status in zip(("a", "b"), statuses):
            cases.append(dict(run_id=str(i), scenario_id=scenario, repetition=1, status=status))
    segment, = build_trend(runs, cases)
    assert [p["ratedCount"] for p in segment["points"]] == [2, 0, 1, 1, 1]
    assert [p["passConnects"] for p in segment["points"]] == [False, False, False, False, True]


@pytest.mark.asyncio
async def test_frozen_trend_filters_samples_and_splits_fixture_and_cost(prompt_db, monkeypatch):
    repo = EvaluationRepository(prompt_db)
    suite = publish_suite(EvaluationSuite.model_validate(payload()), version=1)
    await repo.publish(suite)
    reference = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10)
    run_ids = []
    for index in range(5):
        run_id = str(uuid4())
        run_ids.append(run_id)
        await repo.create_run(
            run_id=run_id, suite_id=suite.suite.suiteId, suite_version=1, requested_by="alice",
            execution_mode="rule-contract", now=reference+timedelta(seconds=index),
            manifest=manifest(
                suiteId=suite.suite.suiteId, suiteFingerprint=suite.contentFingerprint,
                fixtureFingerprint=("b" if index < 3 else "f") * 64, codeRevision=f"v{index}",
            ),
        )
        assert await repo.claim_next_run(worker_id="trend-worker") == run_id
        outcome = "PASSED" if index in {2, 4} else "FAILED"
        await repo.persist_execution(run_id, "trend-worker", case={
            "scenarioId": "success", "repetition": 1, "status": outcome,
            "assertions": [{"type": "recommended_part_equals", "status": outcome, "expected": 7, "actual": 7}],
            "durationMs": 20 + index,
        })
        latency = {"name": "latency_distribution", "value": {"p95": 20+index},
                   "denominator": 1, "excluded": 0, "unit": "milliseconds"}
        cost = {"name": "estimated_model_cost", "value": 0.2, "denominator": 1,
                "accounting": {"accountingVersion": "invocation-v2", "accountingScopes": ["agent-only"],
                               "priceFingerprints": ["p1" if index < 2 else "p2"],
                               "collectedSamples": 1, "currency": "CNY",
                               "costState": "partial" if index == 1 else "complete"}}
        finished = await repo.finish_run(run_id, claim_token="trend-worker",
                                         status="CANCELLED" if index == 4 else "COMPLETED",
                                         result={"metrics": [latency, cost]})
        assert finished is (index != 4)
    data = await read_trend(prompt_db, suite_id=suite.suite.suiteId)
    compatible, changed = data["series"]
    assert [point["runId"] for point in compatible["points"]] == run_ids[:3]
    assert [point["passedCount"] for point in compatible["points"]] == [0, 0, 1]
    assert [point["p95Ms"] for point in compatible["points"]] == [20, 21, 22]
    single = compatible["points"][2]
    assert not single["sufficient"] and single["interval"]["low"] < .25
    assert single["interval"]["high"] == pytest.approx(1)
    assert compatible["points"][1]["cost"] is None
    assert not compatible["points"][2]["costConnects"]
    assert compatible["repeatedFailures"] == [{"scenarioId": "success", "failedRuns": 2}]
    assert changed["breakReasons"] == ["测试数据已变化"]
    assert [point["runId"] for point in changed["points"]] == [run_ids[3]]
    assert (await read_trend(prompt_db, limit=1))["hasMore"] is True

    app = FastAPI()
    app.include_router(evaluations.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    monkeypatch.setattr(evaluations, "mysql_storage", prompt_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/evaluations/trends"
        assert (await client.get(url)).status_code == 403
        await prompt_db.grant_capability("alice", "evaluation:view")
        response = await client.get(url, params={"suite_id": suite.suite.suiteId, "limit": 3})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["hasMore"] is True
        assert (await client.get(url, params={"limit": 100})).status_code == 422


@pytest.mark.asyncio
async def test_trend_uses_only_graded_samples_without_loading_answer_bodies(prompt_db):
    repo = EvaluationRepository(prompt_db)
    data = payload()
    data["scenarios"][0]["assertions"] = [{"type": "business_contract", "expected": True}]
    suite = publish_suite(EvaluationSuite.model_validate(data), version=1)
    await repo.publish(suite)
    run_id = str(uuid4())
    await repo.create_run(run_id=run_id, suite_id=suite.suite.suiteId, suite_version=1,
                          requested_by="alice", execution_mode="rule-contract",
                          now=datetime.now(timezone.utc).replace(tzinfo=None),
                          manifest=manifest(suiteId=suite.suite.suiteId, suiteFingerprint=suite.contentFingerprint))
    assert await repo.claim_next_run(worker_id="trend") == run_id
    await repo.persist_execution(run_id, "trend", case={
        "scenarioId": "success", "status": "PASSED", "repetition": 1,
        "assertions": [{"type": "business_contract", "status": "NOT_EVALUATED", "expected": True}],
    }, status="COMPLETED")
    point = (await read_trend(prompt_db))["series"][0]["points"][0]
    assert (point["sampleCount"], point["passedCount"], point["pendingCount"], point["ratedCount"]) == (1, 0, 1, 0)


@pytest.mark.asyncio
async def test_trend_excludes_over_budget_samples_from_historical_p95(prompt_db):
    from agent.evaluation.reporting import portable_report

    repo = EvaluationRepository(prompt_db)
    data = payload()
    data["scenarios"][0].update(executionMode="prompt-candidate", repetitions=3)
    suite = publish_suite(EvaluationSuite.model_validate(data), version=1)
    await repo.publish(suite)
    basis = manifest(suiteId=suite.suite.suiteId, suiteFingerprint=suite.contentFingerprint,
                     executionMode="prompt-candidate", repetitionCount=3, modelId="model", providerId="provider",
                     promptVersion="v1", deploymentFingerprint="d" * 64)
    frozen = {"name": "latency_distribution", "value": {"p95": 60000},
              "denominator": 3, "excluded": 0, "unit": "milliseconds"}
    over_budget = ("FAILED", 60000, {"reason": "budget_exceeded"})
    for samples, expected in [
        ([over_budget] * 3, None),
        ([("PASSED", 20, {}), ("FAILED", 40, {}), over_budget], 40),
    ]:
        run_id = str(uuid4())
        await repo.create_run(run_id=run_id, suite_id=suite.suite.suiteId, suite_version=1,
                              requested_by="alice", execution_mode="prompt-candidate", manifest=basis)
        assert await repo.claim_next_run(worker_id="trend") == run_id
        for repetition, (status, duration, result) in enumerate(samples, start=1):
            await repo.persist_execution(run_id, "trend", case={
                "scenarioId": "success", "repetition": repetition, "status": status,
                "durationMs": duration, "result": result,
                "assertions": [{"type": "recommended_part_equals", "expected": 7,
                                "status": "ERROR" if result else status}],
            })
        await repo.finish_run(run_id, claim_token="trend", status="COMPLETED", result={"metrics": [frozen]})
        report = portable_report(await repo.get_report(run_id))
        latency = report["metrics"][0]["value"] or {}
        point = (await read_trend(prompt_db, limit=1))["series"][0]["points"][0]
        assert point["runId"] == run_id
        assert point["p95Ms"] == latency.get("p95") == expected
