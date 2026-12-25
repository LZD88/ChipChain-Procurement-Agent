"""Compare adjacent diagnostic windows, using only prices recorded at invocation."""
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import aiomysql

from agent.usage_budgets import usage_gap


class Costs:
    def __init__(self):
        self.requests = self.measured = self.calls = self.no_calls = 0
        self.amounts = defaultdict(float)
        self.basis = None
        self.mixed = False

    def add(self, usage, calls, amounts, complete):
        if usage.get("usageState") == "not-applicable" and usage.get("modelCalls") == 0:
            self.no_calls += 1
            return
        self.requests += 1
        self.calls += calls
        if not complete or len(amounts) != 1:
            return
        currency, value = next(iter(amounts.items()))
        self.measured += 1
        self.amounts[currency] += value
        basis = (usage.get("accountingVersion"), usage.get("accountingScope"),
                 usage.get("priceFingerprint"), currency)
        if not all(basis) or (self.basis is not None and self.basis != basis):
            self.mixed = True
        self.basis = basis

    def result(self):
        single = len(self.amounts) == 1
        return {"requests": self.requests, "priced": self.measured, "calls": self.calls, "noCalls": self.no_calls,
                "subtotals": dict(self.amounts), "currency": next(iter(self.amounts)) if single else None,
                "average": sum(self.amounts.values()) / self.measured if single else None}


class Comparison:
    def __init__(self):
        self.current, self.previous = Costs(), Costs()

    def result(self, *, incomplete=False):
        current, previous = self.current.result(), self.previous.result()
        reason = None
        if incomplete:
            reason = "incomplete_history"
        elif not self.current.requests or not self.previous.requests:
            reason = "no_samples"
        elif any(group.measured != group.requests for group in (self.current, self.previous)):
            reason = "missing_prices"
        elif self.current.mixed or self.previous.mixed or self.current.basis != self.previous.basis:
            reason = "different_basis"
        elif not previous["average"]:
            reason = "zero_baseline"
        return {"current": current, "previous": previous, "reason": reason,
                "savingRate": None if reason else 1 - current["average"] / previous["average"]}


def add_request(groups, window, route, task, usage):
    calls = usage.get("modelCalls") or 0
    costs = usage.get("knownCosts") or {}
    complete = usage.get("costState") == "complete"
    for key in (("total", "all"), ("route", route), ("task", task or "unknown")):
        getattr(groups[key], window).add(usage, calls, costs, complete)

    # A model may serve several stages in one request. Count it once per request.
    if not calls and usage.get("usageState") == "not-applicable":
        return
    models = defaultdict(list)
    for row in usage.get("byModel") or []:
        models[row.get("model") or "unknown"].append(row)
    if not models:
        models["unknown"] = []
    for model, entries in models.items():
        if len(models) == 1:
            # Older diagnostics only stored a request total. Never split it by token share.
            model_calls, amounts, priced = calls, costs, complete
        else:
            model_calls = sum(row.get("modelCalls") or 0 for row in entries)
            amounts = defaultdict(float)
            for row in entries:
                for currency, amount in row.get("knownCosts", {}).items():
                    amounts[currency] += amount
            priced = all(row.get("modelCalls") and row.get("pricedCalls") == row["modelCalls"] for row in entries)
        getattr(groups["model", model], window).add(usage, model_calls, amounts, priced)


async def cost_requests(storage, actor, model, start, end, *, all_users=False):
    """Top 10 measured contributions per currency for exactly the displayed window."""
    import heapq

    query = """
        SELECT request_id,created_at,route,outcome,JSON_EXTRACT(summary_json,'$.usage') AS usage_json
        FROM agent_request_diagnostics
        WHERE created_at >= %s AND created_at < %s AND created_at>=UTC_TIMESTAMP(6)-INTERVAL 7 DAY
          AND outcome IN ('success','failure')
    """
    args = [start, end]
    if not all_users:
        query += " AND owner_user_id=%s"
        args.append(actor)
    if model != "unknown":
        query += " AND JSON_CONTAINS(JSON_EXTRACT(summary_json,'$.usage.byModel[*].model'),%s)"
        args.append(json.dumps(model))
    top = defaultdict(list)
    excluded = 0
    async with storage.pool.acquire() as connection:
        async with connection.cursor(aiomysql.SSDictCursor) as cursor:
            await cursor.execute(query, args)
            async for row in cursor:
                usage = row["usage_json"]
                if isinstance(usage, (bytes, str)):
                    usage = json.loads(usage)
                groups = defaultdict(Comparison)
                add_request(groups, "current", row["route"], None, usage or {})
                group = groups.get(("model", model))
                if not group:
                    continue
                cost = group.current
                if not cost.measured:
                    excluded += 1
                    continue
                currency, amount = next(iter(cost.amounts.items()))
                item = {"requestId": row["request_id"], "route": row["route"], "outcome": row["outcome"],
                        "createdAt": row["created_at"].replace(tzinfo=timezone.utc), "calls": cost.calls,
                        "currency": currency, "amount": amount}
                heap = top[currency]
                heapq.heappush(heap, (amount, row["request_id"], item))
                if len(heap) > 10:
                    heapq.heappop(heap)
    return {"model": model, "excluded": excluded, "items": [
        item for currency in sorted(top) for _, _, item in sorted(top[currency], reverse=True)]}


async def cost_analysis(storage, actor, hours, *, all_users=False):
    end = datetime.now(timezone.utc)
    middle = end - timedelta(hours=hours)
    start = middle - timedelta(hours=hours)
    # A receipt without its pricing record is missing evidence, never a zero-cost request.
    query = """
        SELECT r.created_at, c.route, c.task_type AS task, c.costs AS usage_json
        FROM agent_diagnostic_receipts r
        LEFT JOIN agent_cost_facts c ON c.request_id=r.request_id
        WHERE r.created_at >= %s AND r.created_at < %s AND r.completed
    """
    params = [start.replace(tzinfo=None), end.replace(tzinfo=None)]
    if not all_users:
        query += " AND r.owner_user_id=%s"
        params.append(actor)
    edge = middle.replace(tzinfo=None)
    groups = defaultdict(Comparison)
    incomplete = await usage_gap(storage, None if all_users else actor, start, end)
    async with storage.pool.acquire() as connection:
        async with connection.cursor(aiomysql.SSDictCursor) as cursor:
            await cursor.execute(query, params)
            async for row in cursor:
                usage = row["usage_json"]
                if usage is None:
                    incomplete = True
                    continue
                if isinstance(usage, (bytes, str)):
                    usage = json.loads(usage)
                window = "current" if row["created_at"] >= edge else "previous"
                add_request(groups, window, row["route"], row["task"], usage or {})
    totals = groups.pop(("total", "all"), Comparison()).result(incomplete=incomplete)
    by = {"task": [], "route": [], "model": []}
    for (dimension, key), values in sorted(groups.items()):
        by[dimension].append({"name": key, **values.result(incomplete=incomplete)})
    return {"hours": hours, "since": start, "boundary": middle, "until": end,
            "allUsers": all_users, "incomplete": incomplete, "total": totals, "groups": by}
