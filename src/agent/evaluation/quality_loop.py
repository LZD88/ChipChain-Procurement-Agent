"""Reviewed feedback and suite governance; never changes original execution evidence."""
import json
from aiomysql import IntegrityError
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from agent.evaluation.repository import EvaluationConflictError, EvaluationRepository
from agent.evaluation.online_failures import redact_question
from agent.data_domains import evaluation

DDL = {
    'answer_feedback': '''CREATE TABLE IF NOT EXISTS answer_feedback (
      feedback_id CHAR(36) PRIMARY KEY, request_id CHAR(36) NOT NULL,
      owner_user_id VARCHAR(32) NOT NULL, thread_id VARCHAR(150) NULL,
      category VARCHAR(32) NOT NULL, note TEXT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL,
      state VARCHAR(16) NOT NULL DEFAULT 'PENDING', revision INT NOT NULL DEFAULT 1,
      review_note VARCHAR(1000) NOT NULL DEFAULT '', reviewed_by VARCHAR(32) NULL,
      source_run_id CHAR(36) NULL, failure_id CHAR(36) NULL,
      created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
      UNIQUE KEY uq_feedback_request(request_id,owner_user_id),
      INDEX ix_feedback_owner(owner_user_id,created_at), INDEX ix_feedback_state(state,created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin''',
    'evaluation_suite_governance': '''CREATE TABLE IF NOT EXISTS evaluation_suite_governance (
      suite_id VARCHAR(64) NOT NULL, version INT NOT NULL, metadata_json JSON NOT NULL,
      revision INT NOT NULL, updated_by VARCHAR(32) NOT NULL, updated_at DATETIME(6) NOT NULL,
      PRIMARY KEY(suite_id,version)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin''',
}


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    requestId: UUID
    category: Literal['incorrect', 'missing_conditions', 'evidence_mismatch', 'unhelpful']
    question: str = Field(min_length=1, max_length=4000)
    answer: str = Field(min_length=1, max_length=8000)
    note: str = Field(default='', max_length=1000)


class FeedbackReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=1)
    state: Literal['APPROVED', 'REJECTED']
    note: str = Field(min_length=1, max_length=1000)


class FeedbackImport(BaseModel):
    model_config = ConfigDict(extra='forbid')
    scenarioId: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{1,63}$')
    title: str = Field(min_length=1, max_length=200)


class GovernanceUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=0)
    category: Literal['general', 'query', 'procurement', 'approval', 'recovery']
    difficulty: Literal['easy', 'medium', 'hard']
    source: str = Field(min_length=1, max_length=120)
    purpose: Literal['regression', 'acceptance', 'training']
    state: Literal['DRAFT', 'REVIEWED', 'RETIRED']


def decode(value):
    return json.loads(value) if isinstance(value, str) else value


async def audit(cur, actor, action, resource, metadata, *, feedback_store=None):
    table = "feedback_audit_events" if getattr(feedback_store, "online_only", False) else "evaluation_audit_events"
    await cur.execute(f'''INSERT INTO {table}
      (actor_user_id,action,resource_type,resource_id,outcome,metadata_json,created_at)
      VALUES(%s,%s,'QUALITY_LOOP',%s,'SUCCESS',%s,UTC_TIMESTAMP(6))''',
      (actor, action, resource, json.dumps(metadata, ensure_ascii=False)))


def feedback_view(row):
    names = {'feedback_id':'feedbackId','request_id':'requestId','owner_user_id':'owner',
             'thread_id':'threadId','review_note':'reviewNote','reviewed_by':'reviewedBy',
             'source_run_id':'sourceRunId','failure_id':'failureId','created_at':'createdAt'}
    return {names.get(k, k): v for k, v in row.items()}


async def submit_feedback(storage, body, actor):
    request_id = str(body.requestId)
    async with storage.cursor(transaction=True) as cur:
        await cur.execute('''SELECT thread_id,outcome FROM agent_request_diagnostics
          WHERE request_id=%s AND owner_user_id=%s AND created_at>=UTC_TIMESTAMP()-INTERVAL 7 DAY''', (request_id, actor))
        source = await cur.fetchone()
        if not source or source['outcome'] not in {'success','failure'}:
            raise ValueError('只能反馈本人最近已结束的回答，请稍后刷新请求记录')
        # The supplied quote is explicitly user evidence, not an authenticated model transcript.
        values = [redact_question(v) for v in (body.note, body.question, body.answer)]
        await cur.execute('''INSERT IGNORE INTO answer_feedback
          (feedback_id,request_id,owner_user_id,thread_id,category,note,question,answer)
          VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''',
          (str(uuid4()),request_id,actor,source['thread_id'],body.category,*values))
        inserted = cur.rowcount == 1
        await cur.execute('SELECT * FROM answer_feedback WHERE request_id=%s AND owner_user_id=%s', (request_id, actor))
        row = await cur.fetchone()
        if inserted:
            await audit(cur,actor,'FEEDBACK_CREATE',row['feedback_id'],{'requestId':request_id,'quoteProvenance':'user-submitted-redacted'},feedback_store=storage)
    return {**feedback_view(row),'quoteProvenance':'user-submitted-redacted'}


async def feedback_list(storage, actor, *, maintain=False, request_id=None, page=1, size=20):
    conditions=[];args=[]
    if not maintain: conditions.append('owner_user_id=%s');args.append(actor)
    if request_id: conditions.append('request_id=%s');args.append(str(request_id))
    where=' WHERE '+' AND '.join(conditions) if conditions else ''
    async with storage.cursor() as cur:
        await cur.execute('SELECT COUNT(*) AS n FROM answer_feedback'+where,tuple(args))
        total=(await cur.fetchone())['n']
        await cur.execute('SELECT * FROM answer_feedback'+where+' ORDER BY created_at DESC,feedback_id LIMIT %s OFFSET %s',tuple(args+[size,(page-1)*size]))
        rows=await cur.fetchall()
    return {'items':[feedback_view(r) for r in rows],'total':total,'page':page,'size':size}


async def review_feedback(storage, feedback_id, body, actor):
    async with storage.cursor(transaction=True) as cur:
        await cur.execute('SELECT * FROM answer_feedback WHERE feedback_id=%s FOR UPDATE',(feedback_id,))
        row=await cur.fetchone()
        if not row:raise ValueError('反馈不存在')
        if row['source_run_id']:raise EvaluationConflictError('已导入的审核记录不可重新改判')
        await cur.execute('''UPDATE answer_feedback SET state=%s,review_note=%s,reviewed_by=%s,revision=revision+1
          WHERE feedback_id=%s AND revision=%s''',(body.state,redact_question(body.note),actor,feedback_id,body.revision))
        if cur.rowcount!=1:raise EvaluationConflictError('反馈已更新，请刷新后再审核')
        await audit(cur,actor,'FEEDBACK_REVIEW',feedback_id,{'state':body.state,'revision':body.revision+1},feedback_store=storage)
        await cur.execute('SELECT * FROM answer_feedback WHERE feedback_id=%s',(feedback_id,))
        return feedback_view(await cur.fetchone())


async def import_feedback(storage, feedback_id, body, actor):
    from agent.evaluation.workbench import Workbench, TaskRequest, Variant, CaptureRequest, real_suite
    offline = evaluation(storage)
    wb=Workbench(offline)
    async with storage.cursor() as cur:
        await cur.execute('SELECT * FROM answer_feedback WHERE feedback_id=%s',(feedback_id,));row=await cur.fetchone()
    if not row or row['state']!='APPROVED':raise ValueError('仅已审核通过的反馈可以导入回归')
    if row['failure_id']:return {'failureId':row['failure_id'],'sourceRunId':row['source_run_id']}
    await ensure_executable(offline,'agent-real',1)
    template=next((s for s in real_suite(actor).scenarios if s.id==body.scenarioId),None)
    if not template:raise ValueError('请选择已有审核模板；不会执行用户提供的代码或断言')
    template=template.model_copy(update={'fixture':{**template.fixture,'question':row['question']}})
    source=real_suite(actor).model_copy(update={'scenarios':(template,)})
    suite=await wb.prepare(TaskRequest(scenarioIds=[template.id]),actor,frozen=source.model_dump())
    manifest=await wb.manifest(suite,Variant(),mode='experiment')
    async with storage.cursor(transaction=True) as cur:
        await cur.execute('SELECT * FROM answer_feedback WHERE feedback_id=%s FOR UPDATE',(feedback_id,));current=await cur.fetchone()
        if current['state']!='APPROVED':raise EvaluationConflictError('审核状态已变化，请刷新')
        # Reserve the identifier before crossing databases. Retries repair a lost reply
        # without letting another reviewer change an already approved source.
        run_id = current["source_run_id"] or str(uuid4())
        if not current["source_run_id"]:
            await cur.execute("UPDATE answer_feedback SET source_run_id=%s, revision=revision+1 WHERE feedback_id=%s",
                              (run_id, feedback_id))
    async with offline.cursor(transaction=True) as cur:
        provenance = {"provenance": "reviewed-user-feedback", "sourceRequestId": row["request_id"],
                      "feedbackId": feedback_id, "incomplete": True, "reason": "human_reported_quality_issue",
                      "quoteProvenance": "user-submitted-redacted"}
        try:
            await cur.execute("""INSERT INTO evaluation_runs(run_id,suite_id,suite_version,requested_by,execution_mode,status,
              manifest_json,result_json,created_at,finished_at) VALUES(%s,%s,1,%s,'experiment','FAILED',%s,%s,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""",
              (run_id,suite.suiteId,actor,json.dumps({**manifest.model_dump(mode='json'),'manifestFingerprint':manifest.fingerprint()}),json.dumps(provenance)))
        except IntegrityError as exc:
            if exc.args[0] != 1062:
                raise
            await cur.execute("SELECT scenario_id FROM evaluation_cases WHERE run_id=%s LIMIT 1 FOR SHARE", (run_id,))
            case = await cur.fetchone()
            if not case or case["scenario_id"] != body.scenarioId:
                raise EvaluationConflictError("反馈已按另一模板导入") from exc
        else:
            await cur.execute("""INSERT INTO evaluation_cases(run_id,scenario_id,repetition,status,input_json,output_json,created_at,finished_at)
              VALUES(%s,%s,1,'FAILED',%s,%s,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""",
              (run_id,template.id,json.dumps({'fixture':template.fixture},ensure_ascii=False),json.dumps({**provenance,'reportedAnswer':row['answer'],'replayUsesIsolatedFixtures':True},ensure_ascii=False)))
    # Existing capture is unique on source run/scenario/repetition; interrupted imports safely resume.
    captured=await wb.capture(CaptureRequest(runId=run_id,scenarioId=template.id,title=redact_question(body.title)),actor)
    async with storage.cursor(transaction=True) as cur:
        await cur.execute('UPDATE answer_feedback SET failure_id=%s WHERE feedback_id=%s AND failure_id IS NULL',(captured['failureId'],feedback_id))
        if cur.rowcount:await audit(cur,actor,'FEEDBACK_IMPORT',feedback_id,{'sourceRunId':run_id,'failureId':captured['failureId']},feedback_store=storage)
    return {'failureId':captured['failureId'],'sourceRunId':run_id}


async def governance(storage, suite_id, version):
    async with storage.cursor() as cur:
        await cur.execute('SELECT metadata_json,revision,updated_by FROM evaluation_suite_governance WHERE suite_id=%s AND version=%s',(suite_id,version));row=await cur.fetchone()
    if row:return {**decode(row['metadata_json']),'revision':row['revision'],'updatedBy':row['updated_by']}
    builtin=suite_id in {'agent-real','default-procurement','prompt-release-v2'}
    return {'category':'general','difficulty':'medium','source':'builtin' if builtin else 'published-suite',
            'purpose':'regression','state':'REVIEWED' if builtin else 'DRAFT','revision':0}


async def ensure_executable(storage, suite_id, version, purpose='regression', *, paired_replay=False):
    info=await governance(storage,suite_id,version)
    if info.get('replayOnly') and not paired_replay:
        raise ValueError('脱敏回放快照仅用于原实验的配对重跑')
    if info['state']!='REVIEWED' or info['purpose']=='training' or info['purpose']!=purpose:
        raise ValueError('套件须审核且用途与本次执行相符；训练集不能作为验收或回归依据')
    return info


async def update_governance(storage, suite_id, version, body, actor):
    if suite_id.startswith(('wb-','replay-')):raise ValueError('冻结执行快照不能作为可编辑套件')
    if suite_id not in {'agent-real','default-procurement','prompt-release-v2'} and not await EvaluationRepository(storage).get_suite(suite_id,version):
        raise ValueError('套件版本不存在')
    if suite_id == 'default-procurement':
        from agent.evaluation.rule_runner import load_default_inputs
        load_default_inputs(version)
    elif suite_id in {'agent-real', 'prompt-release-v2'} and version != 1:
        raise ValueError("该套件仅支持版本 1")
    data=body.model_dump(exclude={'revision'});data['source']=redact_question(data['source'])
    async with storage.cursor(transaction=True) as cur:
        if body.revision==0:
            await cur.execute('''INSERT IGNORE INTO evaluation_suite_governance VALUES(%s,%s,%s,1,%s,UTC_TIMESTAMP(6))''',(suite_id,version,json.dumps(data,ensure_ascii=False),actor))
        else:
            await cur.execute('''UPDATE evaluation_suite_governance SET metadata_json=%s,revision=revision+1,updated_by=%s,updated_at=UTC_TIMESTAMP(6)
              WHERE suite_id=%s AND version=%s AND revision=%s''',(json.dumps(data,ensure_ascii=False),actor,suite_id,version,body.revision))
        if cur.rowcount!=1:raise EvaluationConflictError('套件管理记录已更新，请刷新')
        await audit(cur,actor,'SUITE_GOVERNANCE',suite_id,{'version':version,'revision':body.revision+1,**data})
    return await governance(storage,suite_id,version)


def calibration_rows(reports):
    items=[]
    for report in reports:
        for case in report.get('cases',[]):
            judge=(case.get('result') or {}).get('advisoryReview') or {}
            review=report.get('reviews',{}).get(f"{case['scenarioId']}:{case.get('repetition',1)}",{})
            if judge.get('status')!='AVAILABLE' or review.get('verdict') not in {'ACCEPTABLE','NEEDS_WORK'}:continue
            rubric=judge.get('rubric',{})
            scores=[rubric.get(key) for key in ('groundedness','completeness','clarity')]
            if not all(type(v) is int and 1<=v<=5 for v in scores):continue
            acceptable=min(scores)>=3
            items.append({'runId':report['runId'],'scenarioId':case['scenarioId'],'repetition':case.get('repetition',1),
              'judgeAcceptable':acceptable,'humanVerdict':review['verdict'],'disagreement':acceptable!=(review['verdict']=='ACCEPTABLE'),
              'rubricVersion':judge.get('rubricVersion',judge.get('version','legacy')),'model':judge.get('model','unknown')})
    groups={}
    for item in items:
        key=(item['rubricVersion'],item['model']);g=groups.setdefault(key,{'rubricVersion':key[0],'model':key[1],'sampleCount':0,'disagreementCount':0})
        g['sampleCount']+=1;g['disagreementCount']+=int(item['disagreement'])
    return {'sampleCount':len(items),'disagreementCount':sum(i['disagreement'] for i in items),'items':items,'groups':list(groups.values()),
      'limitation':'仅对已人工复核样本；三个维度均≥3为参考可接受，排除待判断和评分不可用；不同标准/模型分组，不代表线上准确率，不改变门禁。'}
