"""Exercise separate API and worker processes without sending anything to a model."""
import asyncio
import json
import os
from pathlib import Path
from contextlib import asynccontextmanager, AsyncExitStack
import secrets
import sys
from uuid import uuid4

import httpx
import pytest

from agent.prompt_releases.repository import PromptRepository
from isolated_chat import QUESTION, agent_env, isolated_chat, ready
from isolated_erp import child, loopback_port, database
from agent.evaluation.database_init import initialize
from agent.evaluation.grants import grant
from agent.mysql_storage import MySQLSettings


def second_instance():
    if not os.getenv("ISOLATED_SECOND_PORT"):
        pytest.skip("requires a second disposable loopback MySQL instance")
    return MySQLSettings(host="127.0.0.1", port=int(os.environ["ISOLATED_SECOND_PORT"]),
                         user=os.environ["ISOLATED_SECOND_USER"], password=os.environ["ISOLATED_SECOND_PASSWORD"])


@asynccontextmanager
async def limited(db, role):
    user, pwd = "it_" + uuid4().hex[:16], secrets.token_urlsafe(22)
    # MySQL service containers see the runner's bridge address on a loopback port.
    host = os.getenv("ISOLATED_DB_ACCOUNT_HOST", "localhost")
    await grant(db, role, user=user, host=host, password=pwd)
    try:
        yield user, pwd
    finally:
        async with db.cursor() as cur:
            await cur.execute("DROP USER %s@%s", (user, host))


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("CHIP_QUOTE_ERP_JAR"), reason="requires isolated MySQL and a paired ERP")
async def test_offline_api_shares_session_but_not_lifecycle_or_queue_execution():
    async with database(second_instance()) as offline, isolated_chat(
            Path(os.environ["CHIP_QUOTE_ERP_JAR"])) as (url, db, erp, counts), AsyncExitStack() as roles:
        await initialize(offline)
        async with db.cursor() as cur:
            await cur.execute("SHOW TABLES LIKE 'evaluation_runs'")
            assert not await cur.fetchone()
        env = agent_env(db.settings)
        port = loopback_port()
        origin = f"http://127.0.0.1:{port}"
        command = [sys.executable, "-m", "uvicorn", "api_view.evaluation_main:app",
                   "--host", "127.0.0.1", "--port", str(port)]
        source_user, source_pw = await roles.enter_async_context(limited(db, "source"))
        api_user, api_pw = await roles.enter_async_context(limited(offline, "api"))
        worker_user, worker_pw = await roles.enter_async_context(limited(offline, "worker"))
        env.pop("MYSQL_PASSWORD")
        env.pop("MYSQL_USER")
        env.update(EVALUATION_API_POOL_SIZE="2", EVALUATION_DB_HOST=offline.settings.host,
                   EVALUATION_DB_PORT=str(offline.settings.port), EVALUATION_DB_NAME=offline.settings.database,
                   EVALUATION_API_DB_USER=api_user, EVALUATION_API_DB_PASSWORD=api_pw,
                   EVALUATION_SOURCE_USER=source_user, EVALUATION_SOURCE_PASSWORD=source_pw)
        async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=30,
                                     headers={"X-Requested-With": "DeepAgent"}) as client:
            register = await client.post("/api/auth/register", json={
                "username": "reviewer", "password": secrets.token_urlsafe(24),
            })
            register.raise_for_status()
            await PromptRepository(db).initialize("reviewer")
            assert (await client.get("/api/evaluations/queue")).status_code == 404
            assert (await client.get("/api/feedback")).status_code == 200
            async with child(command, env, name="Evaluation") as api:
                await ready(api, origin + "/health", {200})
                queue = origin + "/api/evaluations/queue"
                assert (await client.get(queue, headers={"Cookie": ""})).status_code == 401
                assert (await client.get(queue)).status_code == 403
                assert (await client.get(origin + "/api/feedback")).status_code == 404
                assert (await client.post(origin + "/api/chat/stream", json={})).status_code == 404
                await db.grant_capability("reviewer", "evaluation:view", granted_by="reviewer")
                assert (await client.get(queue)).json()["modes"]["rule-contract"]["queued"] == 0
                endpoint = origin + "/api/evaluations/tasks"
                task = {"suiteId": "default-procurement", "executionMode": "rule-contract",
                        "scenarioIds": ["successful-recommendation"]}
                assert (await client.post(endpoint, json=task)).status_code == 403
                await db.grant_capability("reviewer", "evaluation:maintain", granted_by="reviewer")
                assert (await client.post(endpoint, json=task, headers={"X-Requested-With": ""})).status_code == 403
                ids = []
                for _ in range(2):
                    reply = await client.post(endpoint, json=task, headers={"Idempotency-Key": "once-only"})
                    assert reply.status_code == 202, reply.text[:180]
                    ids.append(reply.json()["runId"])
                assert ids[0] == ids[1]
                assert (await client.get(queue)).json()["modes"]["rule-contract"]["queued"] == 1

            # The work survives an API process exit. Chat must stay usable even without this API.
            assert (await client.get("/health")).status_code == 200
            answer = await client.post("/api/chat/stream", json={"message": QUESTION, "request_id": str(uuid4())})
            frames = [json.loads(line[5:]) for line in answer.text.splitlines() if line.startswith("data:")]
            assert frames[-1]["type"] == "done" and "DEC-" in frames[-1]["content"]
            assert counts == {"checks": 1, "unexpected": 0}

            worker_env = dict(env, EVALUATION_DB_USER=worker_user,
                              EVALUATION_DB_PASSWORD=worker_pw, EVALUATION_WORKER_ONCE="true")
            async with child([sys.executable, "-m", "agent.evaluation.worker"], worker_env, name="Worker") as worker:
                assert await asyncio.wait_for(worker.wait(), 30) == 0
            async with child(command, env, name="Evaluation") as api:
                await ready(api, origin + "/health", {200})
                report = await client.get(origin + "/api/evaluations/runs/" + ids[0])
                assert report.status_code == 200 and report.headers["Cache-Control"] == "no-store"
                assert report.json()["cases"][0]["status"] == "PASSED"


@pytest.mark.asyncio
async def test_inbox_prioritizes_owner_and_drains_backlog_without_losing_reviews():
    from agent.evaluation.online_failures import inbox_backlog, online_failure_page, reject_online_draft
    from agent.evaluation.storage import bind_evaluation
    from agent.mysql_storage import ONLINE_DDL_ONLY
    from api_view.queue_metrics import INBOX_OLDEST, INBOX_PENDING, QueueMetrics

    async with database(MySQLSettings.from_env()) as live, database(second_instance()) as offline:
        await initialize(offline)
        async with live.cursor(transaction=True) as cur:
            for table in ("app_users", "online_failure_inbox"):
                await cur.execute(ONLINE_DDL_ONLY[table])
            await cur.execute("INSERT INTO app_users VALUES ('alice','x',NOW()),('bob','x',NOW())")
            insert = """INSERT INTO online_failure_inbox
                        VALUES (%s,%s,'thread','{"question":"quote"}',UTC_TIMESTAMP(6)-INTERVAL %s SECOND)"""
            await cur.executemany(insert, [(str(uuid4()), "alice", 600) for _ in range(1201)])
            request_id = str(uuid4())
            await cur.execute(insert, (request_id, "bob", 1))
        async with bind_evaluation(live, offline.settings, 2) as db:
            page = await online_failure_page(db, "bob", pending=True)
            assert [item["request_id"] for item in page["items"]] == [request_id]
            await reject_online_draft(db, request_id, "bob")
            # Re-create a lost acknowledgement after a reviewer has already rejected the draft.
            async with live.cursor(transaction=True) as cur:
                await cur.execute(insert, (request_id, "bob", 1))
            sampler = QueueMetrics(db)
            await sampler.sync_inbox()
            assert INBOX_PENDING._value.get() == 2 and INBOX_OLDEST._value.get() >= 600
            await sampler.sync_inbox()
            assert await inbox_backlog(db) == (0, 0)
            assert (await online_failure_page(db, "bob", pending=True))["total"] == 0
            assert (await online_failure_page(db, "bob"))["total"] == 1
            assert (await online_failure_page(db, "alice"))["total"] == 1201


@pytest.mark.asyncio
async def test_migration_keeps_queued_work_and_separates_source_access():
    from agent.evaluation.storage import bind_evaluation
    from agent.evaluation.workbench import Workbench, TaskRequest
    from agent.evaluation.online_failures import record_online_failure, online_failure_page
    from agent.mysql_storage import APPLICATION_DDL, ONLINE_DDL_ONLY
    from agent.prompt_releases.service import PromptReleaseService
    from agent.evaluation.quality_loop import FeedbackRequest, FeedbackReview, FeedbackImport
    from agent.evaluation.quality_loop import submit_feedback, review_feedback, import_feedback
    from agent.evaluation.repository import EvaluationRepository
    from test_quality_loop import source

    async with database(second_instance()) as target, database(MySQLSettings.from_env()) as live:
        async with live.cursor() as cur:
            for statement in APPLICATION_DDL.values():
                await cur.execute(statement)
            await cur.execute("INSERT INTO app_users VALUES ('alice','test',UTC_TIMESTAMP(6))")
        prompts = PromptReleaseService(live)
        state = await prompts.initialize("alice")
        queued = await Workbench(live).create_task(TaskRequest(
            suiteId="default-procurement", executionMode="rule-contract",
            scenarioIds=["successful-recommendation"]), "alice", idempotency_key="before-copy")
        with pytest.raises(ValueError):
            await initialize(live, source=live)
        copied = await initialize(target, source=live)
        assert copied["evaluation_runs"] == 1 and await initialize(target, source=live) == copied
        async with target.cursor() as cur:
            await cur.execute("SHOW TABLES LIKE 'auth_sessions'")
            assert await cur.fetchone() is None
        async with live.cursor() as cur:
            for table in ("online_failure_inbox", "feedback_audit_events"):
                await cur.execute(ONLINE_DDL_ONLY[table])
        live.online_only = True
        async with bind_evaluation(live, target.settings, 3) as db:
            assert (await EvaluationRepository(db).get_run(queued["runId"]))["status"] == "QUEUED"
            current = await prompts.get_version(state["stable"])
            roles = dict(current.roles)
            roles["main"] += "\n请注意交期。"
            candidate = await prompts.create_version(roles, "alice", "test")
            pair = await prompts.pair(candidate.version, "alice")
            assert pair == await prompts.pair(candidate.version, "alice")
            assert await EvaluationRepository(live).get_run(pair["stableRunId"]) is None
            request = await source(live)
            feedback = await submit_feedback(live, FeedbackRequest(
                requestId=request, category="incorrect", question="价格？", answer="10"), "alice")
            key = feedback["feedbackId"]
            await review_feedback(live, key, FeedbackReview(revision=1, state="APPROVED", note="已核对"), "alice")
            from agent.evaluation.workbench import real_suite
            body = FeedbackImport(scenarioId=real_suite("alice").scenarios[0].id, title="比价")
            imported = await import_feedback(live, key, body, "alice")
            assert await import_feedback(live, key, body, "alice") == imported
            await record_online_failure(live, request_id=request, owner="alice", thread_id="f",
                                        question="交期？", route="standard_quote", prompt_version=current.version)
            assert (await online_failure_page(db, "alice"))["total"] == 1
            assert (await online_failure_page(db, "other"))["total"] == 0

            # A worker must be able to read back its own claimed generation before freezing results.
            from agent.evaluation.worker import WorkerSettings, create_worker_storage
            async with limited(target, "worker") as (user, password):
                settings = WorkerSettings(host=target.settings.host, port=target.settings.port,
                                          database=target.settings.database, user=user, password=password)
                worker = await create_worker_storage(settings)
                try:
                    repository = EvaluationRepository(worker)
                    run_id = await repository.claim_next_run(worker_id="readback-test")
                    report = await repository.get_report(run_id)
                    assert report["status"] == "RUNNING" and report["executionGeneration"] == 1
                finally:
                    await worker.close()
