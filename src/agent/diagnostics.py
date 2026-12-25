"""Bounded, content-free diagnostics; exporters never run business operations."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import re
import threading
import time
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackHandler
from prometheus_client import Counter, Histogram
from agent.prompt_releases.usage import UsageRecorder
from agent import diagnostic_rollups, usage_outbox

CURRENT_DIAGNOSTIC = ContextVar("request_diagnostic", default=None)
BUCKETS = (.01,.05,.1,.25,.5,1,2,5,10,20,30,60,120,300,600)
APPLICATION_DURATION = Histogram("agent_application_duration_v2_seconds", "Authenticated application duration including guards", ("route","status"), buckets=BUCKETS)
ANSWER_DURATION = Histogram("agent_answer_first_v2_seconds", "First user-visible main answer", ("route",), buckets=BUCKETS)
FIRST_ANSWER_TARGETS = {"standard_quote": 5, "lightweight": 10}
FIRST_ANSWER_TARGET = Counter(
    "agent_first_answer_target_total", "Completed requests by whether the first answer met its target",
    ("route", "result"),
)
for route in FIRST_ANSWER_TARGETS:
    for result in ("met", "missed"):
        FIRST_ANSWER_TARGET.labels(route, result)
FIRST_EVENT = Histogram("agent_first_event_v2_seconds", "First body event including progress", ("route",), buckets=BUCKETS)
MODEL_TOKENS = Counter("agent_model_tokens_v2_total", "Known invocation tokens including prechecks", ("model","direction"))
MODEL_CALLS = Counter("agent_model_calls_v2_total", "Accounting coverage", ("model","coverage"))
MODEL_COST = Counter("agent_model_known_cost_v2_total", "Known cost subtotal by currency; consult coverage", ("currency",))
COST_COVERAGE = Counter("agent_model_cost_coverage_v2_total", "Requests by cost completeness", ("state",))
DIAGNOSTIC_WRITES = Counter("agent_diagnostic_writes_total", "Diagnostic exporter outcomes", ("outcome",))
from agent.usage_budgets import DDL as BUDGET_DDL, mark_usage_gap

DDL = {**diagnostic_rollups.DDL, "agent_usage_budgets": BUDGET_DDL, "agent_request_diagnostics": """CREATE TABLE IF NOT EXISTS agent_request_diagnostics (
 request_id CHAR(36) PRIMARY KEY, owner_user_id VARCHAR(32) NOT NULL,
 thread_id VARCHAR(150) NULL, route VARCHAR(24) NOT NULL, outcome VARCHAR(24) NOT NULL,
 duration_seconds DOUBLE NOT NULL, summary_json JSON NOT NULL,
 created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 INDEX ix_diagnostics_owner(owner_user_id,created_at),INDEX ix_diagnostics_created(created_at),
 INDEX ix_diagnostics_route(route,created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
"agent_diagnostic_maintenance": """CREATE TABLE IF NOT EXISTS agent_diagnostic_maintenance (
 id TINYINT PRIMARY KEY
) ENGINE=InnoDB"""}


class RequestDiagnostic(BaseCallbackHandler):
    def __init__(self, *, clock=time.perf_counter):
        self.request_id = str(uuid4())
        self.owner = None
        self.thread_id = None
        self.route = "unclassified"
        self.task_type = "other"
        self.outcome = "cancelled"
        self.clock, self.started = clock, clock()
        self.usage = UsageRecorder()
        self.first_event = self.first_answer = None
        self.intervals, self.active, self.links = [], {}, {}
        self.lock = threading.RLock()
        self.closed = False
        self.tool_errors = 0

    @contextmanager
    def stage(self, name):
        started = self.clock() - self.started
        try:
            yield
        finally:
            self.interval(name, started, self.clock() - self.started)

    def interval(self, category, start, end, parent=None, **details):
        with self.lock:
            if len(self.intervals) < 256:
                self.intervals.append({"stage": category, "start": start, "end": end,
                                       "parent": str(parent)[:64] if parent else None,**details})

    def on_chat_model_start(self, serialized, messages, *, run_id, parent_run_id=None, **kwargs):
        with self.lock:
            if len(self.active) < 256:
                invocation=kwargs.get('invocation_params') or {}
                name=invocation.get('model') or invocation.get('model_name') or 'unknown'
                self.active[str(run_id)] = ("model", self.clock()-self.started, parent_run_id, name if name in {'deepseek-flash','deepseek-chat'} else 'other')

    def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, **kwargs):
        with self.lock:
            if len(self.active) < 256:
                name=(serialized or {}).get('name','other')
                from agent.request_routing import READ_ONLY_TOOLS
                allowed=set(READ_ONLY_TOOLS)|{'order_create','order_update','procurement_compare','task','read_file','execute','write_file','edit_file','request_order_info'}
                self.active[str(run_id)] = ("tool", self.clock()-self.started, parent_run_id,name if name in allowed else 'other')

    def _end(self, run_id, status='success'):
        with self.lock:
            value = self.active.pop(str(run_id), None)
            if value:
                self.interval(value[0], value[1], self.clock()-self.started, value[2],name=value[3],status=status,intervalId=str(run_id)[:64])

    def on_llm_end(self, response, *, run_id, **kwargs): self._end(run_id)
    def on_llm_error(self, error, *, run_id, **kwargs): self._end(run_id,'error')
    def on_tool_end(self, output, *, run_id, **kwargs):
        error=isinstance(output,dict) and bool(output.get('error')) or getattr(output,'status',None)=='error'
        if error:self.tool_errors+=1
        self._end(run_id,'error' if error else 'success')
    def on_tool_error(self, error, *, run_id, **kwargs):
        self.tool_errors+=1
        self._end(run_id,'error')

    def answer(self):
        if self.first_answer is None:
            self.first_answer = self.clock()-self.started

    def link(self, key, value):
        patterns = {"decisionId": r"DEC-[A-Za-z0-9_-]{1,128}", "orderId": r"[0-9]{1,20}",
                    "langfuseTraceId": r"[a-f0-9]{32}", "promptRequestId": r"[a-f0-9-]{36}"}
        if key in patterns and re.fullmatch(patterns[key], str(value)):
            self.links[key] = str(value)

    def finish(self):
        with self.lock:
            if self.closed:
                return None
            self.closed = True
            for run_id in list(self.active):
                self._end(run_id,'incomplete')
        route = self.route if self.route in {"direct","lightweight","standard_quote","sandbox","resume"} else "unclassified"
        status = self.outcome if self.outcome in {"success","failure","interrupted","cancelled","rejected"} else "failure"
        duration = self.clock()-self.started
        completed_at = datetime.now(timezone.utc).isoformat()
        APPLICATION_DURATION.labels(route,status).observe(duration)
        if self.first_event is not None: FIRST_EVENT.labels(route).observe(self.first_event)
        if self.first_answer is not None: ANSWER_DURATION.labels(route).observe(self.first_answer)
        target = FIRST_ANSWER_TARGETS.get(route)
        if target is not None and status in {"success", "failure"}:
            met = self.first_answer is not None and self.first_answer <= target
            FIRST_ANSWER_TARGET.labels(route, "met" if met else "missed").inc()
        usage = self.usage.result()
        for group in usage["byModel"]:
            # Runtime models are a finite server-owned set; unknown provider names collapse.
            model = group["model"] if group["model"] in {"deepseek-flash","deepseek-chat"} else "other"
            MODEL_TOKENS.labels(model,"input").inc(group["inputTokens"])
            MODEL_TOKENS.labels(model,"output").inc(group["outputTokens"])
            MODEL_CALLS.labels(model,"known").inc(group["usageCalls"])
            MODEL_CALLS.labels(model,"missing").inc(group["modelCalls"]-group["usageCalls"])
        for currency, cost in usage["knownCosts"].items(): MODEL_COST.labels(currency).inc(cost)
        COST_COVERAGE.labels(usage["costState"]).inc()
        # Only bounded explicit fields; never serialize callback arguments or messages.
        return {"requestId":self.request_id,"owner":self.owner,"threadId":self.thread_id,
            "route":route,"taskType":self.task_type,"outcome":status,"durationSeconds":duration,
            "firstEventSeconds":self.first_event,"firstAnswerSeconds":self.first_answer,
            "stages":list(self.intervals),"overlappingStages":True,"links":dict(self.links),"usage":usage,
            "timingVersion":"application-v2","toolErrors":self.tool_errors,"completedAt":completed_at}


class DiagnosticStore:
    def __init__(self, storage, *, capacity=256, retention_days=7, max_records=100000):
        self.storage = storage
        self.queue = asyncio.Queue(maxsize=capacity)
        self._prune_due = 0
        self.retention_days, self.max_records = retention_days, max_records
        self.task = None
        self._waiting = set()
        self._outbox = usage_outbox.outbox_path(storage)
        self._recovery = None

    def start(self):
        self.task = asyncio.create_task(self._run())
        if self._outbox is not None:
            self._recovery = asyncio.create_task(self._recover_usage())

    async def _recover_usage(self):
        # Read without holding a SQLite transaction across a network operation.
        # A second worker or a restart can repeat the batch after a lost acknowledgement.
        while True:
            try:
                batch = await asyncio.to_thread(usage_outbox.pending_batch, self._outbox, 32)
                if batch:
                    async with asyncio.timeout(5), self.storage.cursor(transaction=True) as cur:
                        await diagnostic_rollups.lock_counters(cur)
                        for completed, summary in batch:
                            await diagnostic_rollups.record(cur, summary, completed)
                    await asyncio.to_thread(usage_outbox.acknowledge, self._outbox, batch)
                    DIAGNOSTIC_WRITES.labels("metering_replayed").inc(len(batch))
                    continue
            except Exception:
                DIAGNOSTIC_WRITES.labels("replay_failed").inc()
            await asyncio.sleep(15)

    def submit(self, summary):
        if not summary or not summary.get("owner"):
            return
        try:
            self.queue.put_nowait(summary)
        except asyncio.QueueFull:
            # Only slow down producers after streaming has finished. Keep a strong
            # reference until the put or the independent metering write finishes.
            DIAGNOSTIC_WRITES.labels("backpressure").inc()
            task = asyncio.create_task(self._wait_for_space(summary))
            self._waiting.add(task)
            task.add_done_callback(self._waiting.discard)
            return task

    async def _wait_for_space(self, summary):
        try:
            async with asyncio.timeout(1):
                await self.queue.put(summary)
        except TimeoutError:
            try:
                await self._meter_only(summary)
            except asyncio.CancelledError:
                await self._missing(summary)
                raise
        except asyncio.CancelledError:
            await self._missing(summary)
            raise

    async def _missing(self, *summaries):
        if self._outbox is not None:
            try:
                await asyncio.to_thread(usage_outbox.enqueue, self._outbox, summaries)
                DIAGNOSTIC_WRITES.labels("metering_deferred").inc(len(summaries))
                return
            except Exception:
                DIAGNOSTIC_WRITES.labels("outbox_failed").inc(len(summaries))
        for summary in summaries:
            stamp = summary.get("completedAt")
            mark_usage_gap(self.storage, summary["owner"],
                           datetime.fromisoformat(stamp) if stamp else datetime.now(timezone.utc))
        DIAGNOSTIC_WRITES.labels("metering_gap").inc(len(summaries))

    async def _meter_only(self, summary):
        # A lost commit acknowledgement is safe to replay: record() claims the
        # request ID in the same transaction as its counters.
        try:
            stamp = summary.get("completedAt")
            completed = datetime.fromisoformat(stamp).astimezone(timezone.utc).replace(tzinfo=None) if stamp else None
            async with asyncio.timeout(3), self.storage.cursor(transaction=True) as cur:
                await diagnostic_rollups.lock_counters(cur)
                await diagnostic_rollups.record(cur, summary, completed)
            DIAGNOSTIC_WRITES.labels("metered_only").inc()
        except Exception:
            await self._missing(summary)

    async def persist(self, summary=None):
        async with self.storage.cursor(transaction=True) as cur:
            # Transaction-scoped mutex survives until commit and cannot leak on cancellation.
            await diagnostic_rollups.lock_counters(cur)
            if summary:
                completed_at = summary.get("completedAt")
                completed_at = (datetime.fromisoformat(completed_at).astimezone(timezone.utc).replace(tzinfo=None)
                                if completed_at else None)
                await cur.execute("INSERT IGNORE INTO agent_request_diagnostics(request_id,owner_user_id,thread_id,route,outcome,duration_seconds,summary_json,created_at) VALUES(%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,UTC_TIMESTAMP(6)))",
                    (summary["requestId"],summary["owner"],summary.get("threadId"),summary["route"],summary["outcome"],summary["durationSeconds"],json.dumps(summary,ensure_ascii=False),completed_at))
                if cur.rowcount:
                    await diagnostic_rollups.record(cur, summary, completed_at)
            if not summary or self._prune_due <= time.monotonic():
                await diagnostic_rollups.prune(cur)
                self._prune_due = time.monotonic() + 60
            while True:
                await cur.execute("DELETE FROM agent_request_diagnostics WHERE created_at<UTC_TIMESTAMP(6)-INTERVAL %s DAY LIMIT 1000", (self.retention_days,))
                DIAGNOSTIC_WRITES.labels("expired").inc(cur.rowcount)
                if cur.rowcount < 1000:
                    break
            await cur.execute("SELECT COUNT(*) AS n FROM agent_request_diagnostics")
            excess = max(0,(await cur.fetchone())["n"]-self.max_records)
            if excess:
                await cur.execute("DELETE FROM agent_request_diagnostics ORDER BY created_at,request_id LIMIT %s",(excess,))
                DIAGNOSTIC_WRITES.labels("evicted_capacity").inc(cur.rowcount)

    async def _run(self):
        while True:
            try:
                summary = await asyncio.wait_for(self.queue.get(), timeout=60)
            except TimeoutError:
                try:
                    async with asyncio.timeout(3): await self.persist()
                except Exception:
                    DIAGNOSTIC_WRITES.labels("cleanup_failed").inc()
                continue
            try:
                for attempt in range(2):
                    try:
                        async with asyncio.timeout(3): await self.persist(summary)
                        DIAGNOSTIC_WRITES.labels("stored").inc()
                        break
                    except Exception:
                        if attempt:
                            DIAGNOSTIC_WRITES.labels("failed").inc()
                            await self._meter_only(summary)
                        else:
                            await asyncio.sleep(.1)
            except asyncio.CancelledError:
                await self._missing(summary)
                raise
            finally:
                self.queue.task_done()

    async def close(self):
        if self._waiting:
            await asyncio.gather(*self._waiting, return_exceptions=True)
        try:
            async with asyncio.timeout(3): await self.queue.join()
        except TimeoutError:
            DIAGNOSTIC_WRITES.labels("shutdown_pending").inc(self.queue.qsize())
            remaining = []
            while not self.queue.empty():
                remaining.append(self.queue.get_nowait())
                self.queue.task_done()
            if remaining:
                await self._missing(*remaining)
        tasks = [task for task in (self.task, self._recovery) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def current_stage(name):
    diagnostic = CURRENT_DIAGNOSTIC.get()
    return diagnostic.stage(name) if diagnostic else __import__('contextlib').nullcontext()
