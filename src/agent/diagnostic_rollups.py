"""Durable counters updated before the bounded detail store evicts any rows."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json

from agent.usage_budgets import TOTALS_DDL, add_daily_usage

DDL = {
    "agent_daily_usage": TOTALS_DDL,
    "agent_latency_minutes": """CREATE TABLE IF NOT EXISTS agent_latency_minutes (
        bucket_at DATETIME NOT NULL, owner_user_id VARCHAR(32) NOT NULL, route VARCHAR(24) NOT NULL,
        latency_ms BIGINT UNSIGNED NOT NULL, samples BIGINT UNSIGNED NOT NULL,
        PRIMARY KEY(owner_user_id,bucket_at,route,latency_ms), INDEX(bucket_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    "agent_diagnostic_receipts": """CREATE TABLE IF NOT EXISTS agent_diagnostic_receipts (
        request_id CHAR(36) PRIMARY KEY, created_at DATETIME(6) NOT NULL,
        owner_user_id VARCHAR(32) NOT NULL, completed BOOLEAN NOT NULL,
        INDEX(owner_user_id,created_at), INDEX(created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
}


async def aggregate(cur, entries):
    await add_daily_usage(cur, entries)
    # Store frequencies, never percentiles of percentiles or request content.
    # A request at exactly 10:01:00 belongs to (10:00, 10:01], as in the detail API.
    counts = Counter(((e["created_at"] - timedelta(microseconds=1)).replace(second=0, microsecond=0),
                      e["owner"], e["route"],
                      max(0, round(e["durationSeconds"] * 1000)))
                     for e in entries if e["outcome"] in ("success", "failure"))
    if counts:
        await cur.executemany("""INSERT INTO agent_latency_minutes
            (bucket_at,owner_user_id,route,latency_ms,samples) VALUES (%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE samples=samples+VALUES(samples)""",
            [(*key, n) for key,n in counts.items()])


async def record(cur, summary, completed_at):
    stamp = completed_at or datetime.now(timezone.utc).replace(tzinfo=None)
    await cur.execute("""INSERT IGNORE INTO agent_diagnostic_receipts
                         (request_id,created_at,owner_user_id,completed) VALUES (%s,%s,%s,%s)""",
                      (summary["requestId"], stamp, summary["owner"], summary["outcome"] in ("success", "failure")))
    if cur.rowcount:
        await aggregate(cur, [{**summary, "created_at": stamp}])


async def lock_counters(cur):
    # Acquire the exclusive lock immediately, including on an existing row.
    await cur.execute("""INSERT INTO agent_diagnostic_maintenance(id) VALUES(1)
                         ON DUPLICATE KEY UPDATE id=id""")


async def backfill(storage):
    """At startup copy only uncounted records, in bounded restartable transactions."""
    last_time, last_id = datetime.min.replace(year=1000), ""
    while True:
        async with storage.cursor(transaction=True) as cur:
            await lock_counters(cur)
            await cur.execute("""SELECT d.request_id,d.owner_user_id,d.created_at,d.route,d.outcome,d.duration_seconds,
                d.summary_json->>'$.taskType' AS task, JSON_EXTRACT(d.summary_json,'$.usage') AS usage_json
                FROM agent_request_diagnostics d
                LEFT JOIN agent_diagnostic_receipts r ON r.request_id=d.request_id
                WHERE r.request_id IS NULL AND d.created_at >= UTC_TIMESTAMP(6)-INTERVAL 7 DAY
                  AND (d.created_at > %s OR (d.created_at = %s AND d.request_id > %s))
                ORDER BY d.created_at,d.request_id LIMIT 500""", (last_time, last_time, last_id))
            rows = await cur.fetchall()
            if not rows:
                return
            entries = []
            for row in rows:
                usage = row["usage_json"]
                entries.append(dict(owner=row["owner_user_id"], created_at=row["created_at"],
                                    route=row["route"], outcome=row["outcome"], durationSeconds=row["duration_seconds"],
                                    taskType=row["task"], usage=json.loads(usage) if isinstance(usage, (str, bytes)) else usage))
            await cur.executemany("""INSERT INTO agent_diagnostic_receipts
                (request_id,created_at,owner_user_id,completed) VALUES (%s,%s,%s,%s)""",
                [(r["request_id"], r["created_at"], r["owner_user_id"], r["outcome"] in ("success","failure"))
                 for r in rows])
            last_time, last_id = rows[-1]["created_at"], rows[-1]["request_id"]
            await aggregate(cur, entries)
            if len(rows) < 500:
                return


async def prune(cur):
    await cur.execute("DELETE FROM agent_latency_minutes WHERE bucket_at < UTC_TIMESTAMP()-INTERVAL 15 DAY LIMIT 2000")
    await cur.execute("DELETE FROM agent_diagnostic_receipts WHERE created_at < UTC_TIMESTAMP()-INTERVAL 15 DAY LIMIT 1000")
    await cur.execute("DELETE FROM agent_daily_usage WHERE usage_day < DATE(UTC_TIMESTAMP()+INTERVAL 8 HOUR)-INTERVAL 7 DAY LIMIT 1000")
