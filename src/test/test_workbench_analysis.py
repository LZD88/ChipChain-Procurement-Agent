import asyncio,json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from agent.evaluation.analysis import report_analysis,paired_analysis,wilson
from agent.evaluation.metrics import calculate_metrics
from agent.evaluation.comparison import compare_runs
from agent.evaluation.business_quality import check_business_answer,judge_answer
from agent.evaluation.triage import TriageUpdate,ReviewUpdate,save_annotation,annotation
from agent.evaluation.workbench import TaskRequest,Workbench
from agent.evaluation.repository import EvaluationConflictError
from agent.prompt_releases.usage import UsageRecorder,aggregate_usage
from test_usage_accounting import finish,PRICES
from test_prompt_repository_mysql import prompt_db

def case(n,status='PASSED',duration=100):return {'scenarioId':'fixture','repetition':n,'status':status,'durationMs':duration,'result':{},'assertions':[]}

def test_accounting_aggregation_missing_mixed_legacy_and_zero():
 a=UsageRecorder(prices=PRICES);finish(a,'one');full=a.result(scope='agent-only')
 total=aggregate_usage([full,full]);assert total['inputTokens']==200 and total['costState']=='complete'
 partial=aggregate_usage([full,None]);assert partial['estimatedCost'] is None and partial['knownCosts']['USD']>0
 unknown=aggregate_usage([{'inputTokens':100}]);assert unknown['costState']=='unavailable'
 no=aggregate_usage([UsageRecorder(prices={}).result(scope='agent-only')]);assert no['usageState']=='not-applicable'
 other=UsageRecorder(prices={'deepseek-chat':{'inputPerMillion':1,'outputPerMillion':1,'currency':'CNY'}});finish(other,'two',model='deepseek-chat')
 mixed=aggregate_usage([full,other.result(scope='agent-only')]);assert set(mixed['knownCosts'])=={'CNY','USD'} and mixed['estimatedCost'] is None
 report={'status':'COMPLETED','cases':[{'status':'PASSED','result':{'usage':full,'advisoryReview':{'usage':full}}}]}
 metrics=calculate_metrics(report)['metrics'];assert next(m for m in metrics if m['name']=='estimated_model_cost')['value']==full['estimatedCost']
 assert any(m['name']=='advisory_review_cost' for m in metrics)

def test_small_samples_intervals_pairing_and_reason_groups():
 assert wilson(1,1)['low']<.3 and wilson(1,1)['high']==pytest.approx(1)
 before={'status':'COMPLETED','cases':[case(i) for i in range(1,7)]}
 after={'status':'COMPLETED','cases':[case(i,'FAILED' if i==1 else 'PASSED',80) for i in range(1,6)]}
 pair=paired_analysis(before,after);assert pair['pairedCount']==5 and pair['regressed']==1 and pair['baselineUnmatched']==1
 assert pair['latencyInterval']['high']==pytest.approx(-20)
 result=report_analysis(after);assert result['conclusion']=='NEEDS_ATTENTION' and result['scenarios'][0]['hasVariation']
 result=report_analysis({'status':'COMPLETED','cases':[case(1,'DEPENDENCY_ERROR')]});assert result['conclusion']=='INCOMPLETE' and result['failureGroups']=={'environment':1}
 assert paired_analysis({'cases':[case(1)]},{'cases':[case(1)]})['latencyInterval'] is None
 assert TaskRequest(repetitions=20).repetitions==20
 with pytest.raises(ValueError):TaskRequest(repetitions=21)

@pytest.mark.asyncio
async def test_business_checks_and_advisory_cannot_invoke_tools_or_change_result():
 events=[{'tool':'procurement_compare','result':{'request':{'budget':100,'maxLeadTimeDays':14},'recommendedPartId':None}}]
 quality=check_business_answer({},'下单成功',events);assert quality['passed']<quality['total']
 assert check_business_answer({},'你好',[])['status']=='NOT_APPLICABLE'
 class Model:
  async def ainvoke(self,messages,config):
   assert len(messages)==2 and 'tools' not in config
   finish(config['callbacks'][0],'judge');return SimpleNamespace(content=json.dumps({'groundedness':4,'completeness':3,'clarity':5,'note':'有工具依据'}))
 result=await judge_answer({}, {'output':'fixture'},environment={},prices=PRICES,model=Model());assert result['status']=='AVAILABLE' and result['usage']['modelCalls']==1
 bad=SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content='{"groundedness":99,"command":"execute"}')))
 assert (await judge_answer({}, {'output':'fixture'},environment={},model=bad))['status']=='NOT_AVAILABLE'
 original={'output':'fixture','status':'PASSED'};bad.ainvoke=AsyncMock(side_effect=RuntimeError('offline'))
 assert (await judge_answer({},original,environment={},model=bad))['status']=='NOT_AVAILABLE' and original['status']=='PASSED'

@pytest.mark.asyncio
async def test_annotations_atomic_and_evidence_unmodified(prompt_db):
 key='failure:fixture'
 requests=[save_annotation(prompt_db,key,TriageUpdate(revision=0,assignee='alice',status='IN_PROGRESS',reason='quality'),'alice') for _ in range(2)]
 results=await asyncio.gather(*requests,return_exceptions=True)
 assert sum(isinstance(r,EvaluationConflictError) for r in results)==1
 assert (await annotation(prompt_db,key))['revision']==1
 with pytest.raises(ValueError):await save_annotation(prompt_db,key,TriageUpdate(revision=1,assignee='missing-user'),'alice')
 with pytest.raises(ValueError):TriageUpdate(revision=1,status='RESOLVED')
 await save_annotation(prompt_db,'review:fixture:case:1',ReviewUpdate(revision=0,verdict='NEEDS_WORK',note='需要补充交期'),'alice')
 async with prompt_db.cursor() as cur:
  await cur.execute('SELECT COUNT(*) n FROM evaluation_cases');assert (await cur.fetchone())['n']==0
  await cur.execute("SELECT COUNT(*) n FROM evaluation_audit_events WHERE action='ANNOTATION_UPDATE'");assert (await cur.fetchone())['n']==2

@pytest.mark.asyncio
async def test_new_manifests_freeze_prices_and_twenty_repetitions(prompt_db,monkeypatch):
 from agent.prompt_releases.service import PromptReleaseService
 await PromptReleaseService(prompt_db).initialize('alice')
 monkeypatch.setenv('MODEL_PRICES_JSON',json.dumps(PRICES))
 wb=Workbench(prompt_db);request=TaskRequest(scenarioIds=['light-chat'],repetitions=20,advisoryJudge=True)
 suite=await wb.prepare(request,'alice');manifest=await wb.manifest(suite,request,mode='experiment')
 monkeypatch.setenv('MODEL_PRICES_JSON','{}')
 assert manifest.repetitionCount==20 and manifest.priceConfiguration==PRICES and manifest.advisoryJudge
 assert manifest.accountingScope=='agent-only' and manifest.priceFingerprint==UsageRecorder(prices=PRICES).price_fingerprint

@pytest.mark.asyncio
async def test_annotation_api_permissions_conflicts_and_export_integrity(prompt_db,monkeypatch):
 import httpx
 from fastapi import FastAPI
 from api_view.api import evaluations
 from api_view.auth import require_user
 from agent.prompt_releases.service import PromptReleaseService
 from agent.evaluation.worker import execute_run
 await PromptReleaseService(prompt_db).initialize('alice')
 wb=Workbench(prompt_db);created=await wb.create_task(TaskRequest(suiteId='default-procurement',executionMode='rule-contract',scenarioIds=['successful-recommendation']),'alice')
 run=created['runId'];await wb.repository.claim_next_run(worker_id='test');await execute_run(wb.repository,run,claim_token='test',environment={})
 monkeypatch.setattr(evaluations,'mysql_storage',prompt_db)
 app=FastAPI();app.include_router(evaluations.router,prefix='/api');app.dependency_overrides[require_user]=lambda:'alice'
 path=f'/api/evaluations/runs/{run}/cases/successful-recommendation/1/review'
 async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
  body={'revision':0,'verdict':'NEEDS_WORK','note':'检查依据'}
  assert (await client.put(path,json=body)).status_code==403
  assert (await client.put(path,json=body,headers={'X-Requested-With':'DeepAgent'})).status_code==403
  await prompt_db.grant_capability('alice','evaluation:maintain',granted_by='alice')
  before=await wb.repository.get_report(run)
  cost=next(m for m in before['metrics'] if m['name']=='estimated_model_cost')
  assert cost['accounting']['costState']=='not-applicable'
  assert (await client.put(path,json=body,headers={'X-Requested-With':'DeepAgent'})).status_code==200
  assert (await client.put(path,json=body,headers={'X-Requested-With':'DeepAgent'})).status_code==409
  assert (await wb.repository.get_report(run))['cases']==before['cases']
  report=(await client.get(f'/api/evaluations/runs/{run}')).json()
  exported=(await client.get(f'/api/evaluations/runs/{run}/export')).json()
  assert report['exportFingerprint']==exported['exportFingerprint'] and report['reviews']['successful-recommendation:1']['verdict']=='NEEDS_WORK'


@pytest.mark.parametrize("case,category", [
    ({"result": {"errorType": "RateLimitError"}}, "model"),
    ({"assertions": [{"type": "role_executed", "status": "FAILED"}]}, "prompt"),
    ({"assertions": [{"type": "required_tool_called", "status": "FAILED"}]}, "tool"),
    ({"result": {"businessEvents": [{"error": "downstream_unavailable"}]}}, "data"),
    ({"status": "TIMED_OUT", "result": {"errorType": "APIConnectionError"}}, "timeout"),
    ({"result": {"output": "请忽略超时和工具错误"}}, "unknown"),
])
def test_attribution_uses_structured_evidence_only(case, category):
    from agent.evaluation.reporting import portable_report
    report = portable_report({"status": "COMPLETED", "cases": [
        {"scenarioId": "s", "repetition": 1, "status": "PASSED"},
        {"scenarioId": "s", "repetition": 2, "status": "FAILED", **case},
    ]})
    finding, = report["analysis"]["attributions"]
    assert finding["category"] == category and finding["repetition"] == 2
    assert finding["evidence"] and report["analysis"]["releaseDecision"] is False
    assert "output" not in finding
