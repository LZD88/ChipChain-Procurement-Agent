"""Compare completed requests in adjacent owner-scoped windows, without prompt content."""
from collections import defaultdict
from datetime import timedelta, timezone
import json
import math

from agent.usage_budgets import usage_gap

MIN_REQUESTS = 20
MAX_REQUESTS = 2000


def _p95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1] if values else None


def _groups(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[("route", row["route"])].append(row["duration"])
        intervals = defaultdict(list)
        for stage in row["stages"] or []:
            kind = stage.get("stage")
            start, end = stage.get("start"), stage.get("end")
            if kind not in ("model", "tool", "sandbox", "preparation", "classification", "input_check"):
                continue
            if not all(type(v) in (float, int) and math.isfinite(v) for v in (start, end)):
                continue
            start, end = max(0, start), min(end, row["duration"])
            if end > start:
                intervals[kind, stage.get("name") or kind].append((start, end))
        for key, spans in intervals.items():
            # Count each request once and union overlapping calls of the same component.
            elapsed = right = 0
            for a, b in sorted(spans):
                elapsed += max(0, b - max(right, a))
                right = max(right, b)
            groups[key].append(elapsed)
    return groups


def _route_changes(result, groups, *, historical=False):
    """Describe the traffic mix separately from changes in within-route latency."""
    if result["state"] != "slower":
        return
    current, previous = groups
    total, prior_total = result["counts"]
    shifts = []
    for route, rows in current.items():
        count, elapsed = _distribution(rows)
        prior, before = _distribution(previous.get(route, []))
        if historical and min(count, prior) >= 5 and elapsed > before:
            result["candidates"].append(dict(kind="route", name=route, current=elapsed,
                                             previous=before, count=count, previousCount=prior))
        share, old_share = count / total, prior / prior_total
        if count >= 5 and share > old_share and elapsed > result["previous"]:
            shifts.append(dict(route=route, share=share, previousShare=old_share,
                               current=elapsed, previous=before if prior >= 5 else None,
                               count=count, previousCount=prior))
    result["routeShifts"] = sorted(shifts, key=lambda item: item["previousShare"] - item["share"])


def compare_windows(current, previous):
    result = {"counts": [len(current), len(previous)], "candidates": [], "state": "insufficient"}
    if max(result["counts"]) > MAX_REQUESTS:
        return {**result, "state": "too_many"}
    if min(result["counts"]) < MIN_REQUESTS:
        return result
    now, before = (_p95([r["duration"] for r in rows]) for rows in (current, previous))
    result.update(current=now, previous=before, state="stable")
    if now <= before * 1.2 or now - before < .5:
        return result
    result["state"] = "slower"
    groups, baseline = _groups(current), _groups(previous)
    _route_changes(result, [{name: [(value, 1) for value in values]
                              for (kind, name), values in period.items() if kind == "route"}
                             for period in (groups, baseline)])
    for key, values in groups.items():
        earlier = baseline.get(key, [])
        if min(len(values), len(earlier)) < 5:
            continue
        a, b = _p95(values), _p95(earlier)
        if a > b:
            result["candidates"].append(dict(kind=key[0], name=key[1], current=a, previous=b,
                                             count=len(values), previousCount=len(earlier)))
    result["candidates"].sort(key=lambda row: row["previous"] - row["current"])
    result["candidates"] = result["candidates"][:8]
    return result


def _distribution(rows):
    count = sum(n for _, n in rows)
    rank = math.ceil(.95 * count)
    for elapsed, n in sorted(rows):
        rank -= n
        if rank <= 0:
            return count, elapsed
    return 0, None


def _summary(current, previous):
    distributions = [_distribution(rows) for rows in (current, previous)]
    (a, now), (b, before) = distributions
    state = "insufficient"
    if min(a, b) >= MIN_REQUESTS:
        state = "slower" if now > before * 1.2 and now - before >= .5 else "stable"
    return {"counts": [a, b], "candidates": [], "current": now, "previous": before, "state": state}


async def _missing_requests(storage, actor, start, end, all_users):
    # Both latency windows are (left, right]. The outbox uses [left, right) in UTC.
    tick = timedelta(microseconds=1)
    left = start - (end - start)
    return await usage_gap(storage, None if all_users else actor,
                           left.replace(tzinfo=timezone.utc) + tick, end.replace(tzinfo=timezone.utc) + tick)


def _incomplete():
    return {"state": "incomplete", "counts": [None, None], "candidates": []}


async def historical(storage, actor, start, end, all_users):
    # Compare whole minutes. The newest partial minute has not closed yet.
    right = end.replace(second=0, microsecond=0)
    left = start.replace(second=0, microsecond=0)
    window = {"aggregation": "minute", "start": left.isoformat()+"Z", "end": right.isoformat()+"Z"}
    if await _missing_requests(storage, actor, left, right, all_users):
        return {**_incomplete(), **window}
    query = """SELECT bucket_at >= %s AS recent,route,latency_ms,SUM(samples) AS n
               FROM agent_latency_minutes WHERE bucket_at >= %s AND bucket_at < %s"""
    args = [left, left - (right - left), right]
    if not all_users:
        query += " AND owner_user_id=%s"
        args.append(actor)
    async with storage.cursor() as cur:
        await cur.execute(query + " GROUP BY recent,route,latency_ms", args)
        groups = [defaultdict(list), defaultdict(list)]
        for row in await cur.fetchall():
            groups[0 if row["recent"] else 1][row["route"]].append((row["latency_ms"]/1000, int(row["n"])))
    result = _summary(*([item for values in period.values() for item in values] for period in groups))
    _route_changes(result, groups, historical=True)
    result.update(window)
    return result


async def slowdown(storage, actor, start, end, all_users, *, use_history=False):
    duration = end - start
    if use_history and duration.total_seconds() >= 60:
        return await historical(storage, actor, start, end, all_users)
    if await _missing_requests(storage, actor, start, end, all_users):
        return _incomplete()

    async def window(cur, left, right):
        query = """SELECT route, duration_seconds AS duration, JSON_EXTRACT(summary_json,'$.stages') AS stages
                   FROM agent_request_diagnostics
                   WHERE created_at > %s AND created_at <= %s AND outcome IN ('success','failure')"""
        params = [left, right]
        if not all_users:
            query += " AND owner_user_id=%s"
            params.append(actor)
        await cur.execute(query + " LIMIT %s", (*params, MAX_REQUESTS + 1))
        rows = list(await cur.fetchall())
        for row in rows:
            if isinstance(row["stages"], (str, bytes)):
                row["stages"] = json.loads(row["stages"])
        return rows

    async with storage.cursor(transaction=True) as cur:
        current = await window(cur, start, end)
        previous = await window(cur, start - duration, start)
        # Receipts survive early eviction. Never compare truncated samples as full windows.
        query = """SELECT 1 FROM agent_diagnostic_receipts r
                   WHERE r.created_at > %s AND r.created_at <= %s AND r.completed
                     AND NOT EXISTS (SELECT 1 FROM agent_request_diagnostics d
                                     WHERE d.request_id=r.request_id)"""
        args = [start-duration, end]
        if not all_users:
            query += " AND r.owner_user_id=%s"
            args.append(actor)
        await cur.execute(query + " LIMIT 1", args)
        missing = await cur.fetchone()
    if missing or max(len(current), len(previous)) > MAX_REQUESTS:
        if duration.total_seconds() >= 60:
            return await historical(storage, actor, start, end, all_users)
        if missing:
            return {"state": "detail_missing", "counts": [len(current), len(previous)], "candidates": []}
    return compare_windows(current, previous)
