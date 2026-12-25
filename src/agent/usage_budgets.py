"""Owner-scoped daily advisory budgets, independent of diagnostic detail retention."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from agent import usage_outbox

BEIJING = timezone(timedelta(hours=8))
DDL = """CREATE TABLE IF NOT EXISTS agent_usage_budgets (
    owner_user_id VARCHAR(32) NOT NULL,
    dimension VARCHAR(12) NOT NULL,
    target VARCHAR(150) NOT NULL,
    unit VARCHAR(12) NOT NULL,
    daily_limit DECIMAL(22,8) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY(owner_user_id,dimension,target,unit)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"""


class BudgetRule(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    dimension: Literal["user", "task", "model"]
    target: str = Field(default="", max_length=150)
    unit: Literal["tokens", "CNY", "USD"]
    limit: Decimal | None = Field(..., gt=0, max_digits=22, decimal_places=8)

    @model_validator(mode="after")
    def validate_target(self):
        if (self.dimension == "user") != (not self.target):
            raise ValueError("账号预算只适用于自己，其他预算必须指定任务或模型")
        if self.dimension == "task" and self.target not in {"lookup","compare","order","chat","follow_up","other","unknown"}:
            raise ValueError("未知任务")
        if self.limit and self.unit == "tokens" and self.limit != int(self.limit):
            raise ValueError("Token 数量需为整数")
        return self


async def set_budget(storage, actor, rule):
    key = (actor,rule.dimension,rule.target,rule.unit)
    async with storage.cursor(transaction=True) as cur:
        if rule.limit is None:
            await cur.execute("""DELETE FROM agent_usage_budgets
                                 WHERE owner_user_id=%s AND dimension=%s AND target=%s AND unit=%s""",key)
        else:
            await cur.execute("""INSERT INTO agent_usage_budgets
                (owner_user_id,dimension,target,unit,daily_limit,updated_at)
                VALUES(%s,%s,%s,%s,%s,UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE daily_limit=%s,updated_at=UTC_TIMESTAMP(6)""", (*key,rule.limit,rule.limit))


def _accumulate(buckets, key, usage, *, model=False):
    if key not in buckets or usage.get("usageState") == "not-applicable":
        return
    calls = usage.get("modelCalls")
    for row in buckets[key]:
        if row["unit"] == "tokens":
            fields = [usage.get("inputTokens"), usage.get("outputTokens")]
            known = all(isinstance(n, int) and n >= 0 for n in fields)
            complete = known and (bool(calls) and calls == usage.get("usageCalls") if model
                                  else usage.get("usageState") == "complete")
            amount = sum(fields) if known else 0
        else:
            costs = usage.get("knownCosts") or {}
            currency = row["unit"]
            amount = costs.get(currency, 0)
            # A fully priced multi-currency request has no single converted total.
            # Each currency's recorded subtotal is still independently meaningful.
            priced = bool(calls) and calls == usage.get("pricedCalls")
            complete = bool(costs) and (priced or (not model and usage.get("costState") == "complete"))
        row["used"] += Decimal(str(amount))
        if not complete:
            row["incomplete"] = True


def mark_usage_gap(storage, actor, stamp):
    """Last resort if both MySQL and the local outbox are unavailable."""
    if storage is None:
        return
    gaps = getattr(storage, "usage_gaps", {})
    today = datetime.now(BEIJING).date()
    key = actor, stamp.astimezone(BEIJING).date()
    first, last = gaps.get(key, (stamp, stamp))
    gaps[key] = min(first, stamp), max(last, stamp)
    storage.usage_gaps = {k: v for k, v in gaps.items() if (today - k[1]).days <= 7}


async def usage_gap(storage, actor, start, end):
    if any((actor is None or actor == owner) and first < end and last >= start
           for (owner, _), (first, last) in getattr(storage, "usage_gaps", {}).items()):
        return True
    path = usage_outbox.outbox_path(storage)
    try:
        return path is not None and await asyncio.to_thread(usage_outbox.has_pending, path, actor, start, end)
    except (OSError, sqlite3.Error):
        # If local evidence can't be read, never advertise a complete comparison.
        return True


async def daily_budgets(storage, actor, *, now=None):
    instant = (now or datetime.now(timezone.utc)).astimezone(BEIJING)
    start = instant.replace(hour=0,minute=0,second=0,microsecond=0)
    result = {"day": start.date().isoformat(), "owner":actor, "rules":[]}
    async with storage.cursor() as cur:
        await cur.execute("""SELECT dimension,target,unit,daily_limit FROM agent_usage_budgets
                             WHERE owner_user_id=%s ORDER BY dimension,target,unit""",(actor,))
        rules = list(await cur.fetchall())
    if not rules:
        return result
    # Read the pending marker before MySQL totals so a concurrent replay can't hide a gap.
    gap = await usage_gap(storage, actor, start, start + timedelta(days=1))
    async with storage.cursor() as cur:
        await cur.execute("""SELECT dimension,target,unit,amount,incomplete
                             FROM agent_daily_usage WHERE owner_user_id=%s AND usage_day=%s""",
                          (actor, start.date()))
        totals = {(r["dimension"], r["target"], r["unit"]): r for r in await cur.fetchall()}
    for row in rules:
        key = row["dimension"], row["target"], row["unit"]
        total = totals.get(key, {})
        row["used"] = total.get("amount", Decimal(0))
        row["incomplete"] = gap or bool(total.get("incomplete")) or (
            row["dimension"] == "model" and ("model", "", row["unit"]) in totals)
    for row in rules:
        used, limit = row["used"], row.pop("daily_limit")
        state = ("exceeded" if used >= limit else "warning" if used >= limit * Decimal(".8")
                 else "unknown" if row["incomplete"] else "normal")
        row.update(limit=float(limit),used=float(used),state=state)
    result["rules"] = rules
    return result


TOTALS_DDL = """CREATE TABLE IF NOT EXISTS agent_daily_usage (
    owner_user_id VARCHAR(32) NOT NULL, usage_day DATE NOT NULL,
    dimension VARCHAR(12) NOT NULL, target VARCHAR(150) NOT NULL, unit VARCHAR(12) NOT NULL,
    amount DECIMAL(36,16) NOT NULL, incomplete BOOLEAN NOT NULL,
    PRIMARY KEY(owner_user_id,usage_day,dimension,target,unit), INDEX (usage_day)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"""


async def add_daily_usage(cur, entries):
    """Count recorded calls even before a budget exists. Caller deduplicates request IDs."""
    totals = {}
    for item in entries:
        usage = item.get("usage") or {}
        if usage.get("usageState") == "not-applicable":
            continue
        day = (item["created_at"] + timedelta(hours=8)).date()
        groups = totals.setdefault((item["owner"], day), {})

        def add(kind, target, data):
            key = kind, target
            if key not in groups:
                groups[key] = [dict(unit=u, used=Decimal(0), incomplete=False)
                               for u in ("tokens", "USD", "CNY")]
            _accumulate(groups, key, data, model=kind == "model")

        add("user", "", usage)
        add("task", item.get("taskType") or "unknown", usage)
        # Empty model is reserved for legacy calls whose provider is unknown.
        for model in usage.get("byModel") or [{}]:
            add("model", model.get("model") or "", model)
    values = [(actor, day, kind, target, row["unit"], row["used"], row["incomplete"])
              for (actor, day), groups in totals.items() for (kind, target), rows in groups.items()
              for row in rows]
    if values:
        await cur.executemany("""INSERT INTO agent_daily_usage
            (owner_user_id,usage_day,dimension,target,unit,amount,incomplete)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE amount=amount+VALUES(amount),
                                    incomplete=incomplete OR VALUES(incomplete)""", values)
