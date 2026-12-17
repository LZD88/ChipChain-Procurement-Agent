"""Draft inbox API and retention against disposable MySQL only."""
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from agent.authorization import EVALUATION_VIEW
from agent.evaluation.online_failures import (
    OnlineCaptureRequest, capture_online_failure, record_online_failure, reject_online_draft,
)
from agent.evaluation.workbench import Workbench
from agent.retention import RetentionMaintenance
from api_view.api import evaluations
from api_view.auth import require_user
from test_prompt_repository_mysql import prompt_db


async def draft(db, question, owner="alice"):
    key = str(uuid4())
    await record_online_failure(db, request_id=key, owner=owner, thread_id="draft-thread",
                                question=question, route="lightweight", prompt_version="builtin-v1")
    return key


@pytest.mark.asyncio
async def test_review_inbox_filters_before_paging_and_scopes_search(prompt_db, monkeypatch):
    await prompt_db.grant_capability("alice", EVALUATION_VIEW)
    async with prompt_db.cursor() as cur:
        await cur.execute("INSERT INTO app_users VALUES ('bob','test',UTC_TIMESTAMP(6))")
    first = await draft(prompt_db, "商品 X_50%")
    await draft(prompt_db, "商品 X_50%", "bob")
    for i in range(50):
        await draft(prompt_db, f"查询库存 {i}")
    await reject_online_draft(prompt_db, await draft(prompt_db, "商品 X_50%"), "alice")
    app = FastAPI()
    app.include_router(evaluations.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    monkeypatch.setattr(evaluations, "mysql_storage", prompt_db)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async def read(**params):
            response = await client.get("/api/evaluations/online-failures", params={"pending": True, **params})
            response.raise_for_status()
            return response.json()

        page = await read(page=2)
        assert page["total"] == 51 and page["page"] == 2
        assert [r["request_id"] for r in page["items"]] == [first]
        for keyword in ("x_50%", first[:12], "%"):
            filtered = await read(q=keyword)
            assert filtered["total"] == 1 and filtered["items"][0]["request_id"] == first
        await reject_online_draft(prompt_db, first, "alice")
        remaining = await read(page=2)
        assert remaining["total"] == 50 and remaining["page"] == 1


@pytest.mark.asyncio
async def test_retention_removes_expired_source_only_and_keeps_regression(prompt_db):
    wb = Workbench(prompt_db)
    await wb.prompts.initialize("alice")
    captured = await draft(prompt_db, "库存")
    result = await capture_online_failure(wb, OnlineCaptureRequest(
        requestId=captured, scenarioId="light-read", title="已入库"), "alice")
    stale = await draft(prompt_db, "已过期")
    active = await draft(prompt_db, "仍可审核")
    async with prompt_db.cursor() as cur:
        await cur.execute("UPDATE evaluation_online_failures SET created_at=UTC_TIMESTAMP()-INTERVAL 30 DAY "
                          "WHERE request_id IN %s", ((stale, captured),))
    maintenance = RetentionMaintenance(prompt_db)
    assert (await maintenance.run_once())["online_drafts"] == 2
    assert (await maintenance.run_once())["online_drafts"] == 0
    async with prompt_db.cursor() as cur:
        await cur.execute("SELECT request_id FROM evaluation_online_failures")
        assert [row["request_id"] for row in await cur.fetchall()] == [active]
    assert (await wb.failure(result["failureId"]))[0]["title"] == "已入库"
