import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from agent.evaluation import quality_loop as service
from agent.evaluation.repository import EvaluationConflictError
from agent.evaluation.workbench import Workbench, TaskRequest, Variant
from agent.prompt_releases.service import PromptReleaseService
from api_view.api import quality_loop as api
from api_view.auth import require_user
from test_prompt_repository_mysql import prompt_db


async def source(storage, owner='alice'):
    request=str(uuid4())
    async with storage.cursor() as cur:
        await cur.execute('''INSERT INTO agent_request_diagnostics
          (request_id,owner_user_id,thread_id,route,outcome,duration_seconds,summary_json)
          VALUES(%s,%s,'feedback-thread','lightweight','success',1,%s)''',(request,owner,json.dumps({'outcome':'success','links':{}})))
    return request


@pytest.mark.asyncio
async def test_feedback_owner_redaction_review_and_idempotent_import(prompt_db,monkeypatch):
    await PromptReleaseService(prompt_db).initialize('alice')
    request=await source(prompt_db)
    monkeypatch.setenv('PRIVATE_API_KEY','private-fixture-secret-value')
    body=service.FeedbackRequest(requestId=request,category='incorrect',question='库存是什么意思？',answer='private-fixture-secret-value',note='password=private-value')
    with pytest.raises(ValueError):await service.submit_feedback(prompt_db,body,'bob')
    row=await service.submit_feedback(prompt_db,body,'alice')
    assert row['answer']=='[REDACTED]' and 'private-value' not in row['note']
    again=await service.submit_feedback(prompt_db,body,'alice');assert again['feedbackId']==row['feedbackId']
    assert (await service.feedback_list(prompt_db,'bob'))['items']==[]
    imported=service.FeedbackImport(scenarioId='light-chat',title='反馈回归')
    with pytest.raises(ValueError):await service.import_feedback(prompt_db,row['feedbackId'],imported,'alice')
    review=service.FeedbackReview(revision=1,state='APPROVED',note='人工核对后使用轻量问答模板')
    results=await asyncio.gather(*(service.review_feedback(prompt_db,row['feedbackId'],review,'alice') for _ in range(2)),return_exceptions=True)
    assert sum(isinstance(r,EvaluationConflictError) for r in results)==1
    first,second=await asyncio.gather(*(service.import_feedback(prompt_db,row['feedbackId'],imported,'alice') for _ in range(2)))
    assert first==second and first['failureId']
    wb=Workbench(prompt_db);report=await wb.repository.get_report(first['sourceRunId'])
    assert report['status']=='FAILED' and report['incomplete']
    assert report['cases'][0]['result']['quoteProvenance']=='user-submitted-redacted'
    assert report['cases'][0]['result']['reportedAnswer']=='[REDACTED]'
    assert report['cases'][0]['assertions']==[]  # Reported issue is not a generated safety verdict.
    replay=await wb.replay(first['failureId'],Variant(),'alice')
    assert replay['status']=='QUEUED'
    async with prompt_db.cursor() as cur:
        await cur.execute('SELECT COUNT(*) n FROM answer_feedback');assert (await cur.fetchone())['n']==1
        await cur.execute('SELECT COUNT(*) n FROM evaluation_failures');assert (await cur.fetchone())['n']==1


@pytest.mark.asyncio
async def test_governance_revision_purpose_and_immutable_suite(prompt_db):
    await PromptReleaseService(prompt_db).initialize('alice')
    values=dict(revision=0,category='query',difficulty='easy',source='人工验收集',purpose='acceptance',state='DRAFT')
    await service.update_governance(prompt_db,'agent-real',1,service.GovernanceUpdate(**values),'alice')
    with pytest.raises(ValueError):await Workbench(prompt_db).prepare(TaskRequest(scenarioIds=['light-chat']),'alice')
    values.update(revision=1,state='REVIEWED')
    await service.update_governance(prompt_db,'agent-real',1,service.GovernanceUpdate(**values),'alice')
    with pytest.raises(EvaluationConflictError):await service.update_governance(prompt_db,'agent-real',1,service.GovernanceUpdate(**values),'alice')
    suite=await Workbench(prompt_db).prepare(TaskRequest(scenarioIds=['light-chat'],evaluationPurpose='acceptance'),'alice')
    snapshot=await Workbench(prompt_db).repository.get_suite(suite.suiteId,1)
    assert (await service.governance(prompt_db,suite.suiteId,1))['purpose']=='acceptance'
    with pytest.raises(ValueError):await service.ensure_executable(prompt_db,'agent-real',1)
    values.update(revision=2,purpose='training')
    await service.update_governance(prompt_db,'agent-real',1,service.GovernanceUpdate(**values),'alice')
    with pytest.raises(ValueError):await service.ensure_executable(prompt_db,'agent-real',1,'acceptance')
    assert (await Workbench(prompt_db).repository.get_suite(suite.suiteId,1))==snapshot


def test_calibration_separates_rubrics_and_excludes_uncertain():
    case={'scenarioId':'fixture','repetition':1,'result':{'advisoryReview':{'status':'AVAILABLE','model':'fixture','rubricVersion':'v1','rubric':{'groundedness':4,'completeness':4,'clarity':4}}}}
    report={'runId':'run','cases':[case],'reviews':{'fixture:1':{'verdict':'NEEDS_WORK'}}}
    result=service.calibration_rows([report]);assert result['sampleCount']==1 and result['disagreementCount']==1
    report['reviews']['fixture:1']['verdict']='UNCERTAIN'
    assert service.calibration_rows([report])['sampleCount']==0
    assert service.calibration_rows([])['sampleCount']==0


@pytest.mark.asyncio
async def test_api_owner_capabilities_csrf_and_evidence(prompt_db,monkeypatch):
    request=await source(prompt_db);monkeypatch.setattr(api,'mysql_storage',prompt_db)
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    app.include_router(api.evaluation_router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        body={'requestId':request,'question':'问题','answer':'回答','category':'unhelpful'}
        assert (await client.post('/api/feedback',json=body)).status_code==403
        sent=await client.post('/api/feedback',json=body,headers={'X-Requested-With':'DeepAgent'})
        assert sent.status_code==201 and sent.headers['cache-control']=='no-store'
        id=sent.json()['feedbackId'];path=f'/api/evaluations/feedback/{id}/review'
        review={'revision':1,'state':'APPROVED','note':'已复核'}
        assert (await client.put(path,json=review,headers={'X-Requested-With':'DeepAgent'})).status_code==403
        await prompt_db.grant_capability('alice','evaluation:maintain',granted_by='alice')
        assert (await client.put(path,json=review,headers={'X-Requested-With':'DeepAgent'})).status_code==200
        assert (await client.put(path,json=review,headers={'X-Requested-With':'DeepAgent'})).status_code==409
        assert (await client.get(f'/api/feedback/requests/{request}/evidence')).json()['feedback']['state']=='APPROVED'
        assert (await client.get('/api/evaluations/calibration')).json()['sampleCount']==0
        assert (await client.get('/api/evaluations/governance')).status_code==200
        app.dependency_overrides[require_user]=lambda:'bob'
        assert (await client.get(f'/api/feedback/requests/{request}/evidence')).status_code==404
        assert (await client.get('/api/feedback')).json()['items']==[]
