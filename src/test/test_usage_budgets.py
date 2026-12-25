import asyncio
import json
from datetime import datetime, timedelta, timezone
import httpx
import pytest
from fastapi import FastAPI
from agent.cost_analysis import cost_analysis
from agent.diagnostics import DiagnosticStore, RequestDiagnostic
from agent.mysql_storage import MySQLStorage
from agent.usage_budgets import BudgetRule, daily_budgets, set_budget
from agent.prompt_releases.usage import UsageRecorder
from api_view.api import diagnostics
from api_view.auth import require_user
from test_prompt_repository_mysql import prompt_db
from test_usage_accounting import PRICES, finish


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


@pytest.mark.asyncio
async def test_queue_saturation_counts_all_requests_and_retries_once(prompt_db):
    await set_budget(prompt_db, "alice", BudgetRule(dimension="user", unit="tokens", limit=300))
    store = DiagnosticStore(prompt_db)
    now = datetime.now(timezone.utc)
    store.start()
    try:
        for index in range(257):
            request = RequestDiagnostic()
            request.owner, request.outcome = "alice", "success"
            finish(request.usage, str(index), 100 if index == 256 else 1, 0)
            summary = dict(request.finish(), completedAt=now.isoformat())
            store.submit(summary)
        retry = store.submit(summary)
        if retry is not None:
            await retry
        await store.queue.join()
    finally:
        await store.close()
    rule, = (await daily_budgets(prompt_db, "alice", now=now))["rules"]
    assert (rule["used"], rule["state"], rule["incomplete"]) == (356, "exceeded", False)


@pytest.mark.asyncio
async def test_unavailable_database_marks_only_affected_account_and_day(prompt_db):
    now = datetime.now(timezone.utc)
    for user in ("alice", "bob"):
        await set_budget(prompt_db, user, BudgetRule(dimension="user", unit="tokens", limit=300))
    store = DiagnosticStore(prompt_db)
    request = RequestDiagnostic()
    request.owner = "alice"
    finish(request.usage, "one")
    pool, prompt_db.pool = prompt_db.pool, None
    try:
        store.start()
        store.submit(dict(request.finish(), completedAt=now.isoformat()))
        await store.close()
    finally:
        prompt_db.pool = pool
    for user, day, expected in (("alice", now, "unknown"), ("bob", now, "normal"),
                                ("alice", now+timedelta(days=1), "normal")):
        rule, = (await daily_budgets(prompt_db, user, now=day))["rules"]
        assert rule["state"] == expected


@pytest.mark.asyncio
async def test_restart_recovers_original_metering_once_after_mysql_outage(prompt_db):
    now = datetime.now(timezone.utc)
    await set_budget(prompt_db, "alice", BudgetRule(dimension="user", unit="tokens", limit=110))
    request = RequestDiagnostic()
    request.owner, request.outcome = "alice", "success"
    request.usage = UsageRecorder(prices=PRICES)
    finish(request.usage, "one")
    summary = dict(request.finish(), completedAt=now.isoformat())
    offline = DiagnosticStore(MySQLStorage(prompt_db.settings))
    offline.start()
    offline.submit(summary)
    offline.submit(summary)
    await offline.close()

    # A fresh storage object has no access to the previous process's in-memory gaps.
    assert (await daily_budgets(prompt_db, "alice", now=now))["rules"][0]["state"] == "unknown"
    assert (await cost_analysis(prompt_db, "alice", 1))["incomplete"]
    assert not (await cost_analysis(prompt_db, "bob", 1))["incomplete"]
    restarted = DiagnosticStore(prompt_db)
    restarted.start()
    try:
        async with asyncio.timeout(5):
            while (await daily_budgets(prompt_db, "alice", now=now))["rules"][0]["incomplete"]:
                await asyncio.sleep(.02)
        recovered, = (await daily_budgets(prompt_db, "alice", now=now))["rules"]
        assert recovered["used"] == 120
        # A later detail write cannot double charge the recovered request.
        await restarted.persist(summary)
    finally:
        await restarted.close()
    rule, = (await daily_budgets(prompt_db, "alice", now=now))["rules"]
    assert (rule["used"], rule["state"], rule["incomplete"]) == (120, "exceeded", False)
    costs = await cost_analysis(prompt_db, "alice", 1)
    assert not costs["incomplete"]
    assert costs["total"]["current"]["requests"] == 1
    assert costs["total"]["current"]["average"] == pytest.approx(.00014)
