import asyncio
import json
import re
from datetime import timedelta
from uuid import uuid4

import aiomysql
import pytest

from agent.evaluation.repository import EvaluationConflictError, EvaluationRepository
from agent.mysql_storage import APPLICATION_DDL, MySQLSettings, MySQLStorage
from test_evaluation_manifest import manifest


@pytest.mark.asyncio
async def test_workers_skip_backoff_and_stop_recovering_after_three_expirations():
    base = MySQLSettings.from_env()
    database = "agent_queue_test_" + uuid4().hex[:12]
    assert re.fullmatch(r"agent_queue_test_[0-9a-f]{12}", database)
    admin = await aiomysql.connect(**base.connection_options())
    pool = None
    try:
        async with admin.cursor() as cur:
            await cur.execute(f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
        pool = await aiomysql.create_pool(**base.connection_options(), db=database, minsize=2, maxsize=4)
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                for ddl in APPLICATION_DDL.values():
                    await cur.execute(ddl)
                await cur.execute("INSERT INTO app_users VALUES ('alice','test',UTC_TIMESTAMP(6))")
                await cur.execute(
                    "INSERT INTO evaluation_suite_versions VALUES "
                    "('suite',1,'alice','suite',%s,'{}',UTC_TIMESTAMP(6))", ("f" * 64,),
                )
                await cur.execute("SELECT UTC_TIMESTAMP(6)")
                started = (await cur.fetchone())[0]
                for index in (1, 2):
                    await cur.execute(
                        "INSERT INTO evaluation_runs "
                        "(run_id,suite_id,suite_version,requested_by,execution_mode,status,manifest_json,created_at) "
                        "VALUES (%s,'suite',1,'alice','rule-contract','QUEUED',%s,%s)",
                        (f"00000000-0000-0000-0000-00000000000{index}",
                         json.dumps(manifest(), default=str), started),
                    )
        storage = MySQLStorage(base); storage.pool = pool
        first = EvaluationRepository(storage)
        second = EvaluationRepository(storage)
        crashed, healthy = await asyncio.gather(
            first.claim_next_run(worker_id="worker-a", lease_seconds=5, now=started),
            second.claim_next_run(worker_id="worker-b", lease_seconds=3600, now=started),
        )
        assert crashed and healthy and crashed != healthy
        assert await first.claim_next_run(worker_id="worker-a", now=started) is None

        first_recovery = started + timedelta(seconds=6)
        assert await second.recover_expired_leases(now=first_recovery) == [crashed]
        row = await second.get_run(crashed)
        assert row["status"] == "QUEUED"
        assert row["result"] == {
            "incomplete": True, "reason": "worker_lease_expired", "leaseExpirations": 1,
        }

        next_run = str(uuid4())
        await first.create_run(
            run_id=next_run, suite_id="suite", suite_version=1, requested_by="alice",
            execution_mode="rule-contract", manifest=manifest(), now=first_recovery,
        )
        assert await second.claim_next_run(
            worker_id="worker-c", lease_seconds=3600, now=first_recovery,
        ) == next_run

        first_retry = first_recovery + timedelta(seconds=30)
        assert await first.claim_next_run(
            worker_id="worker-d", now=first_retry - timedelta(microseconds=1),
        ) is None
        assert await first.claim_next_run(
            worker_id="worker-d", lease_seconds=5, now=first_retry,
        ) == crashed
        with pytest.raises(EvaluationConflictError):
            await second.persist_execution(crashed, "worker-a", status="FAILED")

        second_recovery = first_retry + timedelta(seconds=6)
        assert await second.recover_expired_leases(now=second_recovery) == [crashed]
        second_retry = second_recovery + timedelta(seconds=60)
        assert await first.claim_next_run(
            worker_id="worker-e", now=second_retry - timedelta(microseconds=1),
        ) is None
        assert await first.claim_next_run(
            worker_id="worker-e", lease_seconds=5, now=second_retry,
        ) == crashed

        last_recovery = second_retry + timedelta(seconds=6)
        assert await second.recover_expired_leases(now=last_recovery) == [crashed]
        row = await second.get_run(crashed)
        assert row["status"] == "FAILED"
        assert row["finished_at"] == last_recovery
        assert row["result"] == {
            "incomplete": True, "reason": "worker_lease_retry_exhausted", "leaseExpirations": 3,
        }

        assert await second.request_cancel(healthy, now=last_recovery)
        assert await second.cancellation_requested(healthy, worker_id="worker-b")
        assert not await second.renew_lease(healthy, worker_id="worker-b", now=last_recovery)
        cancellation_recovery = started + timedelta(seconds=3601)
        assert await second.recover_expired_leases(now=cancellation_recovery) == [healthy]
        assert (await second.get_run(healthy))["status"] == "CANCELLED"
        assert await second.claim_next_run(worker_id="worker-f", now=cancellation_recovery) is None
    finally:
        if pool is not None:
            pool.close(); await pool.wait_closed()
        async with admin.cursor() as cur:
            await cur.execute(f"DROP DATABASE IF EXISTS `{database}`")
        admin.close(); await admin.ensure_closed()
