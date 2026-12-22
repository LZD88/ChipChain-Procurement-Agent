from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI

from agent.evaluation.workbench import Workbench
from api_view.api import evaluations
from api_view.auth import require_user
from test_prompt_repository_mysql import prompt_db
from test_targeted_execution import failed_workflow


@pytest.mark.asyncio
async def test_run_list_history_and_detail_share_one_utc_instant(prompt_db, monkeypatch):
    wb = Workbench(prompt_db)
    source = await failed_workflow(wb)
    child = (await wb.retry_failed(source, "alice", categories=None, expected_count=2,
                                   idempotency_key="instant-test"))["runId"]
    instant = datetime(2026, 1, 5, 17, 15)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("UPDATE evaluation_runs SET created_at=%s WHERE run_id=%s", (instant, child))
    await prompt_db.grant_capability("alice", "evaluation:view", granted_by="alice")
    monkeypatch.setattr(evaluations, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(evaluations.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        runs = "/api/evaluations/runs"
        recent = next(r for r in (await client.get(runs)).json()["items"] if r["runId"] == child)
        historical = (await client.get(f"{runs}/{source}/retries")).json()["items"][0]
        detail = (await client.get(f"{runs}/{child}")).json()
        for item in (recent, historical, detail):
            assert datetime.fromisoformat(item["createdAt"].replace("Z", "+00:00")) == instant.replace(tzinfo=timezone.utc)
