import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import json
import pytest
from fastapi import HTTPException, Response

from agent.slowdown import compare_windows, slowdown
from api_view.api import diagnostics
from test_prompt_repository_mysql import prompt_db


def test_input_check_regression_is_visible_alongside_the_route():
    from agent.diagnostics import RequestDiagnostic

    def window(delay):
        ticks = iter((0, 0, delay, delay + .9))
        request = RequestDiagnostic(clock=lambda: next(ticks))
        request.route, request.outcome = "lightweight", "success"
        with request.stage("input_check"):
            pass
        summary = request.finish()
        return [dict(route=summary["route"], duration=summary["durationSeconds"], stages=summary["stages"])] * 20

    result = compare_windows(window(4.1), window(.1))
    candidates = {row["kind"]: row for row in result["candidates"]}
    assert "route" in candidates
    check = candidates["input_check"]
    assert check["current"] - check["previous"] == pytest.approx(4)
    assert check["count"] == check["previousCount"] == 20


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


@pytest.mark.asyncio
async def test_seven_days_uses_weighted_history_even_after_eviction(prompt_db, monkeypatch):
    from agent.diagnostics import DiagnosticStore, RequestDiagnostic

    monkeypatch.setattr(diagnostics, "mysql_storage", prompt_db)
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(days=7)

    # Keep both seven-day checks at the same instant even if the writes cross a minute.
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return end.astimezone(tz) if tz is not None else end.astimezone().replace(tzinfo=None)

    monkeypatch.setattr(diagnostics, "datetime", FixedClock)
    store = DiagnosticStore(prompt_db, max_records=1)
    async def record(owner, stamp, seconds):
        d = RequestDiagnostic()
        d.owner, d.route, d.outcome = owner, "sandbox", "success"
        summary = dict(d.finish(), durationSeconds=seconds, completedAt=stamp.isoformat())
        await store.persist(summary)
        await store.persist(summary)

    for i in range(20):
        await record("alice", start + timedelta(minutes=1), 2 if i < 19 else 9)
    await record("bob", start + timedelta(minutes=2), 20)
    data = await diagnostics.slowdown_evidence(start, end, Response(), "alice", False)
    assert data["state"] == "insufficient" and data["previous"] is None
    assert data["counts"] == [20, 0] and data["current"] == 2
    for _ in range(20):
        await record("alice", start - timedelta(days=1), 1)
    data = await diagnostics.slowdown_evidence(start, end, Response(), "alice", False)
    assert data["state"] == "slower" and data["counts"] == [20, 20]
    assert data["previous"] == 1 and data["current"] == 2


def test_route_mix_shift_explains_increase_without_reporting_component_regression():
    def sample(heavy):
        return [dict(route="lightweight", duration=1, stages=[])] * (200-heavy) + [
            dict(route="sandbox", duration=10, stages=[])] * heavy
    result = compare_windows(sample(20), sample(10))
    assert (result["previous"], result["current"]) == (1, 10)
    assert result["candidates"] == []
    change, = result["routeShifts"]
    assert (change["route"], change["previousShare"], change["share"]) == ("sandbox", .05, .1)
    assert change["previous"] == change["current"] == 10


@pytest.mark.asyncio
async def test_evicted_recent_window_falls_back_to_minutes_but_never_rounds_to_zero(prompt_db, monkeypatch):
    from agent.diagnostics import DiagnosticStore, RequestDiagnostic

    monkeypatch.setattr(diagnostics, "mysql_storage", prompt_db)
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    store = DiagnosticStore(prompt_db, max_records=1)
    for seconds in (60, 15, 0):
        d = RequestDiagnostic()
        d.owner, d.route, d.outcome = "alice", "lightweight", "success"
        await store.persist(dict(d.finish(), completedAt=(end - timedelta(seconds=seconds)).isoformat()))
    data = await diagnostics.slowdown_evidence(end-timedelta(minutes=1), end, Response(), "alice")
    assert data["aggregation"] == "minute" and data["counts"] == [2, 1]
    short = await diagnostics.slowdown_evidence(end-timedelta(seconds=30), end, Response(), "alice")
    assert short["state"] == "detail_missing"


@pytest.mark.asyncio
async def test_pending_slow_requests_pause_both_windows_until_replay(prompt_db):
    from agent.diagnostics import DiagnosticStore, RequestDiagnostic
    from agent.mysql_storage import MySQLStorage

    end = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=1)
    span = timedelta(minutes=10)

    def event(stamp, seconds):
        request = RequestDiagnostic()
        request.owner, request.route, request.outcome = "alice", "lightweight", "success"
        return dict(request.finish(), completedAt=stamp.isoformat(), durationSeconds=seconds)

    async def compare(right=end, owner="alice", *, history=False, everyone=False):
        stop = right.replace(tzinfo=None)
        return await slowdown(prompt_db, owner, stop - span, stop, everyone, use_history=history)

    online = DiagnosticStore(prompt_db)
    for stamp in (end - span, end):
        for _ in range(20):
            await online.persist(event(stamp, 1))
    assert (await compare())["state"] == "stable"
    offline = DiagnosticStore(MySQLStorage(prompt_db.settings))
    offline.start()
    try:
        for _ in range(2):
            offline.submit(event(end, 15))
    finally:
        await offline.close()

    for result in (await compare(), await compare(end + span, history=True),
                   await compare(owner="bob", everyone=True)):
        assert result["state"] == "incomplete" and not result["candidates"]
        assert "current" not in result and "previous" not in result
    assert (await compare(owner="bob"))["state"] == "insufficient"
    assert (await compare(end + 2 * span))["state"] == "insufficient"
    online.start()
    try:
        async with asyncio.timeout(5):
            while (result := await compare())["state"] == "incomplete":
                await asyncio.sleep(.02)
    finally:
        await online.close()
    assert result["state"] == "slower" and result["counts"] == [22, 20]
    assert (result["previous"], result["current"]) == (1, 15)
