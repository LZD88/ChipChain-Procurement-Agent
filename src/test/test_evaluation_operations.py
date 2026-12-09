import asyncio
import json
from datetime import datetime, timedelta, timezone
import pytest
from prometheus_client import REGISTRY
from test_prompt_repository_mysql import prompt_db
from agent.evaluation.operations import WorkerHeartbeat, queue_status
from agent.evaluation.workbench import Workbench, TaskRequest, ExperimentRequest, Variant, TaskKeyConflict
from agent.evaluation.repository import EvaluationRepository
from agent.prompt_releases.service import PromptReleaseService
from api_view.queue_metrics import QueueMetrics


@pytest.mark.asyncio
async def test_retry_wait_does_not_age_the_ready_queue_or_mix_sample_progress(prompt_db):
    workbench = Workbench(prompt_db)
    await workbench.prompts.initialize("alice")
    task = await workbench.create_task(
        TaskRequest(suiteId="default-procurement", executionMode="rule-contract"), "alice", idempotency_key="retry-progress",
    )
    repository = workbench.repository
    run_id = task["runId"]
    assert await repository.claim_next_run(worker_id="first-attempt") == run_id
    await repository.persist_execution(run_id, "first-attempt", case={"scenarioId": "analyst-compare", "status": "PASSED"})
    async with prompt_db.cursor() as cur:
        await cur.execute("""
            UPDATE evaluation_runs
            SET created_at=UTC_TIMESTAMP(6)-INTERVAL 1 HOUR, lease_expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND
            WHERE run_id=%s
            """, (run_id,))
    assert await repository.recover_expired_leases() == [run_id]

    waiting = (await queue_status(prompt_db))["modes"]["rule-contract"]
    assert waiting["waitingRetry"] == 1 and waiting["queued"] == 0
    await QueueMetrics(prompt_db).sample()
    assert REGISTRY.get_sample_value("agent_evaluation_queue_oldest_seconds") == 0
    report = await repository.get_report(run_id)
    assert report["waitingRetry"] and report["retryNotBefore"].utcoffset() == timedelta(0)
    assert report["progress"]["completed"] == 0 and report["cases"] == []
    assert report["previousAttempt"] == {"generation": 1, "completedSamples": 1, "leaseExpirations": 1}

    async with prompt_db.cursor() as cur:
        await cur.execute("UPDATE evaluation_runs SET retry_not_before=UTC_TIMESTAMP(6)-INTERVAL 10 SECOND WHERE run_id=%s",
                          (run_id,))
    ready = (await queue_status(prompt_db))["modes"]["rule-contract"]
    assert ready["waitingRetry"] == 0 and ready["queued"] == 1
    assert 10 <= ready["oldestWaitingSeconds"] < 60
    assert (await repository.get_report(run_id))["waitingRetry"] is False
    assert await repository.claim_next_run(worker_id="second-attempt") == run_id
    assert (await repository.get_report(run_id))["progress"]["completed"] == 0
    await repository.persist_execution(run_id, "second-attempt", case={"scenarioId": "analyst-compare", "status": "FAILED"})
    restarted = await repository.get_report(run_id)
    assert restarted["progress"]["completed"] == 1
    assert restarted["cases"][0]["status"] == "FAILED"
    assert restarted["previousAttempt"] == report["previousAttempt"]

@pytest.mark.asyncio
async def test_idle_busy_stale_restart_and_live_pulse(prompt_db):
    heartbeat=WorkerHeartbeat(prompt_db,interval=.02)
    await heartbeat.start()
    try:
        assert (await queue_status(prompt_db))["workers"][0]["online"]
        heartbeat.current_run="00000000-0000-0000-0000-000000000001"
        await asyncio.sleep(.06)
        assert (await queue_status(prompt_db))["workers"][0]["current_run_id"]==heartbeat.current_run
        heartbeat.task.cancel();await asyncio.gather(heartbeat.task,return_exceptions=True)
        async with prompt_db.cursor() as cur:
            await cur.execute("UPDATE evaluation_workers SET heartbeat_at=UTC_TIMESTAMP()-INTERVAL 46 SECOND")
        status=await queue_status(prompt_db)
        assert not status["workers"][0]["online"] and status["modes"]["experiment"]["availableWorkers"]==0
        await heartbeat.beat()
        assert (await queue_status(prompt_db))["modes"]["experiment"]["availableWorkers"]==1
    finally: await heartbeat.close()
    assert (await queue_status(prompt_db))["workers"]==[]

@pytest.mark.asyncio
async def test_creation_keys_atomic_pair_and_conflicts(prompt_db):
    await PromptReleaseService(prompt_db).initialize("alice")
    request=ExperimentRequest(task=TaskRequest(executionMode="experiment",scenarioIds=["light-chat"],repetitions=1),
        baseline=Variant(modelId="deepseek-flash"),candidate=Variant(modelId="deepseek-chat"))
    before,after=await asyncio.gather(*[Workbench(prompt_db).experiment(request,"alice",idempotency_key="same-experiment-key") for _ in range(2)])
    assert before==after
    again=await Workbench(prompt_db).experiment(request,"alice",idempotency_key="same-experiment-key")
    assert again==before
    async with prompt_db.cursor() as cur:
        await cur.execute("SELECT COUNT(*) AS n FROM evaluation_runs");assert (await cur.fetchone())["n"]==2
    changed=request.model_copy(update={"candidate":Variant(modelId="deepseek-flash",skillVariant="without-skills")})
    with pytest.raises(TaskKeyConflict): await Workbench(prompt_db).experiment(changed,"alice",idempotency_key="same-experiment-key")
    async with prompt_db.cursor() as cur:
        await cur.execute("UPDATE evaluation_task_keys SET expires_at=UTC_TIMESTAMP()-INTERVAL 1 SECOND")
    with pytest.raises(TaskKeyConflict,match="过期"): await Workbench(prompt_db).experiment(request,"alice",idempotency_key="same-experiment-key")

@pytest.mark.asyncio
async def test_queued_cancel_and_claim_fence_survive_heartbeat(prompt_db):
    await PromptReleaseService(prompt_db).initialize("alice")
    result=await Workbench(prompt_db).create_task(TaskRequest(suiteId="default-procurement",executionMode="rule-contract"),"alice",idempotency_key="single-task-key")
    duplicate=await Workbench(prompt_db).create_task(TaskRequest(suiteId="default-procurement",executionMode="rule-contract"),"alice",idempotency_key="single-task-key")
    assert result==duplicate
    repository=EvaluationRepository(prompt_db)
    status=await queue_status(prompt_db);assert status["modes"]["rule-contract"]["queued"]==1
    assert status["modes"]["rule-contract"]["availableWorkers"]==0
    assert await repository.request_cancel(result["runId"])
    assert (await repository.get_run(result["runId"]))["status"]=="CANCELLED"
    heartbeat=WorkerHeartbeat(prompt_db);await heartbeat.beat()
    assert not await repository.renew_lease(result["runId"],worker_id=heartbeat.instance_id)
    assert await repository.claim_next_run(worker_id="fresh-claim") is None
    await heartbeat.close()

@pytest.mark.asyncio
async def test_actual_worker_process_exit_restart_and_lease_fencing(prompt_db):
    import os,sys
    from dataclasses import replace
    from agent.evaluation.repository import EvaluationConflictError
    from agent.evaluation.worker import execute_run
    from agent.prompt_releases.gates import evaluate_pair
    from agent.prompt_releases.bundles import builtin_bundle
    wb=Workbench(prompt_db);await wb.prompts.initialize('alice')
    pair=await wb.experiment(ExperimentRequest(task=TaskRequest(scenarioIds=['light-chat'],repetitions=1),baseline=Variant(),candidate=Variant(skillVariant='without-skills')),'alice',idempotency_key='restart-pair')
    async with prompt_db.cursor() as cur:
        await cur.execute('SELECT DATABASE() name');database=(await cur.fetchone())['name']
    assert database.startswith('prompt_test_')
    settings=replace(prompt_db.settings,database=database)
    env={**os.environ,'MYSQL_DATABASE':database,'MYSQL_HOST':settings.host,'MYSQL_PORT':str(settings.port),'MYSQL_USER':settings.user,'MYSQL_PASSWORD':settings.password}
    code='''import asyncio,os,sys
from agent.mysql_storage import MySQLStorage,MySQLSettings
from agent.evaluation.operations import WorkerHeartbeat
from agent.evaluation.repository import EvaluationRepository
async def run():
 assert sys.argv[1].startswith('prompt_test_')
 settings=MySQLSettings(host=os.environ['MYSQL_HOST'],port=int(os.environ['MYSQL_PORT']),user=os.environ['MYSQL_USER'],password=os.environ['MYSQL_PASSWORD'],database=sys.argv[1])
 s=MySQLStorage(settings);await s.initialize();h=WorkerHeartbeat(s,interval=.1);await h.start()
 r=await EvaluationRepository(s).claim_next_run(worker_id="dead-process-claim")
 h.current_run=r;await h.beat();print("ready",flush=True)
 await asyncio.Event().wait()
asyncio.run(run())'''
    child=await asyncio.create_subprocess_exec(sys.executable,'-c',code,database,env=env,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(15):
            while True:
                line=await child.stdout.readline()
                assert line,'worker exited before claiming'
                if line.strip()==b'ready': break
        state=await queue_status(prompt_db);assert state['workers'][0]['online']
    finally:
        if child.returncode is None: child.terminate()
        await child.wait()
    async with prompt_db.cursor() as cur:
        await cur.execute('UPDATE evaluation_workers SET heartbeat_at=UTC_TIMESTAMP()-INTERVAL 46 SECOND')
        await cur.execute("UPDATE evaluation_runs SET lease_expires_at=UTC_TIMESTAMP()-INTERVAL 1 SECOND WHERE lease_owner='dead-process-claim'")
    assert not (await queue_status(prompt_db))['workers'][0]['online']
    recovered_at = datetime.now(timezone.utc).replace(tzinfo=None)
    recovered = await wb.repository.recover_expired_leases(now=recovered_at)
    assert len(recovered) == 1
    restarted=WorkerHeartbeat(prompt_db);await restarted.start()
    try:
        claim = await wb.repository.claim_next_run(
            worker_id='new-process-claim', now=recovered_at + timedelta(seconds=30),
        )
        assert claim == recovered[0]
        with pytest.raises(EvaluationConflictError):await wb.repository.persist_candidate(claim,'dead-process-claim',status='COMPLETED')
        # A live heartbeat does not make a research run eligible for release.
        run=await wb.repository.get_report(claim)
        assert not evaluate_pair(run,run,builtin_bundle(),builtin_bundle(),run['manifest']['deploymentFingerprint'])['passed']
    finally:await restarted.close()
