import asyncio
import json
from datetime import datetime, timedelta, timezone
import httpx
import pytest
from fastapi import FastAPI
from agent.diagnostics import DiagnosticStore, RequestDiagnostic
from agent.usage_budgets import BudgetRule, daily_budgets, set_budget
from agent.prompt_releases.usage import UsageRecorder
from api_view.api import diagnostics
from api_view.auth import require_user
from test_prompt_repository_mysql import prompt_db
from test_usage_accounting import finish


@pytest.mark.asyncio
async def test_daily_thresholds_are_scoped_deduplicated_and_missing_prices_are_unknown(prompt_db):
    now = datetime.now(timezone.utc)
    store = DiagnosticStore(prompt_db)
    for kind, target, unit, limit in [("user","","tokens",150),("task","order","tokens",120),
                                      ("model","deepseek-flash","USD",1)]:
        await set_budget(prompt_db,"alice",BudgetRule(dimension=kind,target=target,unit=unit,limit=limit))
    diag = RequestDiagnostic()
    diag.owner, diag.task_type, diag.outcome = "alice","order","failure"
    diag.usage = UsageRecorder(prices={})
    finish(diag.usage,"budget")
    summary = diag.finish()
    summary["completedAt"] = now.isoformat()
    await store.persist(summary)
    await store.persist(summary)
    data = await daily_budgets(prompt_db,"alice",now=now)
    by = {r["dimension"]:r for r in data["rules"]}
    assert by["user"]["state"] == "warning" and by["user"]["used"] == 120
    assert by["task"]["state"] == "exceeded" and by["model"]["state"] == "unknown"
    assert not (await daily_budgets(prompt_db,"bob"))["rules"]
    tomorrow = await daily_budgets(prompt_db,"alice",now=now+timedelta(days=1))
    assert all(r["used"] == 0 for r in tomorrow["rules"])


@pytest.mark.asyncio
async def test_account_rules_are_updated_in_place_and_cannot_target_another_user(prompt_db, monkeypatch):
    monkeypatch.setattr(diagnostics,"mysql_storage",prompt_db)
    app = FastAPI()
    app.include_router(diagnostics.router)
    app.dependency_overrides[require_user] = lambda: "alice"
    path = "/diagnostics/budgets"
    body = dict(dimension="user",unit="USD",limit=1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
        assert (await client.put(path,json=body)).status_code == 403
        client.headers["X-Requested-With"] = "DeepAgent"
        assert (await client.put(path,json={**body,"target":"bob"})).status_code == 422
        for limit in (1,2):
            data = (await client.put(path,json={**body,"limit":limit})).json()
            assert len(data["rules"]) == 1 and data["rules"][0]["limit"] == limit
        assert not (await client.put(path,json={**body,"limit":None})).json()["rules"]


@pytest.mark.asyncio
async def test_fully_priced_currencies_are_separate_and_model_token_totals_are_scoped(prompt_db):
    now = datetime.now(timezone.utc)
    for unit in ("USD", "CNY"):
        await set_budget(prompt_db, "alice", BudgetRule(dimension="user",unit=unit,limit=1))
    await set_budget(prompt_db,"alice",BudgetRule(dimension="model",target="deepseek-flash",unit="tokens",limit=200))
    d = RequestDiagnostic()
    d.owner, d.task_type, d.outcome = "alice","order","success"
    d.usage = UsageRecorder(prices={
        "deepseek-flash":{"inputPerMillion":100,"outputPerMillion":500,"currency":"USD"},
        "deepseek-chat":{"inputPerMillion":200,"outputPerMillion":1000,"currency":"CNY"}})
    finish(d.usage,"first",model="deepseek-flash")
    finish(d.usage,"second",model="deepseek-chat")
    data = d.finish()
    data["completedAt"] = now.isoformat()
    await DiagnosticStore(prompt_db).persist(data)
    rows = (await daily_budgets(prompt_db,"alice",now=now))["rules"]
    assert {r["unit"]:r["used"] for r in rows} == {"USD":.02, "CNY":.04, "tokens":120}
    assert all(not r["incomplete"] for r in rows)


@pytest.mark.asyncio
async def test_day_survives_eviction_retry_and_upgrade_before_rule_creation(prompt_db):
    from agent.diagnostic_rollups import backfill

    store = DiagnosticStore(prompt_db, max_records=1)
    now = datetime.now(timezone.utc)
    def request(owner):
        diag = RequestDiagnostic()
        diag.owner, diag.task_type, diag.outcome = owner, "order", "success"
        diag.usage = UsageRecorder(prices={})
        finish(diag.usage, "one")
        return {**diag.finish(), "completedAt": now.isoformat()}

    first = request("alice")
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("""INSERT INTO agent_request_diagnostics
            (request_id,owner_user_id,route,outcome,duration_seconds,summary_json,created_at)
            VALUES(%s,'alice','lightweight','success',1,%s,%s)""",
            (first["requestId"], json.dumps(first), now.replace(tzinfo=None)))
    await asyncio.gather(backfill(prompt_db), backfill(prompt_db))
    await store.persist(request("alice"))
    await store.persist(request("bob"))
    await store.persist(first)
    await set_budget(prompt_db, "alice", BudgetRule(dimension="user", unit="tokens", limit=200))
    rule, = (await daily_budgets(prompt_db, "alice", now=now))["rules"]
    assert (rule["used"], rule["state"]) == (240, "exceeded")
