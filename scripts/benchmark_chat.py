"""Measure signed standard quotes through real loopback services, without paid inference."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from math import ceil
import os
from pathlib import Path
import re
import secrets
import sys
from time import perf_counter
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "src/test")]
from isolated_chat import QUESTION, isolated_chat


@dataclass(frozen=True)
class Sample:
    request: str
    first: float | None = None
    total: float | None = None
    decision: str | None = None
    thread: str | None = None
    error: str | None = None


def distribution(values):
    ordered = sorted(values)
    return {f"p{p}": round(ordered[ceil(p * len(ordered) / 100) - 1] * 1000, 2) if ordered else None
            for p in (50, 95, 99)}


async def quote(client):
    request_id = str(uuid4())
    payload = {"message": QUESTION, "request_id": request_id}
    start = perf_counter()
    first = thread = decision = None
    tokens = []
    usage = 0
    try:
        async with asyncio.timeout(45), client.stream("POST", "/api/chat/stream", json=payload) as response:
            if response.status_code != 200:
                reason = f"http_{response.status_code}"
                if response.status_code == 503:
                    await response.aread()
                    try:
                        detail = response.json().get("detail")
                    except (ValueError, AttributeError):
                        detail = None
                    if isinstance(detail, dict) and detail.get("code") == "input_guard_unavailable":
                        reason = "guard_unavailable"
                    elif isinstance(detail, str) and "保存" in detail:
                        reason = "message_write_failed"
                return Sample(request_id, error=reason)
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[5:])
                kind = event["type"]
                if kind in ("error", "interrupt") or decision:
                    return Sample(request_id, error="stream_error")
                if kind == "session":
                    thread = event["thread_id"]
                if kind == "token" and event.get("content"):
                    if first is None:
                        first = perf_counter() - start
                    tokens.append(event["content"])
                if kind == "usage":
                    usage += 1
                if kind == "done":
                    if (any(event.get(k) for k in ("partial", "aborted", "interrupted"))
                            or not thread or event.get("thread_id") != thread or event.get("content") != "".join(tokens)):
                        return Sample(request_id, error="incomplete")
                    match = re.search(r"\bDEC-[A-Za-z0-9_-]+", event["content"])
                    if not match:
                        return Sample(request_id, error="no_decision")
                    decision = match.group()
        if not decision or first is None or usage != 1:
            return Sample(request_id, error="incomplete")
        return Sample(request_id, first, perf_counter() - start, decision, thread)
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError) as error:
        return Sample(request_id, error=type(error).__name__)


async def verified(db, samples):
    ids = [s.request for s in samples]
    async with db.cursor() as cursor:
        await cursor.execute("""
            SELECT r.request_id,r.thread_id,d.decision_id,a.summary_json
            FROM chat_runs r
            JOIN procurement_decisions d ON d.thread_id=r.thread_id AND d.owner_user_id=r.user_id
            JOIN agent_request_diagnostics a ON a.request_id=r.diagnostic_id AND a.owner_user_id=r.user_id
            WHERE r.user_id='benchmark' AND r.status='success' AND a.outcome='success'
              AND a.route='standard_quote' AND a.thread_id=r.thread_id
              AND JSON_UNQUOTE(JSON_EXTRACT(a.summary_json,'$.links.decisionId'))=d.decision_id
              AND JSON_EXTRACT(d.result_json,'$.recommendedPartId')=1
              AND r.request_id IN %s
        """, (tuple(ids),))
        rows = await cursor.fetchall()
    occurrences = Counter(row["request_id"] for row in rows)
    return {(r["request_id"], r["thread_id"], r["decision_id"]): json.loads(r["summary_json"])["stages"]
            for r in rows if occurrences[r["request_id"]] == 1}


def stage_timings(samples) -> dict:
    """Union intervals of one kind per request. Nested stages cannot be added together."""
    measured = defaultdict(list)
    for intervals in samples:
        groups = defaultdict(list)
        for span in intervals:
            if span["stage"] in {"input_check", "classification", "standard_quote", "tool",
                                 "guard_config", "guard_setup", "guard_check", "graph_setup",
                                 "checkpoint_wait", "checkpoint_io"}:
                groups[span["stage"]].append((span["start"], span["end"]))
        for key, spans in groups.items():
            end = duration = 0
            for a, b in sorted(spans):
                duration += max(0, b - max(a, end))
                end = max(end, b)
            measured[key].append(duration)
    return {key: {"samples": len(values), **distribution(values)}
            for key, values in sorted(measured.items())}


async def run_stage(concurrency: int, requests: int, *, client, db, counts) -> dict:
    if not 1 <= concurrency <= 32 or not concurrency <= requests <= 1000:
        raise ValueError("Expected 1 <= concurrency <= 32 and concurrency <= requests <= 1000")
    work = iter(range(requests))
    samples = []
    active = peak = 0

    async def worker():
        nonlocal active, peak
        for _ in work:
            active += 1
            peak = max(peak, active)
            try:
                samples.append(await quote(client))
            finally:
                active -= 1

    checks = counts["checks"]
    started = perf_counter()
    async with asyncio.TaskGroup() as tasks:
        for _ in range(concurrency):
            tasks.create_task(worker())
    elapsed = perf_counter() - started
    # DiagnosticStore flushes asynchronously. Read-back never inflates measured response time.
    expected = sum(s.error is None for s in samples)
    deadline = perf_counter() + 6
    durable = await verified(db, samples)
    while len(durable) < expected and perf_counter() < deadline:
        await asyncio.sleep(.15)
        durable = await verified(db, samples)
    failures = Counter()
    success = []
    for sample in samples:
        if sample.error:
            failures[sample.error] += 1
        elif (sample.request, sample.thread, sample.decision) not in durable:
            failures["unverified"] += 1
        else:
            success.append(sample)
    return {"concurrency": concurrency, "peakInFlight": peak, "requests": requests,
            "verified": len(success), "successRate": round(len(success) / requests, 5),
            "elapsedSeconds": round(elapsed, 3), "verifiedPerSecond": round(len(success) / elapsed, 3),
            "firstAnswerMs": distribution(s.first for s in success), "totalMs": distribution(s.total for s in success),
            "stageMs": stage_timings(durable[s.request, s.thread, s.decision] for s in success),
            "failed": dict(failures), "guardChecks": counts["checks"] - checks}


async def benchmark(args):
    report = {"measuredAt": datetime.now(timezone.utc).isoformat(), "scenario": "standard_quote",
              "profile": "loopback HTTP + Agent SSE + signed MCP HTTP + Spring ERP + two disposable MySQL schemas",
              "excluded": ["paid model inference", "sandbox", "external chart provider", "login and warmup from stages"],
              "guard": "real NeMo checks with a local response limited to the fixed quote",
              "percentiles": "nearest rank on verified samples", "stages": []}
    async with isolated_chat(args.erp_jar) as (url, db, erp, counts), httpx.AsyncClient(
        base_url=url, trust_env=False, timeout=45, headers={"X-Requested-With": "DeepAgent"},
    ) as client:
        credentials = {"username": "benchmark", "password": secrets.token_urlsafe(24)}
        (await client.post("/api/auth/register", json=credentials)).raise_for_status()
        begin = perf_counter()
        (await client.post("/api/auth/login", json=credentials)).raise_for_status()
        report["loginMs"] = round((perf_counter() - begin) * 1000, 2)
        warm = await run_stage(1, 1, client=client, db=db, counts=counts)
        if warm["verified"] != 1 or warm["guardChecks"] != 1:
            raise RuntimeError(f"Warmup failed: {warm}")
        for level in args.concurrency:
            stage = await run_stage(level, args.requests, client=client, db=db, counts=counts)
            report["stages"].append(stage)
            print(json.dumps(stage), flush=True)
        async with erp.db.cursor() as cur:
            await cur.execute("SELECT COUNT(*) AS n FROM purchase_order")
            report["ordersCreated"] = (await cur.fetchone())["n"]
        report["unexpectedCalls"] = counts["unexpected"]
        report["passed"] = not (report["ordersCreated"] or counts["unexpected"]) and all(
            row["verified"] == row["requests"] == row["guardChecks"] for row in report["stages"])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    return 0 if report["passed"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--erp-jar", type=Path, required=True)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 5, 10, 20])
    parser.add_argument("--requests", type=int, default=100, help="Measured requests per concurrency level")
    parser.add_argument("--output", type=Path, default=Path("runtime-logs/benchmark-chat.json"))
    args = parser.parse_args()
    if not 1 <= args.requests <= 1000 or not all(1 <= n <= min(args.requests, 32) for n in args.concurrency):
        parser.error("Use 1–1000 requests and concurrency from 1 to min(requests, 32)")
    return asyncio.run(benchmark(args))


if __name__ == "__main__":
    raise SystemExit(main())
