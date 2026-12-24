import httpx,pytest
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI
from api_view.auth import require_user
from agent.diagnostics import RequestDiagnostic,DiagnosticStore
from agent.prompt_releases.usage import UsageRecorder
from test_usage_accounting import finish,PRICES
from test_prompt_repository_mysql import prompt_db

@pytest.mark.asyncio
async def test_filters_preserve_owner_scope_and_legacy(prompt_db,monkeypatch):
 from api_view.api import diagnostics
 monkeypatch.setattr(diagnostics,'mysql_storage',prompt_db)
 app=FastAPI();app.include_router(diagnostics.router,prefix='/api');app.dependency_overrides[require_user]=lambda:'alice'
 store=DiagnosticStore(prompt_db);ids=[]
 for owner in ['alice','bob','alice']:
  d=RequestDiagnostic();d.owner=owner;d.route='sandbox';d.outcome='failure' if len(ids)==0 else 'success'
  d.on_tool_start({'name':'inventory_query'},'private-input',run_id='tool');d.on_tool_error(RuntimeError('private-error'),run_id='tool')
  d.usage=UsageRecorder(prices=PRICES);finish(d.usage,'model');summary=d.finish();summary['durationSeconds']=15 if not ids else 1;ids.append(d.request_id);await store.persist(summary)
 async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
  result=(await client.get('/api/diagnostics/requests?model=deepseek-flash&tool_error=true&min_duration=10&outcome=failure&sort=slowest')).json();assert result['total']==1 and result['items'][0]['requestId']==ids[0]
  assert (await client.get('/api/diagnostics/requests?request_id='+ids[1])).json()['items']==[]
  assert (await client.get('/api/diagnostics/requests?model=deepseek%')).json()['total']==0
  assert (await client.get('/api/diagnostics/requests?start=2030-01-01T00:00:00Z&end=2020-01-01T00:00:00Z')).status_code==422
  assert (await client.get('/api/diagnostics/requests?size=101')).status_code==422
  detail=(await client.get('/api/diagnostics/requests/'+ids[0])).json();assert detail['toolErrors']==1 and detail['stages'][0]['name']=='inventory_query'
  assert 'private-input' not in str(detail) and 'private-error' not in str(detail)


@pytest.mark.asyncio
async def test_alert_window_and_first_answer_sort_preserve_population(prompt_db, monkeypatch):
    from api_view.api import diagnostics
    monkeypatch.setattr(diagnostics, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(diagnostics.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    store = DiagnosticStore(prompt_db)
    start = datetime.now(timezone.utc) - timedelta(minutes=10)
    end = start + timedelta(minutes=5)
    ids = []
    for owner, outcome, elapsed, first, stamp in [
        ("alice", "failure", 30, 2, start),
        ("alice", "success", 30, 2, start + timedelta(seconds=30)),
        ("alice", "failure", 20, 4, end),
        ("alice", "success", 10, None, end),
        ("alice", "interrupted", 90, 10, end),
        ("bob", "failure", 60, 15, end),
        ("alice", "failure", 60, 12, end + timedelta(microseconds=1)),
    ]:
        diagnostic = RequestDiagnostic()
        diagnostic.owner, diagnostic.outcome, diagnostic.route = owner, outcome, "standard_quote"
        summary = diagnostic.finish()
        summary.update(durationSeconds=elapsed, firstAnswerSeconds=first, completedAt=stamp.isoformat())
        await store.persist(summary)
        ids.append(diagnostic.request_id)
    query = dict(start=start.isoformat(), end=end.isoformat(), completion_window="true",
                 completed_only="true", route="standard_quote")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/diagnostics/requests"
        slow = await client.get(url, params={**query, "min_duration": 10, "min_duration_exclusive": "true", "sort": "slowest"})
        assert slow.status_code == 200, slow.text
        assert slow.json()["completionWindow"] is True
        assert [item["requestId"] for item in slow.json()["items"]] == [ids[1], ids[2]]
        first = await client.get(url, params={**query, "sort": "first_answer"})
        assert [item["requestId"] for item in first.json()["items"]] == [ids[2], ids[1]]
        assert first.json()["items"][0]["firstAnswerSeconds"] == 4
        missed = await client.get(url, params={**query, "first_answer_missed": "true"})
        assert missed.json()["firstAnswerMissed"] is True
        assert [item["requestId"] for item in missed.json()["items"]] == [ids[3]]
        assert (await client.get(url, params={**query, "all_users": "true"})).status_code == 403


@pytest.mark.asyncio
async def test_end_only_anchors_history_to_selected_time(prompt_db, monkeypatch):
    from api_view.api import diagnostics
    monkeypatch.setattr(diagnostics, "mysql_storage", prompt_db)
    app = FastAPI()
    app.include_router(diagnostics.router)
    app.dependency_overrides[require_user] = lambda: "alice"
    end = datetime.now(timezone.utc) - timedelta(hours=2)
    store = DiagnosticStore(prompt_db)
    for minutes in (61, 30, -1):
        d = RequestDiagnostic()
        d.owner, d.route, d.outcome = "alice", "sandbox", "success"
        await store.persist(dict(d.finish(), completedAt=(end-timedelta(minutes=minutes)).isoformat()))
        if minutes == 30:
            expected = d.request_id
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get("/diagnostics/requests", params={"end": end.isoformat(), "minutes": 60})
        assert [r["requestId"] for r in res.json()["items"]] == [expected]
