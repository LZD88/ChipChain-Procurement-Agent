import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from fastapi import FastAPI, Depends
from fastapi.responses import StreamingResponse
from agent.diagnostics import RequestDiagnostic, DiagnosticStore, CURRENT_DIAGNOSTIC, FIRST_ANSWER_TARGET
from agent.prompt_releases.usage import CURRENT_USAGE
from api_view.request_diagnostics import RequestDiagnosticsMiddleware
from api_view.auth import require_user
from test_prompt_repository_mysql import prompt_db

def test_intervals_are_not_added_and_finalize_once():
    clock=iter((0,2,5,6,8))
    d=RequestDiagnostic(clock=lambda:next(clock));d.owner="alice";d.route="lightweight"
    with d.stage("input_check"): pass
    d.answer(); d.outcome="success"
    result=d.finish()
    assert result["durationSeconds"]==8 and result["firstAnswerSeconds"]==6
    assert result["stages"]==[{"stage":"input_check","start":2,"end":5,"parent":None}]
    assert result["overlappingStages"] and d.finish() is None


def test_first_answer_target_counts_timeouts_but_excludes_cancelled_requests():
    def counts():
        return {
            (sample.labels["route"], sample.labels["result"]): sample.value
            for family in FIRST_ANSWER_TARGET.collect() for sample in family.samples
            if sample.name.endswith("_total")
        }

    def finish(route, outcome, delay):
        elapsed = 0
        diagnostic = RequestDiagnostic(clock=lambda: elapsed)
        diagnostic.route, diagnostic.outcome = route, outcome
        if delay is not None:
            elapsed = delay
            diagnostic.answer()
        elapsed = 30
        diagnostic.finish()
        assert diagnostic.finish() is None

    before = counts()
    for _ in range(20):
        finish("standard_quote", "success", 5)
        finish("lightweight", "success", 10)
    for _ in range(10):
        finish("standard_quote", "failure", None)
    finish("standard_quote", "cancelled", None)
    after = counts()
    assert {labels: after[labels] - before[labels] for labels in before} == {
        ("standard_quote", "met"): 20, ("standard_quote", "missed"): 10,
        ("lightweight", "met"): 20, ("lightweight", "missed"): 0,
    }

@pytest.mark.asyncio
@pytest.mark.parametrize("route",["direct","lightweight","sandbox","resume"])
async def test_complete_stream_retains_context_including_precheck(monkeypatch,route):
    from api_view import auth
    monkeypatch.setattr(auth.mysql_storage,"get_auth_user",AsyncMock(return_value={"username":"alice"}))
    app=FastAPI(); app.add_middleware(RequestDiagnosticsMiddleware)
    saved=[];app.state.diagnostic_store=SimpleNamespace(submit=saved.append)
    @app.post("/api/chat/stream")
    async def chat(actor=Depends(require_user)):
        d=CURRENT_DIAGNOSTIC.get();d.route=route
        with d.stage("input_check"): await asyncio.sleep(.001)
        async def content():
            assert CURRENT_USAGE.get() is d.usage
            yield 'data: {"type":"progress"}\n\n'
            d.answer();yield 'data: {"type":"token","content":"fixture"}\n\n';d.outcome="success"
        return StreamingResponse(content(),media_type="text/event-stream")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
        response=await client.post("/api/chat/stream",cookies={"deepagent_session":"fixture-session"})
    assert response.status_code==200 and saved[0]["requestId"]==response.headers["X-Request-ID"]
    assert saved[0]["route"]==route and saved[0]["owner"]=="alice"
    assert saved[0]["stages"][0]["stage"]=="input_check" and saved[0]["firstAnswerSeconds"] is not None
    assert "fixture" not in json.dumps(saved) and CURRENT_USAGE.get() is None

@pytest.mark.asyncio
async def test_store_owner_permissions_retention_and_capacity(prompt_db):
    from api_view.api import diagnostics
    app=FastAPI();app.include_router(diagnostics.router,prefix="/api")
    app.dependency_overrides[require_user]=lambda:"alice"
    diagnostics_storage=diagnostics.mysql_storage
    diagnostics.mysql_storage=prompt_db
    try:
        store=DiagnosticStore(prompt_db,capacity=1,max_records=2)
        for owner in ["alice","bob","alice"]:
            d=RequestDiagnostic();d.owner=owner;d.route="lightweight";d.outcome="success";summary=d.finish()
            await store.persist(summary)
            if owner=="bob": other_id=summary["requestId"]
        async with prompt_db.cursor() as cur:
            await cur.execute("SELECT COUNT(*) AS n FROM agent_request_diagnostics")
            assert (await cur.fetchone())["n"]==2
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            assert (await client.get('/api/diagnostics/requests/'+other_id)).status_code==404
            assert (await client.get('/api/diagnostics/requests?all_users=true')).status_code==403
            assert len((await client.get('/api/diagnostics/requests')).json()["items"])==1
        async with prompt_db.cursor() as cur:
            await cur.execute("UPDATE agent_request_diagnostics SET created_at=UTC_TIMESTAMP()-INTERVAL 8 DAY")
        d=RequestDiagnostic();d.owner="alice";d.route="direct";await store.persist(d.finish())
        async with prompt_db.cursor() as cur:
            await cur.execute("SELECT COUNT(*) AS n FROM agent_request_diagnostics")
            assert (await cur.fetchone())["n"]==1
        store.submit(summary);store.submit(summary);assert store.queue.qsize()==1
    finally: diagnostics.mysql_storage=diagnostics_storage

@pytest.mark.asyncio
async def test_background_export_failures_are_bounded_and_do_not_propagate():
    store=DiagnosticStore(None);store.persist=AsyncMock(side_effect=RuntimeError('unavailable'))
    store.start();store.submit({"owner":"alice"})
    await store.close()
    assert store.persist.await_count==2

@pytest.mark.asyncio
@pytest.mark.parametrize('outcome',['rejected','cancelled','exporter-failed'])
async def test_precheck_rejection_cancellation_and_exporter_failure(outcome):
    saved=[]
    class Writer:
        def submit(self, summary):
            saved.append(summary)
            if outcome=='exporter-failed': raise RuntimeError('offline')
    async def application(scope,receive,send):
        d=CURRENT_DIAGNOSTIC.get();d.owner='alice'
        with d.stage('input_check'):
            CURRENT_USAGE.get().on_chat_model_start({},[],run_id='guard',metadata={'accountingCategory':'guard'})
        if outcome=='cancelled': raise asyncio.CancelledError()
        await send({'type':'http.response.start','status':422 if outcome=='rejected' else 200,'headers':[]})
        await send({'type':'http.response.body','body':b'fixture'})
    app=SimpleNamespace(state=SimpleNamespace(diagnostic_store=Writer()))
    scope={'type':'http','path':'/api/chat/stream','app':app}
    if outcome=='cancelled':
        with pytest.raises(asyncio.CancelledError): await RequestDiagnosticsMiddleware(application)(scope,AsyncMock(),AsyncMock())
    else: await RequestDiagnosticsMiddleware(application)(scope,AsyncMock(),AsyncMock())
    assert len(saved)==1 and saved[0]['firstAnswerSeconds'] is None
    assert saved[0]['usage']['modelCalls']==1 and saved[0]['usage']['usageState']=='unavailable'
    assert saved[0]['outcome']==('cancelled' if outcome=='cancelled' else 'rejected' if outcome=='rejected' else 'cancelled')
    assert CURRENT_USAGE.get() is None and CURRENT_DIAGNOSTIC.get() is None

@pytest.mark.asyncio
async def test_repeated_migration_cleanup_without_new_request_and_explicit_admin(prompt_db,monkeypatch):
    from agent.diagnostics import DDL
    from api_view.api import diagnostics
    async with prompt_db.cursor() as cur:
        for _ in range(2):
            for ddl in DDL.values(): await cur.execute(ddl)
    d=RequestDiagnostic();d.owner='bob';d.link('orderId','<script>raw');d.link('decisionId','DEC-VALID')
    summary=d.finish();store=DiagnosticStore(prompt_db)
    await asyncio.gather(store.persist(summary),store.persist(summary))
    app=FastAPI();app.include_router(diagnostics.router,prefix='/api');app.dependency_overrides[require_user]=lambda:'alice'
    monkeypatch.setattr(diagnostics,'mysql_storage',prompt_db)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        assert (await client.get('/api/diagnostics/requests?size=101')).status_code==422
        await prompt_db.grant_capability('alice','diagnostics:view',granted_by='alice')
        detail=(await client.get('/api/diagnostics/requests/'+d.request_id)).json()
        assert detail['links']=={'decisionId':'DEC-VALID'}
        assert (await client.get('/api/diagnostics/requests?all_users=true')).json()['total']==1
    async with prompt_db.cursor() as cur:
        await cur.execute('UPDATE agent_request_diagnostics SET created_at=UTC_TIMESTAMP()-INTERVAL 8 DAY')
    await store.persist() # idle retention, independent from new traffic
    async with prompt_db.cursor() as cur:
        await cur.execute('SELECT COUNT(*) n FROM agent_request_diagnostics');assert (await cur.fetchone())['n']==0
