from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from agent.cost_analysis import cost_analysis
from agent.diagnostics import DiagnosticStore, RequestDiagnostic
from agent.prompt_releases.usage import UsageRecorder
from agent.request_tasks import task_type
from api_view.api import diagnostics
from api_view.auth import require_user
from test_prompt_repository_mysql import prompt_db
from test_usage_accounting import PRICES, finish


def test_task_grouping_excludes_negated_order_actions():
    assert task_type("请比价，不要生成采购单", "sandbox") == "compare"
    assert task_type("查库存，别提交采购单", "sandbox") == "lookup"
    assert task_type(None, "resume", resume=True) == "follow_up"


async def record(db, minutes, *, owner="alice", outcome="success", prices=PRICES,
                 models=("deepseek-flash",), scale=1):
    request = RequestDiagnostic()
    request.owner, request.outcome = owner, outcome
    request.route, request.task_type = "lightweight", "lookup"
    request.usage = UsageRecorder(prices=prices)
    for index, model in enumerate(models):
        recorder = request.usage.scoped("guard") if index else request.usage
        finish(recorder, str(index), 100 * scale, 20 * scale, model)
    row = request.finish()
    row["completedAt"] = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    await DiagnosticStore(db).persist(row)


@pytest.mark.asyncio
async def test_adjacent_windows_and_owner_scope(prompt_db, monkeypatch):
    monkeypatch.setattr(diagnostics, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(diagnostics.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    await record(prompt_db, 90, scale=2)
    await record(prompt_db, 30, outcome="failure")
    await record(prompt_db, 30, owner="bob")
    await record(prompt_db, 30, outcome="cancelled")
    await record(prompt_db, 30, models=())
    await record(prompt_db, 130)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/diagnostics/costs"
        response = await client.get(url, params={"hours": 1})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        data = response.json()
        assert data["total"]["current"]["requests"] == data["total"]["previous"]["requests"] == 1
        assert data["total"]["current"]["noCalls"] == 1
        assert data["total"]["savingRate"] == pytest.approx(.5)
        for key, label in (("route", "lightweight"), ("task", "lookup"), ("model", "deepseek-flash")):
            group, = data["groups"][key]
            assert group["name"] == label
            assert group["current"]["average"] == pytest.approx(.00014)
        assert (await client.get(url, params={"all_users": "true"})).status_code == 403
        async with prompt_db.cursor(transaction=True) as cur:
            await cur.execute("INSERT INTO app_capability_grants(username,capability,granted_at) "
                              "VALUES ('alice','diagnostics:view',UTC_TIMESTAMP(6))")
        combined = (await client.get(url, params={"all_users": "true", "hours": 1})).json()
        assert combined["allUsers"] and combined["total"]["current"]["requests"] == 2
        assert (await client.get(url, params={"hours": 73})).status_code == 422


@pytest.mark.asyncio
async def test_mixed_currency_requests_only_have_per_model_estimates(prompt_db):
    prices = {**PRICES, "deepseek-chat": {"inputPerMillion": 2, "outputPerMillion": 4, "currency": "CNY"}}
    await record(prompt_db, 90, prices=prices)
    await record(prompt_db, 30, prices=prices, models=("deepseek-flash", "deepseek-flash", "deepseek-chat"))
    result = await cost_analysis(prompt_db, "alice", 1)
    assert result["total"]["savingRate"] is None
    assert result["total"]["current"]["average"] is None
    rows = {row["name"]: row["current"] for row in result["groups"]["model"]}
    assert rows["deepseek-flash"]["calls"] == 2 and rows["deepseek-flash"]["requests"] == 1
    assert rows["deepseek-flash"]["subtotals"]["USD"] == pytest.approx(.00028)
    assert rows["deepseek-chat"]["subtotals"]["CNY"] == pytest.approx(.00028)


@pytest.mark.asyncio
async def test_cost_drilldown_uses_displayed_model_window_and_privileges(prompt_db, monkeypatch):
    monkeypatch.setattr(diagnostics, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(diagnostics.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    prices = {**PRICES, "deepseek-chat": {"inputPerMillion": 2, "outputPerMillion": 4, "currency": "CNY"}}
    await record(prompt_db, 95, scale=80)
    await record(prompt_db, 10, owner="bob", scale=50)
    await record(prompt_db, 10, prices=prices, models=("deepseek-chat", "deepseek-flash", "deepseek-flash"))
    await record(prompt_db, 20, scale=3)
    await record(prompt_db, 20, prices={})
    url = "/api/diagnostics/costs"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        data = (await client.get(url, params={"hours": 1})).json()
        params = {"model": "deepseek-flash", "start": data["boundary"], "end": data["until"]}
        result = (await client.get(url, params=params)).json()
        assert result["excluded"] == 1
        assert [x["amount"] for x in result["items"]] == pytest.approx([.00042, .00028])
        assert result["items"][1]["calls"] == 2
        assert (await client.get(url, params={**params, "all_users": True})).status_code == 403
        assert (await client.get(url, params={**params, "end": data["boundary"]})).status_code == 422
        for item in result["items"]:
            detail = await client.get("/api/diagnostics/requests/" + item["requestId"])
            assert detail.status_code == 200 and detail.json()["requestId"] == item["requestId"]


@pytest.mark.asyncio
async def test_incomplete_prices_and_changed_tariffs_suppress_savings(prompt_db):
    await record(prompt_db, 90)
    await record(prompt_db, 30, prices={"deepseek-flash": {**PRICES["deepseek-flash"], "inputPerMillion": 2}})
    result = await cost_analysis(prompt_db, "alice", 1)
    assert result["total"]["reason"] == "different_basis" and result["total"]["savingRate"] is None
    await record(prompt_db, 30, models=("deepseek-chat",))
    total = (await cost_analysis(prompt_db, "alice", 1))["total"]
    assert total["current"]["priced"] == 1 and total["current"]["requests"] == 2
    assert total["current"]["average"] == pytest.approx(.00024)
    assert total["reason"] == "missing_prices" and total["savingRate"] is None


@pytest.mark.asyncio
async def test_cost_comparison_survives_detail_eviction_and_rejects_history_gaps(prompt_db):
    from agent.diagnostic_rollups import backfill

    await record(prompt_db, 100, scale=9)
    await record(prompt_db, 90, scale=1)
    await record(prompt_db, 10, scale=2)
    # Upgrade a database with receipts but no independent pricing records.
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("DELETE FROM agent_cost_facts")
    await backfill(prompt_db)
    await backfill(prompt_db)
    await DiagnosticStore(prompt_db, max_records=2).persist()
    data = await cost_analysis(prompt_db, "alice", 1)
    assert data["total"]["previous"]["requests"] == 2
    for item in [data["total"], *(row for rows in data["groups"].values() for row in rows)]:
        assert item["savingRate"] == pytest.approx(.6)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("SELECT SUM(samples) AS n FROM agent_latency_minutes")
        assert (await cur.fetchone())["n"] == 3
        await cur.execute("DELETE FROM agent_cost_facts ORDER BY created_at LIMIT 1")
    await backfill(prompt_db)
    missing = await cost_analysis(prompt_db, "alice", 1)
    assert missing["incomplete"] and missing["total"]["reason"] == "incomplete_history"
    assert missing["total"]["savingRate"] is None
    assert all(row["savingRate"] is None for rows in missing["groups"].values() for row in rows)
    assert not (await cost_analysis(prompt_db, "bob", 1))["incomplete"]
    assert (await cost_analysis(prompt_db, "bob", 1, all_users=True))["incomplete"]
