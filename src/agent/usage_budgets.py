"""Owner-scoped daily advisory budgets, calculated from recorded usage only."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from typing import Literal

import aiomysql
from pydantic import BaseModel, ConfigDict, Field, model_validator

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
    groups = {}
    for row in rules:
        row.update(used=Decimal(0), incomplete=False)
        groups.setdefault((row["dimension"],row["target"]),[]).append(row)

    async with storage.pool.acquire() as conn:
        async with conn.cursor(aiomysql.SSDictCursor) as cur:
            await cur.execute("""SELECT summary_json->>'$.taskType' AS task,
                                  JSON_EXTRACT(summary_json,'$.usage') AS usage_json
                                  FROM agent_request_diagnostics
                                  WHERE owner_user_id=%s AND created_at >= %s AND created_at <= %s""",
                              (actor, start.astimezone(timezone.utc).replace(tzinfo=None),
                               instant.astimezone(timezone.utc).replace(tzinfo=None)))
            async for item in cur:
                usage = item["usage_json"]
                if isinstance(usage,(bytes,str)):
                    usage = json.loads(usage)
                usage = usage or {}
                _accumulate(groups, ("user",""), usage)
                _accumulate(groups, ("task",item["task"] or "unknown"), usage)
                by_model = usage.get("byModel") or []
                for model in by_model:
                    _accumulate(groups, ("model",model.get("model")), model, model=True)
                if not by_model and usage.get("usageState") != "not-applicable":
                    for (kind,_), bucket in groups.items():
                        if kind == "model":
                            for row in bucket:
                                row["incomplete"] = True
    for row in rules:
        used, limit = row["used"], row.pop("daily_limit")
        state = ("exceeded" if used >= limit else "warning" if used >= limit * Decimal(".8")
                 else "unknown" if row["incomplete"] else "normal")
        row.update(limit=float(limit),used=float(used),state=state)
    result["rules"] = rules
    return result
