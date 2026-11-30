"""Opt-in cross-repository acceptance: disposable MySQL + native ERP + scripted LLM.

No production business writes, external model calls, sandbox commands or release changes.
Build the sibling ERP jar first; set CHIP_PLATFORM_ACCEPTANCE=true to run.
"""
import asyncio
from datetime import datetime,timezone
from decimal import Decimal
import json,os,re,secrets,socket,subprocess,tempfile
from pathlib import Path

import httpx
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage,HumanMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from test_prompt_repository_mysql import prompt_db
from test_prompt_execution import Model
from test_procurement_compare import PARTS,SUPPLIERS,INVENTORIES
from agent.diagnostics import RequestDiagnostic,DiagnosticStore
from agent.decision_repository import DecisionRepository,DecisionClaimedError
from agent.prompt_releases.usage import UsageRecorder
from agent.prompt_releases.bundles import builtin_bundle
from agent.policies.procurement import compare_candidates
from mcp_server.tools.procurement_tools import build_durable_evidence
from mcp_server.tools.order_tools import authorize_order_from_evidence,dispatch_claimed_order,_deterministic_order_number
from api_view.api.chat import record_hitl_approval_requests,record_hitl_resume_events

@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('CHIP_PLATFORM_ACCEPTANCE')!='true',reason='opt-in native cross-repository acceptance')
async def test_question_approval_real_erp_storage_reconciliation_and_diagnostic(prompt_db):
    erp=Path(__file__).resolve().parents[3]/'ChipSupply-Teaching-Platform'
    jar=erp/'target/ChipSupplyProcurementPlatform-1.0.0.jar';assert jar.is_file()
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
    password=secrets.token_urlsafe(24);settings=prompt_db.settings
    env={**os.environ,'CHIP_DB_URL':f'jdbc:mysql://{settings.host}:{settings.port}/{database}?useSSL=false&allowPublicKeyRetrieval=true&serverTimezone=UTC',
         'CHIP_DB_USER':settings.user,'CHIP_DB_PASSWORD':settings.password,'CHIP_SEED_DATA':'false','SERVER_PORT':str(port),
         'CHIP_BOOTSTRAP_PASSWORD':password,'CHIP_AGENT_PASSWORD':password,'CHIP_JWT_SECRET':secrets.token_hex(32)}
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
                    diagnostic=RequestDiagnostic();diagnostic.owner='alice';diagnostic.thread_id=thread;diagnostic.route='sandbox'
                    diagnostic.usage=UsageRecorder(prices={'fixture-model':{'inputPerMillion':1,'outputPerMillion':2,'currency':'USD'}})
                    repository=DecisionRepository(prompt_db)
                    comparison=compare_candidates(part_name='六轴惯性传感器',quantity=500,parts=PARTS,suppliers=SUPPLIERS,inventories=INVENTORIES,budget=Decimal('9000'),max_lead_time_days=14)
                    evidence,returned=build_durable_evidence(identity={'sub':'alice','thread':thread,'trace':diagnostic.request_id},request=comparison['request'],source={'parts':PARTS,'suppliers':SUPPLIERS,'inventories':INVENTORIES},result=comparison,now=datetime.now(timezone.utc).replace(tzinfo=None))
                    candidate=next(c for c in comparison['candidates'] if c['partId']==comparison['recommendedPartId'])
                    detail=[{k:candidate[k] for k in ('partId','quantity','unitPrice')}];created=[]
                    @tool
                    async def procurement_compare() -> dict:
                        """Compare fixture suppliers and persist immutable procurement evidence."""
                        await repository.insert(evidence);diagnostic.link('decisionId',evidence.decision_id);return returned
                    @tool
                    async def order_create() -> dict:
                        """Create a pending-review ERP order from approved immutable evidence."""
                        claim=await authorize_order_from_evidence(repository,owner_user_id='alice',decision_id=evidence.decision_id,policy_version='supplier-score-v1',order_detail=detail)
                        result=await dispatch_claimed_order(repository,agent_client,owner_user_id='alice',decision_id=evidence.decision_id,authorization=claim,request_data={'orderNumber':_deterministic_order_number(evidence.decision_id),'orderDetail':detail},trace_id=diagnostic.request_id)
                        created.append(result);diagnostic.link('orderId',result['id']);return result
                    def reply(content='',calls=[]):
                        return AIMessage(content=content,tool_calls=calls,usage_metadata={'input_tokens':100,'output_tokens':20,'total_tokens':120},response_metadata={'model_name':'fixture-model'})
                    model=Model(responses=[reply(calls=[{'name':'procurement_compare','args':{},'id':'qa-compare'}]),reply(calls=[{'name':'order_create','args':{},'id':'qa-order'}]),reply('采购单已创建，等待 ERP 人工审核。')])
                    graph=create_agent(model,tools=[procurement_compare,order_create],system_prompt=builtin_bundle().prompt('main'),middleware=[HumanInTheLoopMiddleware(interrupt_on={'order_create':True})],checkpointer=InMemorySaver())
                    config={'configurable':{'thread_id':thread},'callbacks':[diagnostic.usage,diagnostic]}
                    question='采购500片六轴惯性传感器，预算9000元，交期14天，先比较并等我批准。'
                    interrupted=await graph.ainvoke({'messages':[HumanMessage(question)]},config=config)
                    assert interrupted.get('__interrupt__') and not created
                    actions=interrupted['__interrupt__'][0].value['action_requests']
                    # The approval audit links the real decision, as the chat SSE boundary does.
                    for action in actions:action['args']={'decision_id':evidence.decision_id,'policy_version':'supplier-score-v1'}
                    await record_hitl_approval_requests(repository,thread_id=thread,user_id='alice',action_requests=actions)
                    await record_hitl_resume_events(repository,thread_id=thread,user_id='alice',decisions=[{'type':'approve'}])
                    result=await graph.ainvoke(Command(resume={'decisions':[{'type':'approve'}]}),config=config)
                    assert not result.get('__interrupt__') and len(created)==1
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
                    diagnostic.outcome='success';summary=diagnostic.finish();await DiagnosticStore(prompt_db).persist(summary)
                    assert summary['links']['orderId']==str(order_id) and summary['links']['decisionId']==evidence.decision_id
                    assert summary['usage']['modelCalls']==3 and summary['usage']['inputTokens']==300
                    assert summary['usage']['costState']=='complete'
        finally:
            process.terminate()
            try:await asyncio.to_thread(process.wait,timeout=15)
            except subprocess.TimeoutExpired:process.kill();await asyncio.to_thread(process.wait)
