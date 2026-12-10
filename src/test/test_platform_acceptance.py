"""Opt-in cross-repository acceptance: disposable MySQL + native ERP + scripted LLM.

No production business writes, external model calls, sandbox commands or release changes.
Build the sibling ERP jar first; set CHIP_PLATFORM_ACCEPTANCE=true to run.
"""
import asyncio
from datetime import datetime,timezone
from decimal import Decimal
import json,os,re,secrets,socket,subprocess,tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from test_chat_run_status_api import chat_app, disconnect_after_first_event
from test_prompt_repository_mysql import prompt_db
from test_prompt_execution import Model
from test_procurement_compare import PARTS,SUPPLIERS,INVENTORIES
from agent.diagnostics import CURRENT_DIAGNOSTIC,DiagnosticStore
from agent.decision_repository import DecisionRepository,DecisionClaimedError
from agent.prompt_releases.usage import aggregate_usage
from agent.prompt_releases.bundles import builtin_bundle
from agent.policies.procurement import compare_candidates
from mcp_server.tools.procurement_tools import build_durable_evidence
from mcp_server.tools.order_tools import authorize_order_from_evidence,dispatch_claimed_order,_deterministic_order_number
from api_view.api import chat, history

@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('CHIP_PLATFORM_ACCEPTANCE')!='true',reason='opt-in native cross-repository acceptance')
async def test_question_approval_real_erp_storage_reconciliation_and_diagnostic(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    app.include_router(history.router, prefix="/api")
    monkeypatch.setattr(history, "mysql_storage", prompt_db)
    monkeypatch.setenv(
        "MODEL_PRICES_JSON",
        '{"fixture-model":{"inputPerMillion":1,"outputPerMillion":2,"currency":"USD"}}',
    )
    erp=Path(__file__).resolve().parents[3]/'ChipSupply-Teaching-Platform'
    jars=sorted((erp/'target').glob('ChipSupplyProcurementPlatform-*.jar'),key=lambda item:item.stat().st_mtime_ns)
    assert jars,'Build the ERP jar before running the cross-repository acceptance test'
    jar=jars[-1]
    settings = prompt_db.settings
    assert settings.host == "127.0.0.1", "ERP acceptance uses a temporary loopback MySQL instance"
    async with prompt_db.cursor() as cur:
        await cur.execute('SELECT DATABASE() name');database=(await cur.fetchone())['name']
        assert re.fullmatch('prompt_test_[a-f0-9]{12}',database)
        ddl=(erp/'src/main/resources/db/schema.sql').read_text(encoding='utf-8')
        for statement in re.findall(r'CREATE TABLE IF NOT EXISTS .*?;',ddl,re.S):await cur.execute(statement)
        for supplier in SUPPLIERS.values():
            await cur.execute('INSERT INTO supplier(id,supplier_code,name,credit_rating,status) VALUES(%s,%s,%s,%s,1)',(supplier['id'],'QA-S-'+str(supplier['id']),supplier['name'],supplier['creditRating']))
        for part in PARTS:
            await cur.execute('INSERT INTO part(id,part_code,name,purchase_price,supplier_id,min_order_quantity,lead_time_days) VALUES(%s,%s,%s,%s,%s,%s,%s)',(part['id'],part['partCode'],part['name'],part['purchasePrice'],part['supplierId'],part['minOrderQuantity'],part['leadTimeDays']))
            await cur.execute('INSERT INTO inventory(part_id,current_quantity,safety_stock) VALUES(%s,%s,%s)',(part['id'],INVENTORIES[part['id']]['currentQuantity'],300))
    with socket.socket() as port_socket:
        port_socket.bind(('127.0.0.1',0));port=port_socket.getsockname()[1]
    password=secrets.token_urlsafe(24)
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("CHIP_", "SPRING_", "SERVER_", "MANAGEMENT_", "OTEL_"))
    }
    env.update(
        CHIP_DB_URL=(
            f"jdbc:mysql://{settings.host}:{settings.port}/{database}"
            "?useSSL=false&allowPublicKeyRetrieval=true&serverTimezone=UTC"
        ),
        CHIP_DB_USER=settings.user,
        CHIP_DB_PASSWORD=settings.password,
        CHIP_SEED_DATA="false",
        SERVER_ADDRESS="127.0.0.1",
        SERVER_PORT=str(port),
        CHIP_REDIS_HOST="127.0.0.1",
        CHIP_REDIS_PORT="1",
        CHIP_RABBITMQ_HOST="127.0.0.1",
        CHIP_RABBITMQ_PORT="1",
        CHIP_BOOTSTRAP_PASSWORD=password,
        CHIP_AGENT_PASSWORD=password,
        CHIP_JWT_SECRET=secrets.token_hex(32),
    )
    with tempfile.TemporaryFile() as log:
        process=subprocess.Popen([os.getenv('JAVA_BIN','D:/codex/jdks/jdk-21.0.13.0.2+1/bin/java.exe'),'-jar',str(jar),
            '--management.health.redis.enabled=false','--management.health.rabbit.enabled=false'],env=env,cwd=erp,stdout=log,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        try:
            async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}/api',timeout=15) as client:
                async with asyncio.timeout(75):
                    while True:
                        assert process.poll() is None,'isolated ERP failed startup; private log retained only during test'
                        try:
                            response=await client.get('/auth/me')
                            if response.status_code==401:
                                login=await client.post('/auth/login',json={'username':'ops_user_1','password':password})
                                if login.status_code==200:
                                    agent_login=await client.post('/auth/login',json={'username':'procurement_agent','password':password})
                                    if agent_login.status_code==200:break
                        except httpx.HTTPError:pass
                        await asyncio.sleep(.5)
                client.headers['Authorization']='Bearer '+login.json()['data']['token']
                agent_headers={'Authorization':'Bearer '+agent_login.json()['data']['token']}
                async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}/api',headers=agent_headers,timeout=15) as agent_client:
                    thread='qa-acceptance';await prompt_db.register_thread(thread,'alice')
                    repository=DecisionRepository(prompt_db)
                    comparison=compare_candidates(part_name='六轴惯性传感器',quantity=500,parts=PARTS,suppliers=SUPPLIERS,inventories=INVENTORIES,budget=Decimal('9000'),max_lead_time_days=14)
                    evidence, returned = build_durable_evidence(
                        identity={"sub": "alice", "thread": thread, "trace": str(uuid4())},
                        request=comparison["request"],
                        source={"parts": PARTS, "suppliers": SUPPLIERS, "inventories": INVENTORIES},
                        result=comparison,
                        now=datetime.now(timezone.utc).replace(tzinfo=None),
                    )
                    candidate=next(c for c in comparison['candidates'] if c['partId']==comparison['recommendedPartId'])
                    detail=[{k:candidate[k] for k in ('partId','quantity','unitPrice')}];created=[]
                    dispatch_ready = asyncio.Event()
                    release_dispatch = asyncio.Event()
                    @tool
                    async def procurement_compare() -> dict:
                        """Compare fixture suppliers and persist immutable procurement evidence."""
                        await repository.insert(evidence)
                        CURRENT_DIAGNOSTIC.get().link('decisionId', evidence.decision_id)
                        return returned
                    @tool
                    async def order_create(decision_id: str) -> dict:
                        """Create a pending-review ERP order from approved immutable evidence."""
                        diagnostic = CURRENT_DIAGNOSTIC.get()
                        dispatch_ready.set()
                        await release_dispatch.wait()
                        claim = await authorize_order_from_evidence(
                            repository, owner_user_id="alice", decision_id=decision_id,
                            policy_version="supplier-score-v1", order_detail=detail,
                        )
                        result = await dispatch_claimed_order(
                            repository, agent_client, owner_user_id="alice", decision_id=decision_id,
                            authorization=claim, trace_id=diagnostic.request_id,
                            request_data={"orderNumber": _deterministic_order_number(decision_id), "orderDetail": detail},
                        )
                        created.append(result)
                        diagnostic.link("orderId", result["id"])
                        return result

                    def reply(content="", calls=None):
                        return AIMessage(
                            content=content, tool_calls=calls or [],
                            usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                            response_metadata={"model_name": "fixture-model"},
                        )

                    completed_reply = "采购单已创建，等待 ERP 人工审核。"
                    model = Model(responses=[
                        reply(calls=[{"name": "procurement_compare", "args": {}, "id": "qa-compare"}]),
                        reply(calls=[{
                            "name": "order_create", "id": "qa-order", "args": {"decision_id": evidence.decision_id},
                        }]),
                        reply(completed_reply),
                    ])
                    graph = create_agent(
                        model, tools=[procurement_compare, order_create],
                        system_prompt=builtin_bundle().prompt("main"),
                        middleware=[HumanInTheLoopMiddleware(interrupt_on={"order_create": True})],
                        checkpointer=prompt_db.checkpointer,
                    )
                    guard = SimpleNamespace(
                        check_text=AsyncMock(return_value=None), check_resume=AsyncMock(return_value=None),
                    )
                    monkeypatch.setattr(chat, "get_input_guard", lambda: guard)
                    monkeypatch.setattr(chat.agent_loader, "get_agent_for_user", AsyncMock(return_value=graph))
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as browser:
                        history_path = f"/api/history/{thread}/messages"
                        initial = await browser.post("/api/chat/stream", json={
                            "thread_id": thread, "request_id": str(uuid4()),
                            "message": "采购500片六轴惯性传感器，预算9000元，交期14天，先比较并等我批准。",
                        })
                        assert initial.status_code == 200
                        events = [json.loads(line[6:]) for line in initial.text.splitlines() if line.startswith("data: ")]
                        assert any(event["type"] == "interrupt" for event in events)
                        assert not created
                        waiting = await browser.get(history_path)
                        assert waiting.status_code == 200
                        approval = waiting.json()["interrupt_data"]
                        assert approval and approval["interrupt_type"] == "hitl_approval"
                        assert approval["action_requests"][0]["args"]["decision_id"] == evidence.decision_id
                        question_diagnostic = await app.state.diagnostic_store.wait_for(initial.headers["X-Request-ID"])

                        resume_id = str(uuid4())
                        resume_path = f"/api/chat/{thread}/resume"
                        payload = {"request_id": resume_id, "resume": {"decisions": [{"type": "approve"}]}}
                        try:
                            diagnostic_id = await disconnect_after_first_event(app, headers, resume_path, payload)
                            try:
                                await asyncio.wait_for(dispatch_ready.wait(), timeout=10)
                            except TimeoutError:
                                state = (await browser.get(f"/api/chat-runs/{resume_id}")).json()
                                pytest.fail(f"Approval did not reach ERP dispatch: {state}")
                            duplicate = await browser.post(resume_path, json=payload)
                            assert duplicate.status_code == 200
                            assert duplicate.json()["status"] == "running"
                            assert duplicate.headers["Location"] == f"/api/chat-runs/{resume_id}"
                            guard.check_resume.assert_awaited_once()
                        finally:
                            release_dispatch.set()

                        resume_diagnostic = await app.state.diagnostic_store.wait_for(diagnostic_id)
                        state = (await browser.get(duplicate.headers["Location"])).json()
                        restored_response = await browser.get(history_path)
                        assert restored_response.status_code == 200
                        restored = restored_response.json()
                        assert state["status"] == "success", restored["messages"]
                        assert state["thread_id"] == thread
                        assert restored["interrupt_data"] is None
                        assert restored["messages"][-1]["content"] == completed_reply
                    events = await repository.events_for_owner(evidence.decision_id, "alice")
                    assert sum(event["event_type"] == "APPROVED" for event in events) == 1
                    assert sum(event["event_type"] == "ERP_DISPATCHED" for event in events) == 1
                    assert len(created) == 1
                    order_id=created[0]['id']
                    async with prompt_db.cursor() as cur:
                        await cur.execute('SELECT status FROM purchase_order WHERE id=%s',(order_id,));assert (await cur.fetchone())['status']==1
                    assert (await agent_client.patch(f'/orders/update-status/{order_id}?status=2')).status_code==403
                    assert (await agent_client.post(f'/control-tower/reconciliation/{order_id}/receipt',json={})).status_code==403
                    for status in (2,3,4):
                        response=await client.patch(f'/orders/update-status/{order_id}?status={status}');assert response.status_code==200 and response.json()['code']==200
                    duplicate=await client.patch(f'/orders/update-status/{order_id}?status=4');assert duplicate.status_code==409
                    amount=Decimal(str(candidate['unitPrice']))*candidate['quantity']
                    response=await client.post(f'/control-tower/reconciliation/{order_id}/invoice',json={'invoiceNumber':'QA-INVOICE','quantity':500,'amount':float(amount),'taxRate':13});assert response.status_code==200
                    report=(await client.get('/v2/control-tower/reconciliation')).json()['data'];assert report['items'][0]['matchStatus']=='MATCHED'
                    with pytest.raises(DecisionClaimedError):await authorize_order_from_evidence(repository,owner_user_id='alice',decision_id=evidence.decision_id,policy_version='supplier-score-v1',order_detail=detail)
                    async with prompt_db.cursor() as cur:
                        await cur.execute('SELECT COUNT(*) n FROM purchase_order');assert (await cur.fetchone())['n']==1
                        await cur.execute('SELECT current_quantity FROM inventory WHERE part_id=%s',(candidate['partId'],));assert (await cur.fetchone())['current_quantity']==INVENTORIES[candidate['partId']]['currentQuantity']+500
                    diagnostics = DiagnosticStore(prompt_db)
                    await diagnostics.persist(question_diagnostic)
                    await diagnostics.persist(resume_diagnostic)
                    assert question_diagnostic["links"]["decisionId"] == evidence.decision_id
                    assert resume_diagnostic["links"]["orderId"] == str(order_id)
                    usage = aggregate_usage([question_diagnostic["usage"], resume_diagnostic["usage"]])
                    assert usage["modelCalls"] == 3 and usage["inputTokens"] == 300
                    assert usage["costState"] == "complete"
        finally:
            process.terminate()
            try:await asyncio.to_thread(process.wait,timeout=15)
            except subprocess.TimeoutExpired:process.kill();await asyncio.to_thread(process.wait)
