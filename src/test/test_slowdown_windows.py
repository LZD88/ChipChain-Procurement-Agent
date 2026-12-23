from datetime import datetime, timedelta, timezone
from uuid import uuid4
import json
import pytest
from fastapi import HTTPException, Response

from agent.slowdown import compare_windows
from api_view.api import diagnostics
from test_prompt_repository_mysql import prompt_db


def test_parallel_intervals_are_not_added_or_ranked_without_a_baseline():
    def rows(n):
        span = dict(stage="model", name="example", start=0, end=n)
        return [dict(route="lightweight", duration=n+1, stages=[span, span])] * 20
    result = compare_windows(rows(5), rows(1))
    assert result["state"] == "slower"
    assert {r["kind"]:r["current"] for r in result["candidates"]} == {"model":5, "route":6}
    assert compare_windows(rows(5)[:19], rows(1))["state"] == "insufficient"
    assert compare_windows(rows(1), rows(5))["state"] == "stable"


@pytest.mark.asyncio
async def test_windows_are_scoped_and_boundary_is_counted_once(prompt_db, monkeypatch):
    monkeypatch.setattr(diagnostics, "mysql_storage", prompt_db)
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = end - timedelta(minutes=5)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.executemany(
            """INSERT INTO agent_request_diagnostics
            (request_id,owner_user_id,route,outcome,duration_seconds,summary_json,created_at)
            VALUES(%s,%s,'sandbox','success',%s,%s,%s)""",
            [(str(uuid4()), user, duration, json.dumps({"stages":[]}), stamp.replace(tzinfo=None))
             for user in ("alice","bob") for duration,stamp in [(1,start),(4,end)] for _ in range(20)])
    result = await diagnostics.slowdown_evidence(start,end,Response(),"alice",False)
    assert result["counts"] == [20,20] and result["candidates"][0]["name"] == "sandbox"
    with pytest.raises(HTTPException) as e:
        await diagnostics.slowdown_evidence(start,end,Response(),"alice",True)
    assert e.value.status_code == 403
