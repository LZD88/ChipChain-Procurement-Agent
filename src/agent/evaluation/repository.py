"""MySQL persistence for immutable evaluation suites and incremental runs."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import aiomysql

from agent.evaluation.schemas import PublishedSuite
from agent.evaluation.manifest import EvaluationRunManifest, selected_attempts
from agent.evaluation.telemetry import observe_evaluation_run


def evaluation_time(value: datetime | None) -> datetime | None:
    """MySQL DATETIME columns in evaluation_runs are UTC, including historical runs."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _decode(value):
    return value if value is None or isinstance(value, (dict, list)) else json.loads(value)


LEASE_RECOVERY_DELAYS_SECONDS = (30, 60)


class EvaluationConflictError(RuntimeError):
    pass


class EvaluationRepository:
    def __init__(self, storage):
        self.storage = storage

    async def _require_legacy_write(self, cur, run_id):
        raise EvaluationConflictError("queued evidence writes require a live worker claim")

    async def publish(self, published: PublishedSuite, *, now=None) -> None:
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        suite = published.suite
        try:
            async with self.storage.cursor(transaction=True) as cur:
                await cur.execute(
                    "INSERT INTO evaluation_suite_versions "
                    "(suite_id,version,owner_user_id,title,content_fingerprint,suite_json,published_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (suite.suiteId, published.version, suite.owner, suite.title,
                     published.contentFingerprint, _json(suite.model_dump()), now),
                )
        except aiomysql.IntegrityError as exc:
            raise EvaluationConflictError("evaluation suite version is immutable") from exc

    async def get_suite(self, suite_id: str, version: int):
        async with self.storage.cursor() as cur:
            await cur.execute(
                "SELECT * FROM evaluation_suite_versions WHERE suite_id=%s AND version=%s",
                (suite_id, version),
            )
            row = await cur.fetchone()
        if not row:
            return None
        return {**row, "suite": _decode(row["suite_json"])}

    async def list_suites(self, *, page: int = 1, size: int = 20, for_catalog: bool = False):
        if page < 1 or size < 1 or size > 100:
            raise ValueError("invalid evaluation suite pagination")
        # Historical runs still need their immutable snapshots. Only the picker excludes them.
        fields = "suite_id,version,owner_user_id,title,content_fingerprint,published_at"
        where = ""
        if for_catalog:
            fields += ",suite_json"
            where = "WHERE suite_id NOT LIKE 'wb-%%' AND suite_id NOT LIKE 'replay-%%' "
        async with self.storage.cursor() as cur:
            await cur.execute(
                f"SELECT {fields} FROM evaluation_suite_versions {where}"
                "ORDER BY published_at DESC,suite_id,version DESC "
                "LIMIT %s OFFSET %s",
                (size, (page - 1) * size),
            )
            rows = list(await cur.fetchall())
        if for_catalog:
            for row in rows:
                row["suite"] = _decode(row.pop("suite_json"))
        return rows

    async def create_run(self, *, run_id, suite_id, suite_version, requested_by,
                         execution_mode, manifest, now=None):
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        validated_manifest = (
            manifest if isinstance(manifest, EvaluationRunManifest)
            else EvaluationRunManifest.model_validate(manifest)
        )
        if (validated_manifest.suiteId != suite_id
                or validated_manifest.suiteVersion != suite_version
                or validated_manifest.executionMode != execution_mode):
            raise ValueError("evaluation manifest does not match queued run")
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute(
                "INSERT INTO evaluation_runs "
                "(run_id,suite_id,suite_version,requested_by,execution_mode,status,manifest_json,created_at) "
                "VALUES (%s,%s,%s,%s,%s,'QUEUED',%s,%s)",
                (run_id, suite_id, suite_version, requested_by, execution_mode,
                 _json({**validated_manifest.model_dump(mode="json"),
                        "manifestFingerprint": validated_manifest.fingerprint()}), now),
            )

    async def list_runs(self, *, page: int = 1, size: int = 20, suite_id: str | None = None):
        if page < 1 or size < 1 or size > 100:
            raise ValueError("invalid evaluation run pagination")
        where, parameters = "", []
        if suite_id:
            where, parameters = " WHERE suite_id=%s", [suite_id]
        parameters.extend((size, (page - 1) * size))
        async with self.storage.cursor() as cur:
            await cur.execute(
                "SELECT run_id,suite_id,suite_version,requested_by,execution_mode,status,"
                "created_at,started_at,finished_at,cancel_requested_at,manifest_json FROM evaluation_runs" + where +
                " ORDER BY created_at DESC,run_id LIMIT %s OFFSET %s",
                tuple(parameters),
            )
            return list(await cur.fetchall())

    async def write_case(self, **kwargs):
        raise EvaluationConflictError("use atomic persist_execution with a live worker claim")

    async def write_assertion(self, **kwargs):
        raise EvaluationConflictError("use atomic persist_execution with a live worker claim")

    async def finish_run(self, run_id, *, status, result=None, claim_token=None, now=None):
        if not claim_token:
            raise EvaluationConflictError("queued evidence writes require a live worker claim")
        return await self.persist_execution(run_id, claim_token, status=status, report=result)

    async def request_cancel(self, run_id: str, *, now=None):
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute(
                "UPDATE evaluation_runs SET cancel_requested_at=%s,finished_at=IF(status='QUEUED',%s,finished_at),status=IF(status='QUEUED','CANCELLED',status) "
                "WHERE run_id=%s AND status IN ('QUEUED','RUNNING') AND cancel_requested_at IS NULL",
                (now, now, run_id),
            )
            return cur.rowcount == 1

    async def set_baseline(self, *, suite_id, execution_mode, run_id, selected_by, now=None):
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute(
                "SELECT run_id FROM evaluation_baselines WHERE suite_id=%s AND execution_mode=%s FOR UPDATE",
                (suite_id, execution_mode),
            )
            previous = await cur.fetchone()
            await cur.execute(
                "INSERT INTO evaluation_baselines "
                "(suite_id,execution_mode,run_id,selected_by,selected_at) "
                "SELECT suite_id,execution_mode,run_id,%s,%s FROM evaluation_runs "
                "WHERE run_id=%s AND suite_id=%s AND execution_mode=%s AND status='COMPLETED' "
                "AND JSON_EXTRACT(manifest_json,'$.retry') IS NULL "
                "ON DUPLICATE KEY UPDATE run_id=VALUES(run_id),selected_by=VALUES(selected_by),"
                "selected_at=VALUES(selected_at)",
                (selected_by, now, run_id, suite_id, execution_mode),
            )
            if cur.rowcount < 1:
                raise ValueError("baseline run must be a compatible completed run")
            await cur.execute(
                "INSERT INTO evaluation_audit_events "
                "(actor_user_id,action,resource_type,resource_id,outcome,metadata_json,created_at) "
                "VALUES (%s,'BASELINE_SET','EVALUATION_SUITE',%s,'SUCCESS',%s,%s)",
                (selected_by, suite_id, _json({
                    "executionMode": execution_mode,
                    "previousRunId": previous.get("run_id") if previous else None,
                    "newRunId": run_id,
                }), now),
            )

    async def get_run(self, run_id: str):
        async with self.storage.cursor() as cur:
            await cur.execute("SELECT * FROM evaluation_runs WHERE run_id=%s", (run_id,))
            row = await cur.fetchone()
        if not row:
            return None
        return {**row, "manifest": _decode(row["manifest_json"]), "result": _decode(row.get("result_json"))}

    async def get_report(self, run_id: str):
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute("SELECT *,UTC_TIMESTAMP(6) AS report_at FROM evaluation_runs WHERE run_id=%s FOR SHARE", (run_id,))
            row = await cur.fetchone()
            if row is None:
                return None
            run = {**row, "manifest": _decode(row["manifest_json"]), "result": _decode(row.get("result_json"))}
            generation = run["execution_generation"]
            retry_at = run.get("retry_not_before")
            previous_attempt = None
            if generation:
                await cur.execute(
                    "SELECT metadata_json FROM evaluation_audit_events WHERE resource_type='EVALUATION_RUN' "
                    "AND resource_id=%s AND action='EXECUTION_RECOVER' AND outcome='INCOMPLETE' "
                    "ORDER BY created_at DESC,audit_id DESC LIMIT 1",
                    (run_id,),
                )
                recovery = await cur.fetchone()
                if recovery:
                    previous_attempt = _decode(recovery["metadata_json"])
            await cur.execute(
                "SELECT * FROM evaluation_cases WHERE run_id=%s AND execution_generation=%s "
                "ORDER BY scenario_id,repetition",
                (run_id, generation),
            )
            case_rows = list(await cur.fetchall())
            await cur.execute(
                "SELECT * FROM evaluation_assertion_results WHERE run_id=%s AND execution_generation=%s "
                "ORDER BY scenario_id,repetition,assertion_index",
                (run_id, generation),
            )
            assertion_rows = list(await cur.fetchall())
        if retry_at is not None:
            previous_attempt = previous_attempt or {"generation": generation, "leaseExpirations": generation}
            previous_attempt.setdefault("completedSamples", len(case_rows))
            case_rows, assertion_rows = [], []
        assertions: dict[tuple[str, int], list[dict]] = {}
        for row in assertion_rows:
            assertions.setdefault((row["scenario_id"], row["repetition"]), []).append({
                "index": row["assertion_index"],
                "type": row["assertion_type"],
                "status": row["status"],
                "expected": _decode(row.get("expected_json")),
                "actual": _decode(row.get("actual_json")),
                "diagnostic": row.get("diagnostic"),
            })
        cases = []
        for row in case_rows:
            cases.append({
                "scenarioId": row["scenario_id"],
                "repetition": row["repetition"],
                "status": row["status"],
                "input": _decode(row.get("input_json")),
                "result": _decode(row.get("output_json")),
                "diagnostic": _decode(row.get("diagnostic_json")),
                "durationMs": row.get("duration_ms"),
                "assertions": assertions.get((row["scenario_id"], row["repetition"]), []),
            })
        aggregate = run.get("result") or {}
        suite_row = await self.get_suite(run["suite_id"], run["suite_version"])
        expected = sum(s.get("repetitions", 1) for s in (suite_row or {}).get("suite", {}).get("scenarios", []) if s["executionMode"] == run["execution_mode"])
        if run["manifest"].get("retry"):
            expected = len(run["manifest"]["retry"]["samples"])
        return {
            "runId": run["run_id"],
            "suiteId": run["suite_id"],
            "suiteVersion": run["suite_version"],
            "executionMode": run["execution_mode"],
            "status": run["status"],
            **({"executionGeneration": generation} if generation else {}),
            "incomplete": run["status"] != "COMPLETED",
            "manifest": run["manifest"],
            "metrics": aggregate.get("metrics", []),
            "aggregate": aggregate,
            "cases": cases,
            "createdAt": evaluation_time(run.get("created_at")),
            "startedAt": evaluation_time(run.get("started_at")),
            "finishedAt": evaluation_time(run.get("finished_at")),
            "cancelRequestedAt": evaluation_time(run.get("cancel_requested_at")),
            **({"retryNotBefore": retry_at.replace(tzinfo=timezone.utc), "waitingRetry": retry_at > run["report_at"]}
               if retry_at is not None and run["status"] == "QUEUED" else {}),
            **({"previousAttempt": {
                key: previous_attempt[key] for key in ("generation", "leaseExpirations", "completedSamples")
                if key in previous_attempt
            }} if previous_attempt else {}),
            "progress": {"completed": len(cases), "total": expected},
        }

    async def retry_history(self, run_id: str, *, limit: int = 20) -> list[dict]:
        # Look up links by indexed source id. Never mutate the frozen source or its export fingerprint.
        async with self.storage.cursor() as cur:
            await cur.execute("""
                SELECT r.run_id AS runId,r.status,r.created_at AS createdAt,
                       CAST(JSON_EXTRACT(a.metadata_json,'$.count') AS UNSIGNED) AS sampleCount
                FROM evaluation_audit_events a
                JOIN evaluation_runs r ON r.run_id=JSON_UNQUOTE(JSON_EXTRACT(a.metadata_json,'$.childRunId'))
                WHERE a.resource_type='EVALUATION_RUN' AND a.resource_id=%s AND a.action='RETRY_FAILED'
                ORDER BY a.created_at DESC,a.audit_id DESC LIMIT %s
                """, (run_id, limit))
            return [{**row, "createdAt": evaluation_time(row["createdAt"])} for row in await cur.fetchall()]

    async def get_baseline(self, *, suite_id: str, execution_mode: str):
        async with self.storage.cursor() as cur:
            await cur.execute(
                "SELECT * FROM evaluation_baselines WHERE suite_id=%s AND execution_mode=%s",
                (suite_id, execution_mode),
            )
            return await cur.fetchone()

    async def record_audit(self, *, actor_user_id: str | None, action: str,
                           resource_type: str, resource_id: str | None,
                           outcome: str, metadata: dict | None = None, now=None):
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute(
                "INSERT INTO evaluation_audit_events "
                "(actor_user_id,action,resource_type,resource_id,outcome,metadata_json,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (actor_user_id, action, resource_type, resource_id, outcome,
                 _json(metadata or {}), now),
            )

    async def claim_next_run(self, *, worker_id: str, lease_seconds: int = 60, now=None):
        # Serialize queue admission across worker processes, then commit before unlock.
        async with self.storage.cursor() as guard:
            await guard.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':evaluation-claim'),5) AS acquired")
            if not (await guard.fetchone())["acquired"]:
                return None
            try:
                return await self._claim_next_run(worker_id=worker_id, lease_seconds=lease_seconds, now=now)
            finally:
                await guard.execute("SELECT RELEASE_LOCK(CONCAT(DATABASE(),':evaluation-claim'))")

    async def _claim_next_run(self, *, worker_id: str, lease_seconds: int = 60, now=None):
        if not worker_id or lease_seconds < 5 or lease_seconds > 3600:
            raise ValueError("invalid evaluation worker lease")
        async with self.storage.cursor(transaction=True) as cur:
            if now is None:
                await cur.execute("SELECT UTC_TIMESTAMP(6) AS stamp")
                now = (await cur.fetchone())['stamp']
            lease_expires = now + timedelta(seconds=lease_seconds)
            await cur.execute(
                "SELECT run_id FROM evaluation_runs WHERE status='QUEUED' "
                "AND cancel_requested_at IS NULL AND (retry_not_before IS NULL OR retry_not_before<=%s) "
                "AND (execution_mode NOT IN ('prompt-candidate','experiment') OR NOT EXISTS "
                "(SELECT 1 FROM evaluation_runs active WHERE active.execution_mode IN ('prompt-candidate','experiment') AND active.status='RUNNING')) "
                "ORDER BY created_at,run_id LIMIT 1 FOR UPDATE SKIP LOCKED",
                (now,),
            )
            row = await cur.fetchone()
            if not row:
                return None
            await cur.execute(
                "UPDATE evaluation_runs SET status='RUNNING',lease_owner=%s,lease_expires_at=%s,"
                "started_at=%s,execution_generation=execution_generation+1,finished_at=NULL,retry_not_before=NULL "
                "WHERE run_id=%s AND status='QUEUED'",
                (worker_id, lease_expires, now, row["run_id"]),
            )
            if cur.rowcount != 1:
                return None
            await cur.execute("INSERT INTO evaluation_audit_events(actor_user_id,action,resource_type,resource_id,outcome,metadata_json,created_at) SELECT requested_by,'EXECUTION_CLAIM','EVALUATION_RUN',run_id,'SUCCESS',JSON_OBJECT('generation',execution_generation),UTC_TIMESTAMP(6) FROM evaluation_runs WHERE run_id=%s", (row["run_id"],))
            return row["run_id"]

    async def renew_lease(self, run_id: str, *, worker_id: str, lease_seconds: int = 60, now=None):
        if not worker_id or not 5 <= lease_seconds <= 3600:
            raise ValueError('invalid evaluation worker lease')
        async with self.storage.cursor(transaction=True) as cur:
            if now is None:
                await cur.execute("SELECT UTC_TIMESTAMP(6) AS stamp")
                now = (await cur.fetchone())['stamp']
            await cur.execute(
                "UPDATE evaluation_runs SET lease_expires_at=%s WHERE run_id=%s "
                "AND status='RUNNING' AND lease_owner=%s AND cancel_requested_at IS NULL AND lease_expires_at>%s",
                (now + timedelta(seconds=lease_seconds), run_id, worker_id, now),
            )
            return cur.rowcount == 1

    async def persist_candidate(self, run_id, claim_token, **kwargs):
        # Compatibility entry point; ownership is identical for every execution mode.
        return await self.persist_execution(run_id, claim_token, **kwargs)

    async def _require_complete(self, cur, active):
        await cur.execute("SELECT suite_json FROM evaluation_suite_versions WHERE suite_id=%s AND version=%s", (active['suite_id'],active['suite_version']))
        suite = _decode((await cur.fetchone())['suite_json'])
        declared = _decode(active['manifest_json']).get('repetitionCount')
        if any(s.get('repetitions',1)!=declared for s in suite['scenarios'] if s['executionMode']==active['execution_mode']):
            raise EvaluationConflictError('manifest repetition count disagrees with execution suite')
        expected = {(s['id'],r):s for s in suite['scenarios'] if s['executionMode']==active['execution_mode'] for r in range(1,s.get('repetitions',1)+1)}
        selected = selected_attempts(_decode(active["manifest_json"]))
        if selected is not None:
            if not selected.issubset(expected):
                raise EvaluationConflictError("重跑样本不属于原套件")
            expected = {key: expected[key] for key in selected}
        await cur.execute("SELECT scenario_id,repetition,status FROM evaluation_cases WHERE run_id=%s AND execution_generation=%s", (active['run_id'],active['execution_generation']))
        rows = list(await cur.fetchall())
        if not expected or {(r['scenario_id'],r['repetition']) for r in rows} != set(expected) or any(r['status'] not in {'PASSED','FAILED','TIMED_OUT','SETUP_ERROR','DEPENDENCY_ERROR'} for r in rows):
            raise EvaluationConflictError('current execution generation has incomplete cases')
        await cur.execute("SELECT scenario_id,repetition,assertion_index,assertion_type,status,expected_json FROM evaluation_assertion_results WHERE run_id=%s AND execution_generation=%s", (active['run_id'],active['execution_generation']))
        actual = {(r['scenario_id'],r['repetition'],r['assertion_index']):r for r in await cur.fetchall()}
        wanted = {(sid,rep,i):a for (sid,rep),s in expected.items() for i,a in enumerate(s['assertions'])}
        if set(actual)!=set(wanted) or any(actual[k]['assertion_type']!=a['type'] or _decode(actual[k]['expected_json'])!=a['expected'] or actual[k]['status'] not in {'PASSED','FAILED','ERROR','SKIPPED','NOT_EVALUATED'} for k,a in wanted.items()):
            raise EvaluationConflictError('current execution generation has incomplete assertions')

    async def persist_execution(self, run_id, claim_token, *, case=None, report=None, status=None):
        """Atomically fence a case plus assertions, or freeze one complete generation."""
        if not claim_token:
            raise EvaluationConflictError('worker claim required')
        if status is not None and status not in {'COMPLETED','FAILED','PARTIAL','CANCELLED','TIMED_OUT'}:
            raise ValueError('invalid evaluation terminal status')
        observation = None
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute("SELECT * FROM evaluation_runs WHERE run_id=%s AND status='RUNNING' AND finished_at IS NULL AND lease_owner=%s AND lease_expires_at>UTC_TIMESTAMP(6) FOR UPDATE", (run_id,claim_token))
            active = await cur.fetchone()
            if not active:
                raise EvaluationConflictError('worker claim expired or evidence already frozen')
            generation = active['execution_generation']
            if active['cancel_requested_at'] is not None:
                status,report,case = 'CANCELLED',{'incomplete':True,'reason':'cancelled'},None
            if case:
                selection = _decode(active["manifest_json"]).get("retry")
                if selection and not any(
                    (item["scenarioId"], item["repetition"]) == (case["scenarioId"], case.get("repetition", 1))
                    for item in selection["samples"]
                ):
                    raise EvaluationConflictError("不允许写入未选中的重跑样本")
                await cur.execute("INSERT INTO evaluation_cases(run_id,scenario_id,repetition,status,input_json,output_json,diagnostic_json,duration_ms,created_at,finished_at,execution_generation) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),%s) ON DUPLICATE KEY UPDATE status=VALUES(status),input_json=VALUES(input_json),output_json=VALUES(output_json),diagnostic_json=VALUES(diagnostic_json),duration_ms=VALUES(duration_ms),finished_at=VALUES(finished_at),execution_generation=VALUES(execution_generation)",
                    (run_id,case['scenarioId'],case.get('repetition',1),case['status'],_json(case.get('input',{'fixture':case['scenarioId']})),_json(case.get('result')),_json(case.get('diagnostic')),case.get('durationMs'),generation))
                await cur.execute("DELETE FROM evaluation_assertion_results WHERE run_id=%s AND scenario_id=%s AND repetition=%s", (run_id,case['scenarioId'],case.get('repetition',1)))
                for i,a in enumerate(case.get('assertions',[])):
                    await cur.execute("INSERT INTO evaluation_assertion_results(run_id,scenario_id,repetition,assertion_index,assertion_type,status,expected_json,actual_json,diagnostic,execution_generation) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (run_id,case['scenarioId'],case.get('repetition',1),i,a['type'],a['status'],_json(a.get('expected')),_json(a.get('actual')),a.get('diagnostic'),generation))
            if status:
                if status=='COMPLETED':
                    await self._require_complete(cur,active)
                await cur.execute("UPDATE evaluation_runs SET status=%s,result_json=%s,finished_at=UTC_TIMESTAMP(6),lease_owner=NULL,lease_expires_at=NULL WHERE run_id=%s",(status,_json(report or {}),run_id))
                await cur.execute("SELECT UTC_TIMESTAMP(6) AS stamp")
                stamp=(await cur.fetchone())['stamp']
                observation={'execution_mode':active['execution_mode'],'status':status,'environment':_decode(active['manifest_json'])['environment'],'duration_seconds':max(0,(stamp-(active['started_at'] or active['created_at'])).total_seconds())}
        if observation:
            try: observe_evaluation_run(**observation)
            except (KeyError,TypeError,ValueError): pass
        return status!='CANCELLED'

    async def recover_expired_leases(self, *, now: datetime | None = None, limit: int = 100) -> list[str]:
        if not 1 <= limit <= 1000:
            raise ValueError("invalid lease recovery limit")
        async with self.storage.cursor(transaction=True) as cur:
            if now is None:
                await cur.execute("SELECT UTC_TIMESTAMP(6) AS stamp")
                now = (await cur.fetchone())["stamp"]
            await cur.execute(
                "SELECT run_id, execution_generation, cancel_requested_at FROM evaluation_runs "
                "WHERE status='RUNNING' AND lease_expires_at<=%s "
                "ORDER BY lease_expires_at,run_id LIMIT %s FOR UPDATE SKIP LOCKED",
                (now, limit),
            )
            rows = await cur.fetchall()
            for row in rows:
                # Every new claim increments the generation. A run only requeues after a lease loss.
                expirations = max(1, row["execution_generation"])
                retry_at = None
                if row["cancel_requested_at"] is not None:
                    status, reason = "CANCELLED", "cancelled"
                elif expirations > len(LEASE_RECOVERY_DELAYS_SECONDS):
                    status, reason = "FAILED", "worker_lease_retry_exhausted"
                else:
                    status, reason = "QUEUED", "worker_lease_expired"
                    retry_at = now + timedelta(seconds=LEASE_RECOVERY_DELAYS_SECONDS[expirations - 1])

                result = {"incomplete": True, "reason": reason, "leaseExpirations": expirations}
                metadata = {**result, "generation": row["execution_generation"]}
                if retry_at is not None:
                    await cur.execute(
                        "SELECT COUNT(*) AS total FROM evaluation_cases WHERE run_id=%s AND execution_generation=%s",
                        (row["run_id"], row["execution_generation"]),
                    )
                    metadata["completedSamples"] = (await cur.fetchone())["total"]
                await cur.execute(
                    "UPDATE evaluation_runs SET status=%s,finished_at=%s,retry_not_before=%s,"
                    "lease_owner=NULL,lease_expires_at=NULL,result_json=%s WHERE run_id=%s",
                    (status, None if retry_at is not None else now, retry_at, _json(result), row["run_id"]),
                )
                await cur.execute(
                    "INSERT INTO evaluation_audit_events(actor_user_id,action,resource_type,resource_id,outcome,metadata_json,created_at) "
                    "SELECT requested_by,'EXECUTION_RECOVER','EVALUATION_RUN',run_id,%s,%s,%s "
                    "FROM evaluation_runs WHERE run_id=%s",
                    ("INCOMPLETE" if retry_at is not None else status,
                     _json(metadata), now, row["run_id"]),
                )
            return [row["run_id"] for row in rows]

    async def cancellation_requested(self, run_id: str, *, worker_id: str | None = None) -> bool:
        async with self.storage.cursor() as cur:
            if worker_id:
                await cur.execute(
                    "SELECT cancel_requested_at FROM evaluation_runs WHERE run_id=%s "
                    "AND status='RUNNING' AND lease_owner=%s",
                    (run_id, worker_id),
                )
            else:
                await cur.execute(
                    "SELECT cancel_requested_at FROM evaluation_runs WHERE run_id=%s",
                    (run_id,),
                )
            row = await cur.fetchone()
        return bool(row and row.get("cancel_requested_at") is not None)
