"""Paired business measurements, exercised only in disposable MySQL schemas."""
import asyncio
from datetime import datetime, timedelta, timezone
import secrets
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from agent.business_value import business_value
from agent.procurement_timings import TimingImport, import_timings
from api_view import auth
from api_view.api import diagnostics
from test_prompt_repository_mysql import prompt_db


def sample(key, method, seconds, *, age=2, operation="quote"):
    stamp = datetime.now(timezone.utc) - timedelta(minutes=age)
    return dict(taskKey=str(key), operation=operation, method=method, seconds=seconds, measuredAt=stamp.isoformat())


@pytest.mark.asyncio
async def test_import_is_scoped_idempotent_and_atomic(prompt_db, monkeypatch):
    for module in (auth, diagnostics):
        monkeypatch.setattr(module, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(diagnostics.router, prefix="/api")
    token = secrets.token_urlsafe()
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).replace(tzinfo=None)
    await prompt_db.create_auth_session(auth.token_hash(token), "alice", expiry)
    resource = "/api/diagnostics/business-value"
    one = sample(uuid4(), "manual", 120)
    batch = {"source": "measured", "rows": [one]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.cookies.set(auth.COOKIE_NAME, token)
        client.headers["X-Requested-With"] = "DeepAgent"
        assert (await client.post(resource + "/import", json=batch)).status_code == 403
        await prompt_db.grant_capability("alice", "procurement:import", granted_by="alice")
        rejected = await client.post(resource + "/import", json={**batch, "rows": [{**one, "name": "private-name"}]})
        assert rejected.status_code == 422 and "private-name" not in rejected.text
        assert (await client.post(resource + "/import", json={**batch, "source": "demo"})).status_code == 422
        receipts = await asyncio.gather(*(client.post(resource + "/import", json=batch) for _ in range(2)))
        assert sorted(r.json()["inserted"] for r in receipts) == [0, 1]
        conflict = {**batch, "rows": [sample(one["taskKey"], "assisted", 30), {**one, "seconds": 130}]}
        assert (await client.post(resource + "/import", json=conflict)).status_code == 409
        report = (await client.get(resource)).json()
        assert report["timingComparison"] == {"pairs": 0, "unpaired": 1}
        assert report["canImportTimings"] is True


@pytest.mark.asyncio
async def test_only_same_owner_task_operation_and_window_contribute_even_when_slower(prompt_db):
    first, second, split, expired, mismatch = [uuid4() for _ in range(5)]
    empty = (await business_value(prompt_db, "alice", 1))["timingComparison"]
    assert empty == {"pairs": 0, "unpaired": 0}
    await import_timings(prompt_db, "alice", TimingImport(source="measured", rows=[
        sample(first, "manual", 100), sample(first, "assisted", 40),
        sample(second, "manual", 20), sample(second, "assisted", 100),
        sample(split, "assisted", 40), sample(expired, "manual", 100, age=100), sample(expired, "assisted", 50),
        sample(mismatch, "assisted", 12, operation="order"), sample(mismatch, "manual", 18),
    ]))
    await import_timings(prompt_db, "bob", TimingImport(source="measured", rows=[
        sample(split, "manual", 240),
    ]))
    data = (await business_value(prompt_db, "alice", 1, all_users=True))["timingComparison"]
    assert data["pairs"] == 2 and data["unpaired"] == 5
    assert data["manualSeconds"] == 120 and data["assistedSeconds"] == 140
    assert data["savedSeconds"] == -20 and data["savedRatio"] == pytest.approx(-1 / 6)
