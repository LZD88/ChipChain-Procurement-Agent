"""Immutable, owner-scoped times for matching completed procurement tasks."""
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

import aiomysql
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

TIMING_DDL = """CREATE TABLE IF NOT EXISTS procurement_task_timings (
    owner_user_id VARCHAR(32) NOT NULL,
    task_key BINARY(16) NOT NULL,
    operation VARCHAR(16) NOT NULL,
    method VARCHAR(12) NOT NULL,
    measured_at DATETIME(6) NOT NULL,
    duration_seconds INT UNSIGNED NOT NULL,
    imported_at DATETIME(6) NOT NULL,
    PRIMARY KEY(owner_user_id,task_key,method),
    KEY idx_timing_owner_window(owner_user_id,measured_at),
    KEY idx_timing_window(measured_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"""


class Measurement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    taskKey: UUID
    operation: Literal["quote", "order", "review"]
    method: Literal["manual", "assisted"]
    measuredAt: AwareDatetime
    seconds: int = Field(strict=True, ge=1, le=86400)

    @field_validator("taskKey")
    @classmethod
    def anonymous_id(cls, value):
        if value.version != 4:
            raise ValueError("Use a random task key")
        return value

    @field_validator("measuredAt", mode="before")
    @classmethod
    def explicit_timestamp(cls, value):
        if not isinstance(value, str) or "T" not in value:
            raise ValueError("Use an ISO 8601 timestamp with offset")
        return value

    @field_validator("measuredAt")
    @classmethod
    def completed(cls, value):
        value = value.astimezone(timezone.utc)
        if value > datetime.now(timezone.utc) or value.year < 1000:
            raise ValueError("Use a past completion time")
        return value


class TimingImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["measured"]
    rows: list[Measurement] = Field(min_length=1, max_length=200)


class TimingConflict(ValueError):
    pass


async def import_timings(storage, owner: str, batch: TimingImport) -> dict:
    """Sorted writes serialize concurrent imports. One conflicting value rejects the batch."""
    inserted = 0
    async with storage.cursor(transaction=True) as cur:
        for row in sorted(batch.rows, key=lambda r: (r.taskKey.bytes, r.method)):
            key = (owner, row.taskKey.bytes, row.method)
            stamp = row.measuredAt.replace(tzinfo=None)
            try:
                await cur.execute("""
                    INSERT INTO procurement_task_timings
                    (owner_user_id,task_key,method,operation,measured_at,duration_seconds,imported_at)
                    VALUES(%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP(6))
                """, (*key, row.operation, stamp, row.seconds))
                inserted += 1
            except aiomysql.IntegrityError as exc:
                if exc.args[0] != 1062:
                    raise
                await cur.execute("""
                    SELECT operation,measured_at,duration_seconds FROM procurement_task_timings
                    WHERE owner_user_id=%s AND task_key=%s AND method=%s FOR SHARE
                """, key)
                previous = await cur.fetchone()
                if previous != {"operation": row.operation, "measured_at": stamp, "duration_seconds": row.seconds}:
                    raise TimingConflict("同一任务已有不同记录，本批未导入。") from None
    return {"inserted": inserted, "duplicates": len(batch.rows) - inserted}


async def paired_timings(cur, since: datetime, until: datetime, owner: str | None) -> dict:
    clause = "AND owner_user_id=%s" if owner is not None else ""
    await cur.execute(f"""
        WITH per_task AS (
            SELECT owner_user_id,task_key,operation,
                MAX(IF(method='manual',duration_seconds,NULL)) AS manual_seconds,
                MAX(IF(method='assisted',duration_seconds,NULL)) AS assisted_seconds
            FROM procurement_task_timings
            WHERE measured_at >= %s AND measured_at < %s {clause}
            GROUP BY owner_user_id,task_key,operation
        )
        SELECT COUNT(*) AS tasks,
               COUNT(CASE WHEN manual_seconds IS NOT NULL AND assisted_seconds IS NOT NULL THEN 1 END) AS pairs,
               SUM(IF(assisted_seconds IS NOT NULL,manual_seconds,NULL)) AS manual,
               SUM(IF(manual_seconds IS NOT NULL,assisted_seconds,NULL)) AS assisted
        FROM per_task
    """, (since, until, owner) if owner is not None else (since, until))
    row = await cur.fetchone()
    result = {"pairs": row["pairs"], "unpaired": row["tasks"] - row["pairs"]}
    if not row["pairs"]:
        return result
    manual, assisted = int(row["manual"]), int(row["assisted"])
    difference = manual - assisted
    return {**result, "manualSeconds": manual, "assistedSeconds": assisted,
            "savedSeconds": difference, "savedRatio": difference / manual}
