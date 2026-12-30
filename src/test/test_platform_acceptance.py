"""Opt-in cross-repository acceptance: disposable MySQL + native ERP + scripted LLM.

No production business writes, external model calls, sandbox commands or release changes.
Build the sibling ERP jar first; set CHIP_PLATFORM_ACCEPTANCE=true to run.
"""
import asyncio
from datetime import datetime,timezone
from decimal import Decimal
import json, os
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
from isolated_erp import isolated_erp
from test_prompt_execution import Model
from test_procurement_compare import PARTS,SUPPLIERS,INVENTORIES
from agent.business_value import business_value
from agent.diagnostics import CURRENT_DIAGNOSTIC,DiagnosticStore
from agent.decision_repository import DecisionRepository,DecisionClaimedError
from agent.prompt_releases.usage import aggregate_usage
from agent.prompt_releases.bundles import builtin_bundle
from agent.policies.procurement import compare_candidates
from mcp_server.tools.procurement_tools import _load_quote_candidates, build_durable_evidence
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
    erp = Path(__file__).resolve().parents[3] / 'ChipSupply-Teaching-Platform'
    override = os.getenv('CHIP_QUOTE_ERP_JAR')
    jars = [Path(override)] if override else list((erp / 'target').glob('ChipSupplyProcurementPlatform-*.jar'))
    assert len(jars) == 1, 'Specify one ERP jar with CHIP_QUOTE_ERP_JAR'
    async with isolated_erp(jars[0], prompt_db.settings) as instance:
        async with instance.db.cursor() as cur:
            for supplier in SUPPLIERS.values():
                await cur.execute('INSERT INTO supplier(id,supplier_code,name,credit_rating,status) VALUES(%s,%s,%s,%s,1)',(supplier['id'],'QA-S-'+str(supplier['id']),supplier['name'],supplier['creditRating']))
            for part in PARTS:
                await cur.execute('INSERT INTO part(id,part_code,name,model,purchase_price,supplier_id,min_order_quantity,lead_time_days) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(part['id'],part['partCode'],part['name'],part['model'],part['purchasePrice'],part['supplierId'],part['minOrderQuantity'],part['leadTimeDays']))
                await cur.execute('INSERT INTO inventory(part_id,current_quantity,safety_stock) VALUES(%s,%s,%s)',(part['id'],INVENTORIES[part['id']]['currentQuantity'],300))
        async with httpx.AsyncClient(base_url=instance.url, timeout=15, trust_env=False) as client:
            login = await client.post('/auth/login', json={'username': 'ops_user_1', 'password': instance.password})
            login.raise_for_status()
            agent_login = await client.post('/auth/login', json={
                'username': 'procurement_agent', 'password': instance.password,
            })
            agent_login.raise_for_status()
            client.headers['Authorization']='Bearer '+login.json()['data']['token']
            agent_headers={'Authorization':'Bearer '+agent_login.json()['data']['token']}
            async with httpx.AsyncClient(base_url=instance.url, headers=agent_headers, timeout=15, trust_env=False) as agent_client:
                thread='qa-acceptance';await prompt_db.register_thread(thread,'alice')
                repository=DecisionRepository(prompt_db)
                source = (await _load_quote_candidates(agent_client, "六轴惯性传感器")).model_dump()
                comparison = compare_candidates(part_name="六轴惯性传感器", quantity=500, unit="片",
                                                budget=Decimal("9000"), max_lead_time_days=14, **source)
                evidence, returned = build_durable_evidence(
                    identity={"sub": "alice", "thread": thread, "trace": str(uuid4())},
                    request=comparison["request"],
                    source=source,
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
                        policy_version=evidence.policy_version, order_detail=detail,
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
                    contract = json.loads((Path(__file__).resolve().parents[2] / "contracts/platform.json")
                                          .read_text(encoding="utf-8"))["requires"]["chat.sse"]
                    for requirement in contract["guarantees"]:
                        kind, _, field = requirement.partition(".")
                        for event in events:
                            if event["type"] == kind and field:
                                assert field in event, requirement
                    assert events[0]["type"] == "session"
                    assert events[-1]["type"] == "done" and events[-1]["interrupted"] is True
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
                async with instance.db.cursor() as cur:
                    await cur.execute('SELECT status FROM purchase_order WHERE id=%s',(order_id,));assert (await cur.fetchone())['status']==1
                assert (await agent_client.patch(f'/orders/update-status/{order_id}?status=2')).status_code==403
                assert (await agent_client.post(f'/control-tower/reconciliation/{order_id}/receipt',json={})).status_code==403
                for status in (2,3,4):
                    params = {"status": status}
                    if status == 4:
                        params["warehouseLocation"] = "QA-01"
                    response = await client.patch(f"/orders/update-status/{order_id}", params=params)
                    assert response.status_code == 200 and response.json()["code"] == 200, (status, response.json().get("message"))
                duplicate = await client.patch(f"/orders/update-status/{order_id}", params=params)
                assert duplicate.status_code == 409
                amount=Decimal(str(candidate['unitPrice']))*candidate['quantity']
                response=await client.post(f'/control-tower/reconciliation/{order_id}/invoice',json={'invoiceNumber':'QA-INVOICE','quantity':500,'amount':float(amount),'taxRate':13});assert response.status_code==200
                report=(await client.get('/v2/control-tower/reconciliation')).json()['data'];assert report['items'][0]['matchStatus']=='MATCHED'
                with pytest.raises(DecisionClaimedError):await authorize_order_from_evidence(repository,owner_user_id='alice',decision_id=evidence.decision_id,policy_version=evidence.policy_version,order_detail=detail)
                async with instance.db.cursor() as cur:
                    await cur.execute('SELECT COUNT(*) n FROM purchase_order');assert (await cur.fetchone())['n']==1
                    await cur.execute('SELECT current_quantity FROM inventory WHERE part_id=%s',(candidate['partId'],));assert (await cur.fetchone())['current_quantity']==INVENTORIES[candidate['partId']]['currentQuantity']+500
                diagnostics = DiagnosticStore(prompt_db)
                await diagnostics.persist(question_diagnostic)
                await diagnostics.persist(resume_diagnostic)
                assert question_diagnostic["links"]["decisionId"] == evidence.decision_id
                assert resume_diagnostic["links"]["orderId"] == str(order_id)
                value = await business_value(prompt_db, "alice", 1)
                assert value["decisions"] == value["orders"] == value["interventions"] == 1
                assert value["adopted"] == 1 and value["unverifiable"] == 0
                assert value["meanOrderSeconds"] > 0
                usage = aggregate_usage([question_diagnostic["usage"], resume_diagnostic["usage"]])
                assert usage["modelCalls"] == 3 and usage["inputTokens"] == 300
                assert usage["costState"] == "complete"
