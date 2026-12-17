"""Equal-window comparisons of completed stable traffic around a real promotion."""
from datetime import timedelta

import aiomysql

from agent.cost_analysis import Costs
from .observation import quantile
from .repository import decode


class Window:
    def __init__(self):
        self.total = self.success = self.negative = 0
        self.durations = []
        self.costs = Costs()

    def add(self, row):
        usage = decode(row["sample_json"])
        self.total += 1
        self.success += row["status"] == "success"
        self.negative += int(row["negative"])
        if usage.get("durationSeconds") is not None:
            self.durations.append(usage["durationSeconds"])
        amounts = usage.get("knownCosts") or {}
        priced = usage.get("costState") == "complete"
        if "costState" not in usage and usage.get("estimatedCostUsd") is not None:
            amounts = {"USD": usage["estimatedCostUsd"]}
            priced = usage.get("usageState") == "complete"
        self.costs.add(usage, usage.get("modelCalls") or 0, amounts, priced)

    def metrics(self, version):
        cost = self.costs.result()
        return {"version": version, "completedCount": self.total,
                "successRate": self.success / self.total if self.total else None,
                "negativeCount": self.negative,
                "negativeRate": self.negative / self.total if self.total else None,
                "p95Seconds": quantile(self.durations, .95), "durationSamples": len(self.durations),
                "costSamples": cost["priced"], "currency": cost["currency"],
                "unitCost": cost["average"] if not self.costs.mixed and cost["priced"] == self.total else None}


async def release_report(repo, release_id=None, hours=24):
    if not 1 <= hours <= 720:
        raise ValueError("对比窗口必须在 1–720 小时内")
    async with repo.storage.cursor(transaction=True) as cur:
        await cur.execute("""
            SELECT revision,created_at,NOW(6) AS as_of,event_json
            FROM prompt_release_events WHERE environment=%s AND action='promote'
              AND (%s IS NULL OR event_json->>'$.after.releaseId'=%s)
            ORDER BY revision DESC LIMIT 1
        """, (repo.environment, release_id, release_id))
        promotion = await cur.fetchone()
        if not promotion:
            return None
        event = decode(promotion["event_json"])
        release = event["after"]["releaseId"]
        old, new = event["before"]["stable"], event["after"]["stable"]
        at, as_of = promotion["created_at"], promotion["as_of"]
        revision = promotion["revision"]
        await cur.execute("""
            SELECT MIN(CASE WHEN action='canary' AND revision<%s
                       AND event_json->>'$.after.releaseId'=%s THEN created_at END) AS started,
                   MIN(CASE WHEN revision>%s THEN created_at END) AS stopped
            FROM prompt_release_events WHERE environment=%s
        """, (revision, release, revision, repo.environment))
        bounds = await cur.fetchone()
        # All times come from the same DB clock as the admission/event timestamps.
        start = max(bounds["started"] or at, as_of - timedelta(days=30))
        stop = min(bounds["stopped"] or as_of, as_of)
        width = max(timedelta(), min(at - start, stop - at, timedelta(hours=hours)))
        before, after = Window(), Window()
        async with cur.connection.cursor(aiomysql.SSDictCursor) as samples:
            await samples.execute("""
                SELECT s.version,s.status,s.sample_json,
                    EXISTS(SELECT 1 FROM answer_feedback f WHERE f.request_id=s.request_id
                           AND f.category IN ('incorrect','missing_conditions','evidence_mismatch','unhelpful')) AS negative
                FROM prompt_request_samples s
                WHERE s.release_id=%s AND s.cohort='stable' AND s.status IN ('success','failure')
                  AND s.created_at>=%s AND s.created_at<%s
                  AND ((s.created_at<%s AND s.version=%s AND s.revision<%s)
                    OR (s.created_at>=%s AND s.version=%s AND s.revision=%s))
            """, (release, at-width, at+width, at, old, revision, at, new, revision))
            async for row in samples:
                (before if row["version"] == old else after).add(row)
    left, right = before.metrics(old), after.metrics(new)
    delta = {key: right[key] - left[key] if left[key] is not None and right[key] is not None else None
             for key in ("successRate", "negativeRate", "p95Seconds", "unitCost")}
    if before.costs.basis != after.costs.basis:
        delta["unitCost"] = None
    if before.total != len(before.durations) or after.total != len(after.durations):
        delta["p95Seconds"] = None
    return {"releaseId": release, "promotedAt": at, "start": at-width, "end": at+width,
            "windowSeconds": width.total_seconds(), "stopped": bounds["stopped"] is not None,
            "expired": at <= as_of-timedelta(days=30), "before": left, "after": right, "delta": delta}
