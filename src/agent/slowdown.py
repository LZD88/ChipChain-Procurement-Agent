"""Compare completed requests in adjacent owner-scoped windows, without prompt content."""
from collections import defaultdict
import json
import math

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
            if kind not in ("model", "tool", "sandbox", "preparation", "classification"):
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


async def slowdown(storage, actor, start, end, all_users):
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

    async with storage.cursor() as cur:
        current = await window(cur, start, end)
        previous = await window(cur, start - (end - start), start)
    return compare_windows(current, previous)
