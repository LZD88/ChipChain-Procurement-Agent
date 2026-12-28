"""Business outcomes must be scoped to the owner, time and original order evidence."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import secrets

from fastapi import FastAPI
import httpx
import pytest

from agent.business_value import business_value
from agent.decision_repository import DecisionRepository
from agent.evidence_sanitizer import sanitize_result
from agent.policies.canonical import evidence_fingerprint
from agent.usage_budgets import mark_usage_gap
from api_view import auth
from api_view.api import diagnostics
from test_cost_analysis import record
from test_decision_repository import make_evidence
from test_prompt_repository_mysql import prompt_db
from test_usage_accounting import PRICES


async def decision(db, key, created, *, owner="alice", recommend=True, handled=0,
                   resolved=None, part=1, rejected=False):
    repo = DecisionRepository(db)
    row = make_evidence(owner=owner, decision_id=key)
    if not recommend:
        result = sanitize_result({"recommendedPartId": None, "candidates": []})
        digest = evidence_fingerprint(policy_version=row.policy_version, request=row.request,
                                      source=row.source, result=result)
        row = replace(row, result=result, evidence_fingerprint=digest)
    await repo.insert(replace(row, thread_id=None, created_at=created, expires_at=created + timedelta(hours=1)))
    for index in range(handled):
        await repo.append_event(key, owner, "APPROVED" if index == 0 else "REJECTED",
                                actor_user_id=owner, created_at=created + timedelta(seconds=1),
                                event_key=f"approval-resolution:{index}")
    if not resolved:
        return
    token = secrets.token_hex(32)
    await repo.claim(key, owner, claim_token=token, idempotency_key="order:" + token, now=created)
    if part is not None:
        await repo.append_event(key, owner, "ERP_DISPATCHED", actor_user_id=owner,
                                event_key="dispatch:" + token, created_at=created + timedelta(seconds=2),
                                payload={"orderNumber": key, "orderRequest": {"orderDetail": [{"partId": part}]}})
    await repo.resolve_claim(key, owner, claim_token=token, now=resolved,
                             state="REJECTED" if rejected else "SUCCEEDED",
                             order_number=key, order_id=None if rejected else 12)


@pytest.mark.asyncio
async def test_new_decisions_only_count_confirmed_orders_and_real_human_actions(prompt_db):
    now = datetime.now(timezone.utc)
    end = now.replace(tzinfo=None)
    start = end - timedelta(hours=1)
    await decision(prompt_db, "DEC-1", start, handled=2, resolved=start + timedelta(seconds=8))
    await decision(prompt_db, "DEC-2", start, part=2, resolved=start + timedelta(seconds=10))
    await decision(prompt_db, "DEC-3", start, part=None, resolved=start + timedelta(seconds=12))
    await decision(prompt_db, "DEC-4", start, rejected=True, resolved=start + timedelta(seconds=15))
    await decision(prompt_db, "DEC-5", start, recommend=False)
    await decision(prompt_db, "DEC-6", start, resolved=end)
    await decision(prompt_db, "DEC-7", end)
    await decision(prompt_db, "DEC-8", start - timedelta(microseconds=1))
    await decision(prompt_db, "DEC-9", start)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("UPDATE procurement_decisions SET purged_at=UTC_TIMESTAMP(6), result_json=NULL "
                          "WHERE decision_id='DEC-9'")
    report = await business_value(prompt_db, "alice", 1, now=now)
    assert report["decisions"] == 6 and report["orders"] == 3 and report["orderRate"] == .5
    assert report["meanOrderSeconds"] == 10
    assert report["recommendations"] == 5 and report["adopted"] == 1 and report["adoptionRate"] == .2
    assert report["unverifiable"] == 1
    assert report["interventions"] == 1 and report["interventionRate"] == pytest.approx(1 / 6)


@pytest.mark.asyncio
async def test_session_scope_covers_decisions_and_costs_even_with_identical_decision_ids(prompt_db, monkeypatch):
    for module in (auth, diagnostics):
        monkeypatch.setattr(module, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(diagnostics.router, prefix="/api")
    stamp = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("INSERT INTO app_users VALUES ('bob','test',UTC_TIMESTAMP(6))")
    await decision(prompt_db, "DEC-1", stamp, recommend=False)
    await decision(prompt_db, "DEC-1", stamp, owner="bob", resolved=stamp + timedelta(minutes=1), handled=1)
    await record(prompt_db, 4, owner="bob")
    token = secrets.token_urlsafe()
    await prompt_db.create_auth_session(auth.token_hash(token), "alice", stamp + timedelta(hours=1))
    url = "/api/diagnostics/business-value"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(url)).status_code == 401
        client.cookies.set(auth.COOKIE_NAME, token)
        response = await client.get(url)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        own = response.json()
        assert own["decisions"] == 1 and own["orders"] == own["interventions"] == 0
        assert own["adoptionRate"] is None and own["meanOrderSeconds"] is None
        assert own["modelCosts"]["state"] == "no_requests"
        assert (await client.get(url, params={"hours": 73})).status_code == 422
        assert (await client.get(url, params={"all_users": True})).status_code == 403
        await prompt_db.grant_capability("alice", "diagnostics:view", granted_by="alice")
        both = (await client.get(url, params={"all_users": True})).json()
        assert both["allUsers"] and both["decisions"] == 2 and both["orders"] == 1
        assert both["interventions"] == 1 and both["adoptionRate"] == 1
        assert both["modelCosts"]["state"] == "complete"
        assert both["modelCosts"]["knownCosts"] == {"USD": pytest.approx(.00014)}


@pytest.mark.asyncio
async def test_partial_costs_keep_currencies_and_distinguish_no_calls_from_missing_evidence(prompt_db):
    await record(prompt_db, 2, models=())
    empty = await business_value(prompt_db, "alice", 1)
    assert empty["modelCosts"]["state"] == "no_calls"
    assert empty["orderRate"] is empty["interventionRate"] is None
    prices = {**PRICES, "local": {"inputPerMillion": 2, "outputPerMillion": 4, "currency": "CNY"}}
    await record(prompt_db, 3, prices=prices, models=("deepseek-flash", "local", "unpriced"))
    await record(prompt_db, 4, outcome="cancelled")
    await record(prompt_db, 5, outcome="failure")
    await record(prompt_db, 80, scale=10)
    costs = (await business_value(prompt_db, "alice", 1))["modelCosts"]
    assert costs["completedRequests"] == 3 and costs["fullyPriced"] == costs["withoutModel"] == 1
    assert costs["state"] == "incomplete" and costs["missingRecords"] == 0
    assert costs["knownCosts"] == pytest.approx({"USD": .00028, "CNY": .00028})
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("DELETE FROM agent_cost_facts")
    mark_usage_gap(prompt_db, "alice", datetime.now(timezone.utc) - timedelta(seconds=2))
    missing = (await business_value(prompt_db, "alice", 1))["modelCosts"]
    assert missing["state"] == "incomplete" and missing["pendingUsage"]
    assert missing["missingRecords"] == 3 and missing["knownCosts"] == {}
