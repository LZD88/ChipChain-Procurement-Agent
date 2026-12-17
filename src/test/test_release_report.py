from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from agent.authorization import PROMPT_VIEW
from agent.prompt_releases.bundles import builtin_bundle
from agent.prompt_releases.service import PromptReleaseService
from api_view.api import prompt_releases
from api_view.auth import require_user
from test_prompt_canary_guard import add_samples
from test_prompt_lifecycle import complete_synthetic_pair
from test_prompt_repository_mysql import prompt_db


@pytest.mark.asyncio
async def test_report_uses_equal_stable_windows_and_stops_at_rollback(prompt_db, monkeypatch):
    service = PromptReleaseService(prompt_db)
    await service.initialize("alice")
    app = FastAPI()
    app.include_router(prompt_releases.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    monkeypatch.setattr(prompt_releases, "mysql_storage", prompt_db)
    url = "/api/prompt-releases/report"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(url)).status_code == 403
        await prompt_db.grant_capability("alice", PROMPT_VIEW)
        assert (await client.get(url)).json()["report"] is None
        candidate = await service.create_version({**builtin_bundle().roles, "main": "更清楚的回答"}, "alice", "报告测试")
        pair = await service.pair(candidate.version, "alice")
        await complete_synthetic_pair(prompt_db, pair)
        gate = await service.gate(pair["stableRunId"], pair["candidateRunId"], "alice")
        live = await service.transition("canary", "alice", expected_revision=1, idempotency_key="start", gateId=gate["gateId"])
        release = live["releaseId"]
        for cohort in ("stable","canary"):
            await add_samples(prompt_db, release, cohort, successes=19, durations=[2]*20, costs=[.01]*20, feedback=1)
        promoted = await service.transition("promote", "alice", expected_revision=2, idempotency_key="promote")
        requests = []
        for duration in (1, 3, 99):
            thread = str(uuid4())
            await prompt_db.register_thread(thread, "alice")
            admitted = await service.admit(thread, "alice", "lightweight")
            requests.append((admitted["requestId"], thread))
            await service.finalize(admitted, "success", {
                "durationSeconds": duration, "usageState": "complete", "costState": "complete",
                "modelCalls": 1, "inputTokens": 10, "outputTokens": 5, "knownCosts": {"USD": .02},
                "priceFingerprint": "one", "accountingVersion": "invocation-v2", "accountingScope": "agent-only"})
        await service.transition("rollback", "alice", expected_revision=promoted["revision"], idempotency_key="undo")
        async with prompt_db.cursor(transaction=True) as cur:
            await cur.execute("""
                UPDATE prompt_release_events SET created_at=DATE_SUB(NOW(6),INTERVAL
                    (CASE action WHEN 'canary' THEN 8 WHEN 'promote' THEN 4 ELSE 2 END) HOUR)
            """)
            await cur.execute("""
                UPDATE prompt_request_samples SET created_at=DATE_SUB(NOW(6),INTERVAL
                    (CASE WHEN revision<3 THEN 5 WHEN request_id=%s THEN 1 ELSE 3 END) HOUR)
            """, (requests[-1][0],))
            for user in ("alice", "bob"):
                await cur.execute("""
                    INSERT INTO answer_feedback(feedback_id,request_id,owner_user_id,thread_id,category,note,question,answer)
                    VALUES(%s,%s,%s,%s,'unhelpful','','','')
                """, (str(uuid4()), requests[0][0], user, requests[0][1]))
        response = await client.get(url)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        result = response.json()["report"]
        assert result["windowSeconds"] == 7200 and result["stopped"]
        assert result["before"]["completedCount"] == 20 and result["after"]["completedCount"] == 2
        assert result["after"]["version"] == candidate.version
        assert result["delta"] == pytest.approx({"successRate": .05, "negativeRate": .45,
                                                "p95Seconds": 1, "unitCost": .01})
        async with prompt_db.cursor(transaction=True) as cur:
            await cur.execute("UPDATE prompt_request_samples SET sample_json=JSON_SET(sample_json,'$.priceFingerprint','new') WHERE revision=3")
        report = (await client.get(url, params={"releaseId":release})).json()["report"]
        assert report["delta"]["unitCost"] is None and report["after"]["unitCost"] == .02
        assert (await client.get(url, params={"releaseId":str(uuid4())})).json()["report"] is None
