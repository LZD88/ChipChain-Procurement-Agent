"""Queue operations do not own or renew execution claims."""
import asyncio
from contextlib import suppress
import json
from uuid import uuid4

MODES = ("rule-contract","workflow-safety","prompt-candidate","experiment")
DDL = {
"evaluation_workers": """CREATE TABLE IF NOT EXISTS evaluation_workers (
 instance_id CHAR(32) PRIMARY KEY, modes_json JSON NOT NULL, current_run_id CHAR(36) NULL,
 heartbeat_at DATETIME(6) NOT NULL, INDEX ix_worker_heartbeat(heartbeat_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
"evaluation_task_keys": """CREATE TABLE IF NOT EXISTS evaluation_task_keys (
 actor VARCHAR(32) NOT NULL, operation VARCHAR(32) NOT NULL, idempotency_key VARCHAR(128) NOT NULL,
 body_hash CHAR(64) NOT NULL, result_json JSON NULL, expires_at DATETIME(6) NOT NULL,
 PRIMARY KEY(actor,operation,idempotency_key), INDEX ix_task_key_expiry(expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"""
}


class WorkerHeartbeat:
    def __init__(self, storage, *, interval=10):
        self.storage, self.interval = storage, interval
        self.instance_id = uuid4().hex
        self.current_run = None
        self.task = None

    async def beat(self):
        async with self.storage.cursor() as cur:
            await cur.execute("INSERT INTO evaluation_workers(instance_id,modes_json,current_run_id,heartbeat_at) VALUES(%s,%s,%s,UTC_TIMESTAMP(6)) ON DUPLICATE KEY UPDATE current_run_id=VALUES(current_run_id),heartbeat_at=UTC_TIMESTAMP(6)",
                              (self.instance_id,json.dumps(MODES),self.current_run))
            await cur.execute("DELETE FROM evaluation_workers WHERE heartbeat_at<UTC_TIMESTAMP(6)-INTERVAL 1 DAY LIMIT 100")

    async def start(self):
        await self.beat()
        self.task = asyncio.create_task(self._run())

    async def _run(self):
        while True:
            await asyncio.sleep(self.interval)
            try: await self.beat()
            except Exception: pass  # A stale heartbeat is itself an observable failure.

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
        with suppress(Exception):
            async with self.storage.cursor() as cur:
                await cur.execute("DELETE FROM evaluation_workers WHERE instance_id=%s",(self.instance_id,))


async def queue_status(storage):
    async with storage.cursor() as cur:
        await cur.execute("SELECT instance_id,modes_json,current_run_id,heartbeat_at,TIMESTAMPDIFF(SECOND,heartbeat_at,UTC_TIMESTAMP(6)) AS ageSeconds FROM evaluation_workers ORDER BY heartbeat_at DESC LIMIT 100")
        workers = list(await cur.fetchall())
        await cur.execute("""
            SELECT execution_mode,
                   SUM(status='QUEUED' AND (retry_not_before IS NULL OR retry_not_before<=UTC_TIMESTAMP(6))) AS queued,
                   SUM(status='QUEUED' AND COALESCE(retry_not_before>UTC_TIMESTAMP(6),FALSE)) AS waitingRetry,
                   SUM(status='RUNNING') AS running,
                   MAX(CASE WHEN status='QUEUED' AND (retry_not_before IS NULL OR retry_not_before<=UTC_TIMESTAMP(6))
                       THEN TIMESTAMPDIFF(SECOND, COALESCE(retry_not_before,created_at),UTC_TIMESTAMP(6))
                       ELSE 0 END) AS oldestSeconds
            FROM evaluation_runs
            WHERE status='RUNNING' OR (status='QUEUED' AND cancel_requested_at IS NULL)
            GROUP BY execution_mode
            """)
        counts = {row["execution_mode"]: row for row in await cur.fetchall()}
        await cur.execute("SELECT UTC_TIMESTAMP(6) AS generatedAt")
        generated = (await cur.fetchone())["generatedAt"]
    for worker in workers:
        modes = worker.pop("modes_json")
        worker["modes"] = json.loads(modes) if isinstance(modes,str) else modes
        worker["online"] = 0 <= worker["ageSeconds"] <= 45
    modes = {}
    for mode in MODES:
        state = counts.get(mode, {})
        modes[mode] = {"queued":int(state.get("queued",0)), "waitingRetry":int(state.get("waitingRetry",0)),
            "oldestWaitingSeconds":max(0,state.get("oldestSeconds",0)), "running":int(state.get("running",0)),
            "availableWorkers":sum(w["online"] and mode in w["modes"] for w in workers)}
    return {"workers":workers,"modes":modes,"generatedAt":generated,"staleAfterSeconds":45}
