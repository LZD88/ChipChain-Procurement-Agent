"""All synthetic evidence lives in prompt_test_* databases, never business data."""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_prompt_repository_mysql import prompt_db
from test_evaluation_manifest import manifest
from agent.evaluation.execution_schema import ensure_execution_generations, require_execution_schema
from agent.evaluation.repository import EvaluationConflictError, EvaluationRepository
from agent.evaluation.schemas import EvaluationSuite, publish_suite
from agent.evaluation.execution_control import controlled_execution

MODES = ('rule-contract', 'workflow-safety', 'prompt-candidate', 'experiment')


async def queued(storage, mode, *, count=1):
    repo = EvaluationRepository(storage)
    suite = EvaluationSuite.model_validate({
        'suiteId':'test-'+uuid4().hex[:12], 'title':'Isolated ownership', 'owner':'alice',
        'fixtureVersion':'fixture-v1', 'scenarios':[
            {'id':'case-'+str(i), 'title':'Test', 'executionMode':mode, 'fixture':{}, 'repetitions':3 if mode=='prompt-candidate' else 1,
             'assertions':[{'type':'response_nonempty','expected':True}]} for i in range(count)]})
    await repo.publish(publish_suite(suite, version=1))
    run_id = str(uuid4())
    fields = {} if mode=='rule-contract' else {'modelId':'fake','providerId':'fake','modelConfigFingerprint':'f'*64}
    if mode in {'prompt-candidate','experiment'}:
        fields.update(promptVersion='builtin-v1',deploymentFingerprint='f'*64)
    if mode=='prompt-candidate': fields['repetitionCount']=3
    await repo.create_run(run_id=run_id, suite_id=suite.suiteId, suite_version=1,
        requested_by='alice', execution_mode=mode,
        manifest=manifest(suiteId=suite.suiteId, executionMode=mode, **fields))
    return repo, run_id


def case(index=0, **updates):
    return {'scenarioId':'case-'+str(index), 'repetition':1, 'status':'PASSED', 'result':{'value':'first'},
            'assertions':[{'type':'response_nonempty','expected':True,'actual':True,'status':'PASSED'}], **updates}


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',MODES)
async def test_every_mode_rejects_expired_replaced_and_terminal_writers(prompt_db, mode):
    repo, run = await queued(prompt_db, mode)
    assert await repo.claim_next_run(worker_id='old') == run
    await repo.persist_execution(run,'old',case=case())
    async with prompt_db.cursor() as cur:
        await cur.execute("UPDATE evaluation_runs SET lease_expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE run_id=%s",(run,))
    with pytest.raises(EvaluationConflictError):
        await repo.persist_execution(run,'old',case=case(result={'value':'expired'}))
    recovered_at = datetime.now(timezone.utc).replace(tzinfo=None)
    assert await repo.recover_expired_leases(now=recovered_at) == [run]
    assert await repo.claim_next_run(worker_id='new', now=recovered_at + timedelta(seconds=30)) == run
    from agent.evaluation.worker import execute_run
    assert not await execute_run(repo,run,claim_token='old',environment={})
    assert not await execute_run(repo,run,environment={})
    assert (await repo.get_report(run))['cases']==[]
    with pytest.raises(EvaluationConflictError):
        await repo.persist_execution(run,'old',status='FAILED')
    for repetition in range(1,4 if mode=='prompt-candidate' else 2):
        await repo.persist_execution(run,'new',case=case(repetition=repetition,result={'value':'new'}))
    await repo.persist_execution(run,'new',status='COMPLETED',report={'verified':'current-generation'})
    frozen = await repo.get_report(run)
    assert frozen['executionGeneration']==2
    assert frozen['cases'][0]['result']=={'value':'new'}
    for token in ('old','new'):
        with pytest.raises(EvaluationConflictError):
            await repo.persist_execution(run,token,case=case(result={'value':'late'}))
        with pytest.raises(EvaluationConflictError):
            await repo.finish_run(run,claim_token=token,status='COMPLETED')
    assert await repo.get_report(run)==frozen
    async with prompt_db.cursor() as cur:
        await cur.execute("SELECT COUNT(*) AS n FROM evaluation_audit_events WHERE resource_id=%s AND action IN ('EXECUTION_CLAIM','EXECUTION_RECOVER')",(run,))
        assert (await cur.fetchone())['n']==3


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',MODES)
async def test_cancel_precedes_case_and_terminal_completion(prompt_db, mode):
    repo,run = await queued(prompt_db,mode)
    await repo.claim_next_run(worker_id='owner')
    assert await repo.request_cancel(run)
    assert not await repo.persist_execution(run,'owner',case=case(),status='COMPLETED')
    report = await repo.get_report(run)
    assert report['status']=='CANCELLED' and not report['cases']
    with pytest.raises(EvaluationConflictError):
        await repo.write_case(run_id=run,scenario_id='case-0',status='PASSED',input_data={})
    with pytest.raises(EvaluationConflictError):
        await repo.write_assertion(run_id=run,index=0)
    with pytest.raises(EvaluationConflictError):
        await repo.finish_run(run,status='COMPLETED')


@pytest.mark.asyncio
async def test_one_generation_requires_cases_and_all_original_assertions(prompt_db):
    repo,run = await queued(prompt_db,'rule-contract',count=2)
    await repo.claim_next_run(worker_id='first')
    await repo.persist_execution(run,'first',case=case(0))
    async with prompt_db.cursor() as cur:
        await cur.execute("UPDATE evaluation_runs SET lease_expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE run_id=%s",(run,))
    recovered_at = datetime.now(timezone.utc).replace(tzinfo=None)
    assert await repo.recover_expired_leases(now=recovered_at) == [run]
    assert await repo.claim_next_run(worker_id='second', now=recovered_at + timedelta(seconds=30)) == run
    await repo.persist_execution(run,'second',case=case(1))
    with pytest.raises(EvaluationConflictError,match='incomplete cases'):
        await repo.persist_execution(run,'second',status='COMPLETED')
    await repo.persist_execution(run,'second',case=case(0,assertions=[]))
    with pytest.raises(EvaluationConflictError,match='incomplete assertions'):
        await repo.persist_execution(run,'second',status='COMPLETED')
    # Case+assertions are one transaction: invalid assertion cannot leave a changed case.
    bad=case(1,result={'value':'must-rollback'},assertions=[{'type':'response_nonempty','status':None,'expected':True}])
    with pytest.raises(Exception):
        await repo.persist_execution(run,'second',case=bad)
    assert next(c for c in (await repo.get_report(run))['cases'] if c['scenarioId']=='case-1')['result']=={'value':'first'}
    await repo.persist_execution(run,'second',case=case(0))
    assert await repo.persist_execution(run,'second',status='COMPLETED')


@pytest.mark.asyncio
async def test_additive_migration_is_repeatable_and_preserves_generation_zero(prompt_db):
    repo,run=await queued(prompt_db,'rule-contract')
    async with prompt_db.cursor() as cur:
        await cur.execute("UPDATE evaluation_runs SET status='COMPLETED',finished_at=UTC_TIMESTAMP(6),result_json='{}' WHERE run_id=%s",(run,))
        await cur.execute("INSERT INTO evaluation_cases(run_id,scenario_id,repetition,status,input_json,output_json,created_at) VALUES(%s,'case-0',1,'PASSED','{}','{}',UTC_TIMESTAMP(6))",(run,))
    before=await repo.get_report(run)
    assert 'executionGeneration' not in before
    async with prompt_db.cursor() as cur:
        # Simulate the previous schema in this disposable database only.
        await cur.execute('ALTER TABLE evaluation_runs DROP COLUMN retry_not_before')
        with pytest.raises(RuntimeError, match='schema upgrade required'):
            await require_execution_schema(cur)
        for table in ('evaluation_assertion_results','evaluation_cases','evaluation_runs'):
            await cur.execute(f'ALTER TABLE {table} DROP COLUMN execution_generation')
        await ensure_execution_generations(cur)
        await ensure_execution_generations(cur)
        await require_execution_schema(cur)
    assert await repo.get_report(run)==before
    assert await repo.claim_next_run(worker_id='after-migration') is None


@pytest.mark.asyncio
async def test_control_renews_short_lease_during_long_work_and_fences_old_claim(prompt_db):
    repo,run=await queued(prompt_db,'workflow-safety')
    await repo.claim_next_run(worker_id='alive',lease_seconds=5)
    observed=[]
    async def work():
        for _ in range(3):
            await asyncio.sleep(2)
            assert run not in await EvaluationRepository(prompt_db).recover_expired_leases()
            observed.append(1)
        await repo.persist_execution(run,'alive',case=case())
        return await repo.persist_execution(run,'alive',status='COMPLETED')
    assert await controlled_execution(repo,await repo.get_run(run),work,lease_seconds=5)
    assert len(observed)==3


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',('cancel','renew-error'))
async def test_control_stops_running_work_on_cancel_or_renew_failure(prompt_db,failure):
    repo,run=await queued(prompt_db,'workflow-safety')
    await repo.claim_next_run(worker_id='owner',lease_seconds=5)
    stopped=asyncio.Event()
    original=repo.renew_lease
    calls=0
    async def renew(*args,**kwargs):
        nonlocal calls
        calls+=1
        if calls>1 and failure=='renew-error': raise OSError('isolated injected failure')
        return await original(*args,**kwargs)
    repo.renew_lease=renew
    async def work():
        try:
            if failure=='cancel': await repo.request_cancel(run)
            await asyncio.sleep(30)
            pytest.fail('runner was not cancelled')
        finally: stopped.set()
    assert not await asyncio.wait_for(controlled_execution(repo,await repo.get_run(run),work,lease_seconds=5),timeout=5)
    assert stopped.is_set()
    assert (await repo.get_report(run))['status']=='CANCELLED'
