"""Quality-loop API: explicit capability and owner checks, additive evidence only."""
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from api_view.auth import require_same_origin_request, require_user
from agent.mysql_storage import mysql_storage
from agent.data_domains import evaluation
from agent.authorization import require_evaluation_maintain, require_evaluation_view
from agent.evaluation.repository import EvaluationConflictError, EvaluationRepository
from agent.evaluation.triage import reviews_for_run
from agent.evaluation import quality_loop as service

router = APIRouter(dependencies=[Depends(require_same_origin_request)])
evaluation_router = APIRouter(dependencies=[Depends(require_same_origin_request)])


def no_store(response):
    response.headers['Cache-Control']='no-store'


async def action(awaitable):
    try:return await awaitable
    except EvaluationConflictError as error:raise HTTPException(409,str(error),headers={'Cache-Control':'no-store'}) from None
    except ValueError as error:raise HTTPException(422,str(error),headers={'Cache-Control':'no-store'}) from None


async def access(actor, response, maintain=False):
    no_store(response)
    allowed=await (require_evaluation_maintain(mysql_storage,actor) if maintain else require_evaluation_view(mysql_storage,actor))
    if not allowed:raise HTTPException(403,'无评测维护权限' if maintain else '无评测查看权限',headers={'Cache-Control':'no-store'})


@router.post('/feedback',status_code=201)
async def submit(body:service.FeedbackRequest,response:Response,actor:str=Depends(require_user)):
    no_store(response)
    return await action(service.submit_feedback(mysql_storage,body,actor))


@router.get('/feedback')
async def own_feedback(response:Response,request_id:UUID|None=None,actor:str=Depends(require_user)):
    no_store(response)
    return await service.feedback_list(mysql_storage,actor,request_id=request_id)


@router.get('/feedback/requests/{request_id}/evidence')
async def evidence(request_id:UUID,response:Response,actor:str=Depends(require_user)):
    no_store(response)
    async with mysql_storage.cursor() as cur:
        await cur.execute('''SELECT summary_json,thread_id FROM agent_request_diagnostics
          WHERE request_id=%s AND owner_user_id=%s AND created_at>=UTC_TIMESTAMP()-INTERVAL 7 DAY''',(str(request_id),actor))
        row=await cur.fetchone()
        await cur.execute('SELECT feedback_id,state,failure_id,source_run_id FROM answer_feedback WHERE request_id=%s AND owner_user_id=%s',(str(request_id),actor))
        feedback=await cur.fetchone()
        if not row and not feedback:raise HTTPException(404,'请求不存在或已超过保留期')
        summary=service.decode(row['summary_json']) if row else {}
        links=summary.get('links',{});events=[];claim=None
        if links.get('decisionId'):
            await cur.execute('''SELECT event_type,created_at FROM procurement_decision_events
              WHERE decision_id=%s AND owner_user_id=%s ORDER BY created_at LIMIT 50''',(links['decisionId'],actor))
            events=list(await cur.fetchall())
            await cur.execute('''SELECT claim_state,order_number FROM procurement_decision_claims
              WHERE decision_id=%s AND owner_user_id=%s''',(links['decisionId'],actor))
            claim=await cur.fetchone()
    return {'requestId':str(request_id),'threadId':row['thread_id'] if row else None,'links':links,
      'outcome':summary.get('outcome'),'events':events,'orderClaim':claim,
      'feedback':service.feedback_view(feedback) if feedback else None,
      'limitation':'仅关联已有证据；订单最终状态在 ERP 按其权限查看。诊断最长保留7天，反馈独立保留。'}


@evaluation_router.get('/evaluations/feedback')
async def list_feedback(response:Response,page:int=Query(1,ge=1),size:int=Query(20,ge=1,le=100),actor:str=Depends(require_user)):
    await access(actor,response)
    maintain=await require_evaluation_maintain(mysql_storage,actor)
    return {**await service.feedback_list(mysql_storage,actor,maintain=maintain,page=page,size=size),'canMaintain':maintain}


@evaluation_router.put('/evaluations/feedback/{feedback_id}/review')
async def review(feedback_id:UUID,body:service.FeedbackReview,response:Response,actor:str=Depends(require_user)):
    await access(actor,response,True)
    return await action(service.review_feedback(mysql_storage,str(feedback_id),body,actor))


@evaluation_router.post('/evaluations/feedback/{feedback_id}/import')
async def import_reviewed(feedback_id:UUID,body:service.FeedbackImport,response:Response,actor:str=Depends(require_user)):
    await access(actor,response,True)
    return await action(service.import_feedback(mysql_storage,str(feedback_id),body,actor))


@evaluation_router.get('/evaluations/governance')
async def list_governance(response:Response,actor:str=Depends(require_user)):
    from agent.evaluation.workbench import Workbench
    await access(actor,response)
    catalog=await Workbench(evaluation(mysql_storage)).catalog()
    items=[]
    for suite in catalog['suites']:
        items.append({**suite,**await service.governance(evaluation(mysql_storage),suite['suiteId'],suite['version'])})
    return {'items':items,'canMaintain':await require_evaluation_maintain(mysql_storage,actor)}


@evaluation_router.put('/evaluations/governance/{suite_id}/{version}')
async def update_suite(suite_id:str,version:int,body:service.GovernanceUpdate,response:Response,actor:str=Depends(require_user)):
    await access(actor,response,True)
    return await action(service.update_governance(evaluation(mysql_storage),suite_id,version,body,actor))


@evaluation_router.get('/evaluations/calibration')
async def calibration(response:Response,run_id:UUID|None=None,actor:str=Depends(require_user)):
    await access(actor,response)
    repo=EvaluationRepository(evaluation(mysql_storage))
    ids=[str(run_id)] if run_id else [r['run_id'] for r in await repo.list_runs(size=30)]
    reports=[]
    for run in ids:
        report=await repo.get_report(run)
        if report:reports.append({**report,'reviews':await reviews_for_run(evaluation(mysql_storage),run)})
    return {**service.calibration_rows(reports),'runLimit':30,'runCount':len(reports)}
