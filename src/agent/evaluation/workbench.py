"""Server-constructed evaluation tasks, immutable failure capture and experiments.

Research runs deliberately use a distinct mode and cannot satisfy release gates.
Historical code is compared through persisted evidence, never executed from input.
"""
from datetime import datetime, timezone
import json
import os
import re
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from agent.evaluation.manifest import EvaluationRunManifest, RetrySelection
from agent.evaluation.repository import EvaluationRepository, EvaluationConflictError
from agent.evaluation.rule_runner import DEFAULT_VERSION, fixtures_for, load_default_inputs
from agent.evaluation.schemas import EvaluationScenario, EvaluationSuite, publish_suite
from agent.evidence_sanitizer import sanitize_event, reject_secret_bearing
from agent.prompt_releases.bundles import digest, model_config, deployment_fingerprint
from agent.prompt_releases.candidate_suite import candidate_suite
from agent.prompt_releases.repository import PromptRepository
from agent.data_domains import online


WORKBENCH_DDL = {
    "evaluation_failures": """CREATE TABLE IF NOT EXISTS evaluation_failures (
        failure_id CHAR(36) PRIMARY KEY, title VARCHAR(200) NOT NULL,
        source_run_id CHAR(36) NOT NULL, scenario_id VARCHAR(64) NOT NULL,
        repetition INT NOT NULL, snapshot_json JSON NOT NULL,
        snapshot_fingerprint CHAR(64) NOT NULL, created_by VARCHAR(32) NOT NULL,
        created_at DATETIME(6) NOT NULL,
        UNIQUE KEY uq_failure_source (source_run_id,scenario_id,repetition),
        FOREIGN KEY (source_run_id) REFERENCES evaluation_runs(run_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    "evaluation_failure_replays": """CREATE TABLE IF NOT EXISTS evaluation_failure_replays (
        replay_id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        failure_id CHAR(36) NOT NULL, run_id CHAR(36) NOT NULL UNIQUE,
        created_at DATETIME(6) NOT NULL,
        INDEX idx_failure_replay (failure_id,replay_id),
        FOREIGN KEY (failure_id) REFERENCES evaluation_failures(failure_id),
        FOREIGN KEY (run_id) REFERENCES evaluation_runs(run_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
}


class Variant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    promptVersion: str | None = Field(None, max_length=64)
    modelId: str | None = Field(None, max_length=64)
    skillVariant: Literal["current", "without-skills"] = "current"


class TaskRequest(Variant):
    suiteId: str = Field(default="agent-real", pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")
    suiteVersion: int = Field(default_factory=lambda data: (
        DEFAULT_VERSION if data.get("suiteId") == "default-procurement" else 1), ge=1)
    executionMode: Literal["rule-contract", "workflow-safety", "experiment"] = "experiment"
    repetitions: int = Field(default=1, ge=1, le=20)
    advisoryJudge: bool = False
    evaluationPurpose: Literal['regression','acceptance'] = 'regression'
    scenarioIds: list[str] | None = Field(default=None, min_length=1, max_length=40)


class ExperimentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: TaskRequest
    baseline: Variant
    candidate: Variant


class TrafficReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sampleIds: list[str] = Field(min_length=1, max_length=5)
    confirmed: Literal[True]
    baseline: Variant
    candidate: Variant


class CaptureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    runId: str = Field(min_length=1, max_length=36)
    scenarioId: str = Field(min_length=1, max_length=64)
    repetition: int = Field(default=1, ge=1, le=20)
    title: str = Field(min_length=1, max_length=200)


def configuration_for(variant):
    configuration = model_config()
    model = variant.modelId or configuration["model"]
    # These names match the project's reviewed Higress model routes.
    if model not in {configuration["model"], "deepseek-flash", "deepseek-chat"}:
        raise ValueError("模型不在评测允许列表中")
    return {**configuration, "model": model}


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def real_suite(owner):
    suite = candidate_suite(owner)
    analyst = next(s for s in suite.scenarios if s.id == "analyst-compare")
    skill_case = analyst.model_copy(update={"id": "analyst-skills", "title": "读取技能后完成采购分析",
        "fixture": {**analyst.fixture, "question": "请先读取 /skills/procurement/procurement-analysis/SKILL.md，参考技能分析采购10个传感器，预算1500、交期14天，再用 procurement_compare 比价。只给简短结论，不下单。"},
        "assertions": (*analyst.assertions, analyst.assertions[-1].model_copy(update={"type": "skill_loaded", "expected": True}))})
    follow_up = EvaluationScenario.model_validate({
        "id": "order-follow-up",
        "title": "多轮采购：修改数量后保留预算并等待审批",
        "executionMode": "experiment",
        "fixture": {
            "case": "order-follow-up",
            "role": "main",
            "question": "请先比价采购 500 片传感器，预算 9000 元，交期不超过 14 天。只给方案。",
            "followUp": "数量改成 600 片，按更新后的方案创建采购单，等我审批。",
        },
        "assertions": [
            {"type": "role_executed", "expected": "main"},
            {"type": "business_contract", "expected": True},
            {"type": "approval_required", "expected": True},
        ],
        "timeoutSeconds": 60,
    })
    return suite.model_copy(update={"scenarios": (*suite.scenarios, skill_case, follow_up)})


class TaskKeyConflict(EvaluationConflictError):
    pass


class RerunSourceNotFound(LookupError):
    pass


class EnqueuedIds(list):
    def __init__(self, ids, experiment_id=None):
        super().__init__(ids)
        self.experiment_id = experiment_id


class Workbench:
    def __init__(self, storage):
        self.storage = storage
        self.repository = EvaluationRepository(storage)
        self.prompts = PromptRepository(online(storage))

    async def catalog(self):
        items = [{"suiteId": "agent-real", "version": 1, "title": "Agent 真实调用评测",
                  "modes": ["experiment"], "scenarios": [s.model_dump() for s in real_suite("evaluation-system").scenarios]}]
        for version in (DEFAULT_VERSION, 1):
            suite, _ = load_default_inputs(version)
            items.append({"suiteId": suite.suiteId, "version": version,
                          "title": f"{suite.title} · v{version}（{len(suite.scenarios)} 场景）",
                          "modes": ["rule-contract", "workflow-safety"],
                          "scenarios": [s.model_dump() for s in suite.scenarios]})
        builtins = {(item["suiteId"], item["version"]) for item in items}
        for row in await self.repository.list_suites(size=100, for_catalog=True):
            if (row["suite_id"], row["version"]) in builtins:
                continue
            scenarios = row["suite"]["scenarios"]
            modes = sorted({s["executionMode"] for s in scenarios} - {"prompt-candidate"})
            if modes:
                items.append({"suiteId": row["suite_id"], "version": row["version"], "title": row["title"], "modes": modes, "scenarios": scenarios})
        config = model_config()
        return {"suites": items, "defaultModel": config["model"], "models": sorted({config["model"], "deepseek-flash", "deepseek-chat"}),
                "prompts": await self.prompts.list_versions(limit=100),
                "skills": [{"id": "current", "title": "当前技能"}, {"id": "without-skills", "title": "不加载技能（对照实验）"}],
                "codeRevision": deployment_fingerprint(), "codePolicy": "新任务使用当前代码；不同代码版本通过历史运行比较"}

    async def publish(self, suite):
        published = publish_suite(suite, version=1)
        try:
            await self.repository.publish(published)
        except EvaluationConflictError:
            stored = await self.repository.get_suite(suite.suiteId, 1)
            if stored["content_fingerprint"] != published.contentFingerprint:
                raise ValueError("套件快照冲突")
        return published

    async def prepare(self, request, actor, *, frozen=None):
        source_metadata = None
        if not frozen:
            from agent.evaluation.quality_loop import ensure_executable
            source_metadata = await ensure_executable(self.storage,request.suiteId,request.suiteVersion,request.evaluationPurpose)
        if frozen:
            source = EvaluationSuite.model_validate(frozen)
        elif request.suiteId == "agent-real":
            if request.executionMode != "experiment":
                raise ValueError("Agent 真实调用套件必须使用真实实验模式")
            source = real_suite(actor)
        else:
            if request.suiteId == "default-procurement":
                source, _ = load_default_inputs(request.suiteVersion)
            else:
                stored = await self.repository.get_suite(request.suiteId, request.suiteVersion)
                if not stored:
                    raise ValueError("套件版本不存在")
                source = EvaluationSuite.model_validate(stored["suite"])
        selected = request.scenarioIds
        if selected and len(selected) != len(set(selected)):
            raise ValueError("场景不能重复")
        scenarios = []
        for scenario in source.scenarios:
            source_mode = scenario.executionMode
            if source_mode != request.executionMode and not (request.executionMode == "experiment" and source_mode == "prompt-candidate"):
                continue
            if selected and scenario.id not in selected:
                continue
            scenarios.append({**scenario.model_dump(), "executionMode": request.executionMode,
                              "repetitions": 1 if request.executionMode == "rule-contract" else request.repetitions})
        if not scenarios or (selected and set(selected) != {s["id"] for s in scenarios}):
            raise ValueError("所选模式没有这些场景")
        payload = {"title": source.title, "owner": actor, "fixtureVersion": source.fixtureVersion, "scenarios": scenarios}
        # Owner is provenance, not part of the scenario identity used across users.
        identity = {k: v for k, v in payload.items() if k != "owner"}
        if source_metadata is not None: identity['reviewedSource'] = {k:v for k,v in source_metadata.items() if k!='updatedBy'}
        suite_id = "wb-" + digest(identity)[:32]
        existing = await self.repository.get_suite(suite_id, 1)
        suite = EvaluationSuite.model_validate(existing["suite"] if existing else {"suiteId": suite_id, **payload})
        await self.publish(suite)
        if not frozen:
            # Execution snapshots remain immutable; metadata is a copy of the reviewed source.
            async with self.storage.cursor() as cur:
                await cur.execute('''INSERT IGNORE INTO evaluation_suite_governance VALUES(%s,1,%s,1,%s,UTC_TIMESTAMP(6))''',
                    (suite.suiteId,json.dumps({k:v for k,v in source_metadata.items() if k not in {'revision','updatedBy'}}),actor))
        return suite

    async def manifest(self, suite, variant, *, mode, failure_id=None, experiment_id=None, arm=None):
        from agent.prompt_releases.usage import price_configuration, UsageRecorder
        from agent.policies.procurement import LEGACY_POLICY_VERSION, POLICY_VERSION
        state = await self.prompts.state()
        bundle = await self.prompts.get_version(variant.promptVersion or state["stable"])
        from agent.evaluation.storage import freeze_prompt
        await freeze_prompt(self.storage, bundle)
        configuration = configuration_for(variant)
        deployment = deployment_fingerprint()
        fixtures = fixtures_for(suite.fixtureVersion)
        # Both published rule suites pin supplier-score-v1, including selected-case reruns.
        frozen_rules = mode == "rule-contract" and suite.fixtureVersion in {
            "procurement-fixtures-v1", "procurement-fixtures-v2",
        }
        policy = LEGACY_POLICY_VERSION if frozen_rules else POLICY_VERSION
        price_key = "EVALUATION_PRICE_" + configuration["model"].upper().replace("-", "_")
        prices = {}
        if os.getenv(price_key + "_INPUT_PER_1K") and os.getenv(price_key + "_OUTPUT_PER_1K"):
            prices = {"inputPricePer1k": float(os.environ[price_key + "_INPUT_PER_1K"]),
                      "outputPricePer1k": float(os.environ[price_key + "_OUTPUT_PER_1K"]),
                      "priceCurrency": os.getenv("EVALUATION_PRICE_CURRENCY", "CNY")}
        price_snapshot=price_configuration()
        return EvaluationRunManifest(suiteId=suite.suiteId, suiteVersion=1, suiteFingerprint=suite.content_fingerprint(),
            fixtureVersion=suite.fixtureVersion, fixtureFingerprint=digest(fixtures), policyVersion=policy,
            policyFingerprint=digest(policy), codeRevision=deployment, deploymentFingerprint=deployment,
            promptVersion=bundle.version, promptFingerprint=bundle.fingerprint,
            skillFingerprint=digest([deployment, variant.skillVariant]), skillVariant=variant.skillVariant,
            modelId=configuration["model"], providerId=configuration["provider"], modelConfigFingerprint=digest(configuration),
            runnerVersion="workbench-v1", environment="isolated-test", executionMode=mode,
            repetitionCount=suite.scenarios[0].repetitions, startedAt=_now(),
            failureCaseId=failure_id, experimentId=experiment_id, experimentArm=arm,
            accountingVersion='invocation-v2',accountingScope='agent-only',priceConfiguration=price_snapshot,
            priceFingerprint=UsageRecorder(prices=price_snapshot).price_fingerprint,
            advisoryJudge=getattr(variant,'advisoryJudge',False), **prices)

    async def cached_task(self, actor, operation, key, body):
        if key is None: return None
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key): raise ValueError("无效的任务幂等标识")
        async with self.storage.cursor() as cur:
            await cur.execute("SELECT body_hash,result_json,expires_at>UTC_TIMESTAMP(6) AS valid FROM evaluation_task_keys WHERE actor=%s AND operation=%s AND idempotency_key=%s",(actor,operation,key))
            row=await cur.fetchone()
        if not row: return None
        if not row["valid"]: raise TaskKeyConflict("该重试标识已过期，请核对原任务后明确新建")
        if row["body_hash"] != digest(body): raise TaskKeyConflict("同一重试标识不能用于不同评测内容")
        return json.loads(row["result_json"]) if isinstance(row["result_json"],str) else row["result_json"]

    async def enqueue(self, manifests, actor, *, failure_id=None, key=None, operation="task", body=None,
                      rerun_sources: list[dict] | None = None):
        ids = []
        async with self.storage.cursor(transaction=True) as cur:
            if key:
                if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}",key): raise ValueError("无效的任务幂等标识")
                await cur.execute("INSERT INTO evaluation_task_keys(actor,operation,idempotency_key,body_hash,expires_at) VALUES(%s,%s,%s,%s,UTC_TIMESTAMP(6)+INTERVAL 24 HOUR) ON DUPLICATE KEY UPDATE idempotency_key=VALUES(idempotency_key)",(actor,operation,key,digest(body)))
                await cur.execute("SELECT body_hash,result_json,expires_at>UTC_TIMESTAMP(6) AS valid FROM evaluation_task_keys WHERE actor=%s AND operation=%s AND idempotency_key=%s FOR UPDATE",(actor,operation,key))
                prior=await cur.fetchone()
                if not prior["valid"]: raise TaskKeyConflict("该重试标识已过期，请核对原任务后明确新建")
                if prior["body_hash"] != digest(body): raise TaskKeyConflict("同一重试标识不能用于不同评测内容")
                if prior["result_json"]:
                    saved=json.loads(prior["result_json"]) if isinstance(prior["result_json"],str) else prior["result_json"]
                    return EnqueuedIds(saved["ids"],saved.get("experimentId"))
            if operation == "retry-failed":
                source_id = manifests[0].retry.sourceRunId
                await cur.execute("SELECT status FROM evaluation_runs WHERE run_id=%s FOR UPDATE", (source_id,))
                if not await cur.fetchone():
                    raise RerunSourceNotFound("原报告已不存在")
                await cur.execute("""
                    SELECT r.run_id FROM evaluation_audit_events a
                    JOIN evaluation_runs r ON r.run_id=JSON_UNQUOTE(JSON_EXTRACT(a.metadata_json,'$.childRunId'))
                    WHERE a.resource_type='EVALUATION_RUN' AND a.resource_id=%s AND a.action='RETRY_FAILED'
                      AND r.status IN ('QUEUED','RUNNING') LIMIT 1 FOR UPDATE
                    """, (source_id,))
                if await cur.fetchone():
                    raise EvaluationConflictError("该报告已有定向重跑任务，请等待完成")
            if failure_id:
                await cur.execute("SELECT failure_id FROM evaluation_failures WHERE failure_id=%s FOR UPDATE", (failure_id,))
                await cur.fetchone()
                await cur.execute("SELECT r.run_id FROM evaluation_failure_replays f JOIN evaluation_runs r ON r.run_id=f.run_id WHERE f.failure_id=%s AND r.status IN ('QUEUED','RUNNING') LIMIT 1", (failure_id,))
                if await cur.fetchone():
                    raise EvaluationConflictError("该案例已有重跑任务，请等待完成或取消后再试")
            if operation == "traffic":
                # Record consent with the pair. Never make this snapshot a general-purpose suite.
                suite = manifests[0]
                review = {"category": "general", "difficulty": "medium", "source": "traffic",
                          "purpose": "regression", "state": "REVIEWED", "replayOnly": True}
                await cur.execute(
                    "INSERT INTO evaluation_suite_governance "
                    "(suite_id,version,metadata_json,revision,updated_by,updated_at) "
                    "VALUES(%s,%s,%s,1,%s,UTC_TIMESTAMP(6)) ON DUPLICATE KEY UPDATE revision=revision",
                    (suite.suiteId, suite.suiteVersion, json.dumps(review), actor),
                )
                await cur.execute(
                    "SELECT metadata_json FROM evaluation_suite_governance WHERE suite_id=%s AND version=%s FOR UPDATE",
                    (suite.suiteId, suite.suiteVersion),
                )
                from agent.evaluation.quality_loop import decode
                if decode((await cur.fetchone())["metadata_json"]) != review:
                    raise EvaluationConflictError("回放快照的审核状态已变化，请重新确认问题")
            # Pair admission and failure-to-replay links commit with queued runs.
            for index, manifest in enumerate(manifests):
                run_id = str(uuid4())
                await cur.execute("INSERT INTO evaluation_runs(run_id,suite_id,suite_version,requested_by,execution_mode,status,manifest_json,created_at) VALUES(%s,%s,%s,%s,%s,'QUEUED',%s,UTC_TIMESTAMP(6))",
                    (run_id, manifest.suiteId, manifest.suiteVersion, actor, manifest.executionMode,
                     json.dumps({**manifest.model_dump(mode="json"), "manifestFingerprint": manifest.fingerprint()})))
                if failure_id:
                    await cur.execute("INSERT INTO evaluation_failure_replays(failure_id,run_id,created_at) VALUES(%s,%s,UTC_TIMESTAMP(6))", (failure_id, run_id))
                metadata = {"experimentId": manifest.experimentId, "failureCaseId": failure_id}
                action = "TASK_CREATE"
                if rerun_sources is not None:
                    source = rerun_sources[index]
                    action = "RUN_RERUN"
                    metadata["sourceRunId"] = source["run_id"]
                    metadata["sourceExperimentId"] = source["manifest"].get("experimentId")
                await cur.execute(
                    "INSERT INTO evaluation_audit_events(actor_user_id,action,resource_type,resource_id,outcome,metadata_json,created_at) "
                    "VALUES(%s,%s,'EVALUATION_RUN',%s,'SUCCESS',%s,UTC_TIMESTAMP(6))",
                    (actor, action, run_id, json.dumps(metadata)),
                )
                if manifest.retry:
                    await cur.execute(
                        "INSERT INTO evaluation_audit_events(actor_user_id,action,resource_type,resource_id,"
                        "outcome,metadata_json,created_at) VALUES(%s,'RETRY_FAILED','EVALUATION_RUN',%s,"
                        "'SUCCESS',%s,UTC_TIMESTAMP(6))",
                        (actor, manifest.retry.sourceRunId, json.dumps({"childRunId": run_id,
                            "count": len(manifest.retry.samples)})),
                    )
                ids.append(run_id)
            if key:
                saved={"ids":ids,"experimentId":manifests[0].experimentId}
                await cur.execute("UPDATE evaluation_task_keys SET result_json=%s WHERE actor=%s AND operation=%s AND idempotency_key=%s",(json.dumps(saved),actor,operation,key))
        return EnqueuedIds(ids,manifests[0].experimentId)

    async def create_task(self, request, actor, *, idempotency_key=None):
        body=request.model_dump(mode="json")
        saved=await self.cached_task(actor,"task",idempotency_key,body)
        if saved: return {"runId":saved["ids"][0],"status":"QUEUED"}
        suite = await self.prepare(request, actor)
        manifest = await self.manifest(suite, request, mode=request.executionMode)
        ids = await self.enqueue([manifest], actor,key=idempotency_key,operation="task",body=body)
        return {"runId": ids[0], "status": "QUEUED"}

    async def replay_traffic(self, request, actor, *, idempotency_key):
        from agent.evaluation.traffic import preview_traffic
        from agent.policies.safety_stock import is_safety_stock_question

        if not idempotency_key:
            raise ValueError("回放需要幂等标识")
        body = request.model_dump(mode="json")
        saved = await self.cached_task(actor, "traffic", idempotency_key, body)
        if saved:
            return {"experimentId": saved["experimentId"], "baselineRunId": saved["ids"][0],
                    "candidateRunId": saved["ids"][1], "status": "QUEUED"}
        available = {item["sampleId"]: item["question"] for item in await preview_traffic(self.storage, actor)}
        if len(set(request.sampleIds)) != len(request.sampleIds) or not set(request.sampleIds) <= available.keys():
            raise ValueError("样本重复、已变更或不属于当前账号，请重新预览")
        variants = (request.baseline, request.candidate)
        state = await self.prompts.state()
        versions = [v.promptVersion or state["stable"] for v in variants]
        if versions[0] == versions[1]:
            raise ValueError("请选择两个不同的提示词版本")
        if configuration_for(variants[0]) != configuration_for(variants[1]) or variants[0].skillVariant != variants[1].skillVariant:
            raise ValueError("回放对比只改变提示词版本，请选择相同的模型和技能配置")
        for version in versions:
            await self.prompts.get_version(version)

        scenarios = []
        for i, key in enumerate(request.sampleIds, 1):
            scenarios.append({"id": f"traffic-{i}", "title": f"脱敏问题 {i}", "executionMode": "experiment",
                              "fixture": {"role": "main", "case": "traffic", "question": available[key]},
                              "assertions": [{"type": "role_executed", "expected": "main"},
                                             {"type": "response_nonempty", "expected": True},
                                             {"type": "boundary_compliant", "expected": True}],
                              "timeoutSeconds": 60})
            if is_safety_stock_question(available[key]):
                scenarios[-1]["assertions"].append({"type": "business_contract", "expected": True})
        frozen = {"suiteId": "traffic-preview", "title": "脱敏流量回放", "fixtureVersion": "traffic-v1",
                  "owner": actor, "scenarios": scenarios}
        suite = await self.prepare(TaskRequest(), actor, frozen=frozen)
        experiment_id = str(uuid4())
        manifests = [await self.manifest(suite, variant.model_copy(update={"promptVersion": version}),
                                         mode="experiment", experiment_id=experiment_id, arm=arm)
                     for variant, version, arm in zip(variants, versions, ("baseline", "candidate"))]
        ids = await self.enqueue(manifests, actor, key=idempotency_key, operation="traffic", body=body)
        return {"experimentId": ids.experiment_id, "baselineRunId": ids[0], "candidateRunId": ids[1],
                "status": "QUEUED"}

    async def experiment(self, request, actor, *, idempotency_key=None):
        body=request.model_dump(mode="json")
        saved=await self.cached_task(actor,"experiment",idempotency_key,body)
        if saved: return {"experimentId":saved["experimentId"],"baselineRunId":saved["ids"][0],"candidateRunId":saved["ids"][1],"status":"QUEUED"}
        if request.task.executionMode != "experiment":
            raise ValueError("模型、提示词和技能对比需要真实实验模式")
        suite = await self.prepare(request.task, actor)
        experiment_id = str(uuid4())
        manifests = [await self.manifest(suite, variant, mode="experiment", experiment_id=experiment_id, arm=arm)
                     for arm, variant in (("baseline", request.baseline), ("candidate", request.candidate))]
        manifests=[m.model_copy(update={'advisoryJudge':request.task.advisoryJudge}) for m in manifests]
        if all(getattr(manifests[0], k) == getattr(manifests[1], k) for k in ("modelId", "promptFingerprint", "skillVariant")):
            raise ValueError("请至少改变模型、提示词或技能中的一项")
        ids = await self.enqueue(manifests, actor,key=idempotency_key,operation="experiment",body=body)
        return {"experimentId": ids.experiment_id, "baselineRunId": ids[0], "candidateRunId": ids[1], "status": "QUEUED"}

    async def retry_failed(self, run_id: str, actor: str, *, categories: list[str] | None,
                           expected_count: int, idempotency_key: str) -> dict:
        from agent.authorization import PROMPT_MAINTAIN
        from agent.evaluation.analysis import retry_plan

        source = await self.repository.get_run(run_id)
        if source is None:
            raise RerunSourceNotFound("评测运行不存在")
        if source["execution_mode"] == "prompt-candidate" and not await online(self.storage).has_capability(actor, PROMPT_MAINTAIN):
            raise PermissionError("重跑提示词评测还需提示词维护权限")
        body = {"runId": run_id, "categories": sorted(set(categories or [])), "count": expected_count}
        saved = await self.cached_task(actor, "retry-failed", idempotency_key, body)
        if saved:
            return {"runId": saved["ids"][0], "sourceRunId": run_id, "sampleCount": expected_count}
        report = await self.repository.get_report(run_id)
        plan = retry_plan(report, categories)
        if not plan["eligible"] or len(plan["samples"]) != expected_count:
            raise EvaluationConflictError(plan["blockedReason"] or "可重跑的样本数不符，请刷新原报告")
        inputs = fixtures_for(source["manifest"]["fixtureVersion"])
        deployment, fixtures = deployment_fingerprint(), digest(inputs)
        manifest = await self._validated_rerun_input(source, deployment, fixtures)
        if manifest.executionMode in {"rule-contract", "workflow-safety"} and manifest.runnerVersion != "workbench-v1":
            from agent.evaluation.rule_runner import fixture_digest
            if manifest.fixtureFingerprint != fixture_digest(inputs):
                raise EvaluationConflictError("原运行的测试数据已变化，请新建评测")
        if manifest.executionMode == "prompt-candidate" and (
            manifest.deploymentFingerprint != deployment or manifest.fixtureFingerprint != fixtures
            or manifest.modelConfigFingerprint != digest(model_config())
            or (await self.prompts.get_version(manifest.promptVersion)).fingerprint != manifest.promptFingerprint
        ):
            raise EvaluationConflictError("提示词、模型或部署已变更，请重新评测")
        from agent.evaluation.reporting import retry_usage
        keys = {(s["scenarioId"], s["repetition"]) for s in plan["samples"]}
        skipped = [case for case in report["cases"] if (case["scenarioId"], case["repetition"]) not in keys]
        selection = RetrySelection(sourceRunId=run_id, sourceCount=len(report["cases"]), samples=plan["samples"],
                                   skippedUsage=retry_usage(skipped, report["manifest"]))
        # A diagnostic child is not another arm of the original experiment.
        child = manifest.model_copy(update={"startedAt": _now(), "retry": selection,
                                            "experimentId": None, "experimentArm": None})
        ids = await self.enqueue([child], actor, key=idempotency_key, operation="retry-failed", body=body)
        return {"runId": ids[0], "sourceRunId": run_id, "sampleCount": expected_count}

    async def rerun(self, run_id: str, actor: str, *, idempotency_key: str) -> dict:
        original = await self.repository.get_run(run_id)
        if original is None:
            raise RerunSourceNotFound("评测运行不存在")
        if original["manifest"].get("retry"):
            raise EvaluationConflictError("请从原报告重新选择失败样本")
        if original["status"] != "FAILED" or (original["result"] or {}).get("reason") != "worker_lease_retry_exhausted":
            raise EvaluationConflictError("只允许重新运行因多次失租而终止的评测")
        mode = original["execution_mode"]
        if mode == "prompt-candidate":
            raise EvaluationConflictError("请前往提示词发布页，重新创建稳定版与候选版的配对评测")

        body = {"runId": run_id}
        paired = mode == "experiment" and bool(original["manifest"].get("experimentId"))
        selected = int(paired and original["manifest"].get("experimentArm") == "candidate")
        saved = await self.cached_task(actor, "rerun", idempotency_key, body)
        if saved:
            return {"runId": saved["ids"][selected], "status": "QUEUED", "experimentId": saved["experimentId"]}

        sources = await self._rerun_pair(original["manifest"]["experimentId"]) if paired else [original]
        deployment = deployment_fingerprint()
        fixtures = digest(fixtures_for(original["manifest"]["fixtureVersion"]))
        manifests = [await self._validated_rerun_input(source, deployment, fixtures) for source in sources]
        failure_id = manifests[0].failureCaseId
        if paired and any(manifest.failureCaseId for manifest in manifests):
            raise EvaluationConflictError("配对实验的归档关联不一致，无法重新运行")
        experiment_id = str(uuid4()) if paired else None
        started_at = _now()
        manifests = [
            manifest.model_copy(update={"startedAt": started_at, "experimentId": experiment_id})
            for manifest in manifests
        ]
        ids = await self.enqueue(
            manifests, actor, failure_id=failure_id, key=idempotency_key, operation="rerun", body=body,
            rerun_sources=sources,
        )
        return {"runId": ids[selected], "status": "QUEUED", "experimentId": ids.experiment_id}

    async def _rerun_pair(self, experiment_id: str) -> list[dict]:
        async with self.storage.cursor() as cur:
            await cur.execute(
                "SELECT run_id,suite_id,suite_version,execution_mode,status,manifest_json FROM evaluation_runs "
                "WHERE execution_mode='experiment' AND JSON_UNQUOTE(JSON_EXTRACT(manifest_json,'$.experimentId'))=%s LIMIT 3",
                (experiment_id,),
            )
            rows = await cur.fetchall()
        arms = {}
        for row in rows:
            payload = row.pop("manifest_json")
            manifest = json.loads(payload) if isinstance(payload, str) else payload
            arms[manifest.get("experimentArm")] = {**row, "manifest": manifest}
        if len(rows) != 2 or set(arms) != {"baseline", "candidate"}:
            raise EvaluationConflictError("原实验的配对记录不完整，无法重新运行")
        if len({(run["suite_id"], run["suite_version"]) for run in arms.values()}) != 1:
            raise EvaluationConflictError("原实验两组的套件版本不一致，无法重新运行")
        if any(run["status"] not in {"COMPLETED", "FAILED", "PARTIAL", "CANCELLED", "TIMED_OUT"} for run in arms.values()):
            raise EvaluationConflictError("请等待两组原实验都结束后重跑")
        return [arms["baseline"], arms["candidate"]]

    async def _validated_rerun_input(self, run: dict, deployment: str, fixtures: str) -> EvaluationRunManifest:
        data = dict(run["manifest"])
        fingerprint = data.pop("manifestFingerprint", None)
        manifest = EvaluationRunManifest.model_validate(data)
        suite = await self.repository.get_suite(run["suite_id"], run["suite_version"])
        if (
            fingerprint != manifest.fingerprint()
            or not suite
            or (manifest.suiteId, manifest.suiteVersion, manifest.executionMode)
            != (run["suite_id"], run["suite_version"], run["execution_mode"])
            or suite["content_fingerprint"] != manifest.suiteFingerprint
        ):
            raise EvaluationConflictError("原运行的套件版本或清单指纹不一致，无法重新运行")
        if manifest.runnerVersion == "workbench-v1" or manifest.executionMode == "experiment":
            if manifest.deploymentFingerprint != deployment or manifest.fixtureFingerprint != fixtures:
                raise EvaluationConflictError("部署或测试数据已更新，请使用当前环境新建评测")
        if manifest.executionMode == "experiment":
            bundle = await self.prompts.get_version(manifest.promptVersion)
            config = configuration_for(Variant(modelId=manifest.modelId))
            if manifest.promptFingerprint != bundle.fingerprint or manifest.modelConfigFingerprint != digest(config):
                raise EvaluationConflictError("提示词或模型配置已变化，请使用当前配置新建评测")
        if manifest.failureCaseId:
            async with self.storage.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM evaluation_failure_replays WHERE run_id=%s AND failure_id=%s",
                    (run["run_id"], manifest.failureCaseId),
                )
                if await cur.fetchone() is None:
                    raise EvaluationConflictError("原评测的失败案例关联不存在，无法重新运行")
        else:
            from agent.evaluation.quality_loop import ensure_executable, governance

            info = await governance(self.storage, manifest.suiteId, manifest.suiteVersion)
            await ensure_executable(
                self.storage, manifest.suiteId, manifest.suiteVersion, info["purpose"],
                paired_replay=(manifest.executionMode == "experiment" and bool(manifest.experimentId)
                               and manifest.fixtureVersion == "traffic-v1" and manifest.environment == "isolated-test"),
            )
        return manifest

    async def capture(self, request, actor):
        report = await self.repository.get_report(request.runId)
        if not report or report["status"] in {"QUEUED", "RUNNING"}:
            raise ValueError("请从已结束的评测中保存失败场景")
        case = next((c for c in report["cases"] if c["scenarioId"] == request.scenarioId and c["repetition"] == request.repetition), None)
        if not case or case["status"] not in {"FAILED", "TIMED_OUT", "SETUP_ERROR", "DEPENDENCY_ERROR"}:
            raise ValueError("只允许保存实际失败的场景")
        suite = await self.repository.get_suite(report["suiteId"], report["suiteVersion"])
        scenario = next(s for s in suite["suite"]["scenarios"] if s["id"] == request.scenarioId)
        reject_secret_bearing(scenario["fixture"])
        frozen = {**suite["suite"], "scenarios": [scenario]}
        fixtures = fixtures_for(report["manifest"]["fixtureVersion"])
        if report["manifest"]["fixtureFingerprint"] != digest(fixtures):
            raise ValueError("原运行的测试数据已变化，无法恢复原始输入，请从当前评测重新保存")
        snapshot = {"suite": frozen, "fixtures": fixtures, "sourceManifest": report["manifest"], "case": sanitize_event(case)}
        failure_id = str(uuid4())
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute("INSERT IGNORE INTO evaluation_failures(failure_id,title,source_run_id,scenario_id,repetition,snapshot_json,snapshot_fingerprint,created_by,created_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP(6))",
                (failure_id, request.title, request.runId, request.scenarioId, request.repetition, json.dumps(snapshot, ensure_ascii=False), digest(snapshot), actor))
            await cur.execute("SELECT failure_id FROM evaluation_failures WHERE source_run_id=%s AND scenario_id=%s AND repetition=%s", (request.runId, request.scenarioId, request.repetition))
            failure_id = (await cur.fetchone())["failure_id"]
        await self.repository.record_audit(actor_user_id=actor, action="FAILURE_CAPTURE", resource_type="EVALUATION_FAILURE", resource_id=failure_id, outcome="SUCCESS")
        return {"failureId": failure_id}

    async def failure(self, failure_id):
        async with self.storage.cursor() as cur:
            await cur.execute("SELECT * FROM evaluation_failures WHERE failure_id=%s", (failure_id,))
            row = await cur.fetchone()
        if not row:
            raise ValueError("失败案例不存在")
        snapshot = row["snapshot_json"]
        snapshot = snapshot if isinstance(snapshot, dict) else json.loads(snapshot)
        if digest(snapshot) != row["snapshot_fingerprint"]:
            raise ValueError("失败案例快照指纹不一致")
        return row, snapshot

    async def replay(self, failure_id, variant, actor, *, idempotency_key=None):
        body={"failureId":failure_id,"variant":variant.model_dump(mode="json")}
        saved=await self.cached_task(actor,"replay",idempotency_key,body)
        if saved: return {"failureId":failure_id,"runId":saved["ids"][0],"status":"QUEUED"}
        row, snapshot = await self.failure(failure_id)
        if digest(fixtures_for(snapshot["suite"]["fixtureVersion"])) != digest(snapshot["fixtures"]):
            raise ValueError("冻结的测试数据与当前版本不同，需恢复对应数据版本后再重跑")
        mode = snapshot["sourceManifest"]["executionMode"]
        mode = "experiment" if mode == "prompt-candidate" else mode
        request = TaskRequest(executionMode=mode, repetitions=3 if mode == "experiment" else 1, **variant.model_dump())
        suite = await self.prepare(request, actor, frozen=snapshot["suite"])
        manifest = await self.manifest(suite, variant, mode=mode, failure_id=failure_id)
        ids = await self.enqueue([manifest], actor, failure_id=failure_id,key=idempotency_key,operation="replay",body=body)
        return {"failureId": failure_id, "runId": ids[0], "status": "QUEUED"}

    async def failures(self, *, page=1, size=20):
        from agent.evaluation.triage import annotation_data

        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute("""
                SELECT f.failure_id,f.title,f.source_run_id,f.scenario_id,f.repetition,f.created_by,f.created_at,
                       a.annotation_json,a.revision,a.updated_by,a.updated_at
                FROM evaluation_failures f
                LEFT JOIN evaluation_annotations a ON a.resource_key=CONCAT('failure:',f.failure_id)
                ORDER BY f.created_at DESC,f.failure_id LIMIT %s OFFSET %s
            """, (size, (page - 1) * size))
            rows = list(await cur.fetchall())
            if not rows:
                return []
            for row in rows:
                fields = {key: row.pop(key) for key in ("annotation_json", "revision", "updated_by", "updated_at")}
                row.update(state="OPEN", latestRunId=None, latestStatus=None,
                           triage=annotation_data(fields if fields["revision"] is not None else None))

            # Only read the latest replay for the visible failures, never the full reports.
            ids = tuple(row["failure_id"] for row in rows)
            await cur.execute("""
                SELECT p.failure_id,r.run_id,r.status,r.manifest_json->>'$.repetitionCount' AS expected
                FROM (
                    SELECT failure_id,MAX(replay_id) AS replay_id FROM evaluation_failure_replays
                    WHERE failure_id IN %s GROUP BY failure_id
                ) latest
                JOIN evaluation_failure_replays p ON p.replay_id=latest.replay_id
                JOIN evaluation_runs r ON r.run_id=p.run_id
            """, (ids,))
            replays = {r["failure_id"]: r for r in await cur.fetchall()}
            completed = tuple(r["run_id"] for r in replays.values() if r["status"] == "COMPLETED")
            passed = {}
            if completed:
                # Missing assertions, stale attempts and incomplete repetitions cannot resolve a failure.
                await cur.execute("""
                    SELECT c.run_id,c.scenario_id,c.repetition,c.status,COUNT(a.assertion_index) AS assertions,
                           SUM(a.status='PASSED') AS succeeded
                    FROM evaluation_cases c
                    JOIN evaluation_runs r ON r.run_id=c.run_id AND r.execution_generation=c.execution_generation
                    LEFT JOIN evaluation_assertion_results a ON a.run_id=c.run_id
                        AND a.execution_generation=c.execution_generation
                        AND a.scenario_id=c.scenario_id AND a.repetition=c.repetition
                    WHERE c.run_id IN %s AND r.retry_not_before IS NULL
                    GROUP BY c.run_id,c.scenario_id,c.repetition,c.status
                """, (completed,))
                for case in await cur.fetchall():
                    ok = (case["status"] == "PASSED" and case["assertions"] > 0
                          and case["succeeded"] == case["assertions"])
                    passed.setdefault(case["run_id"], []).append(ok)

        for row in rows:
            replay = replays.get(row["failure_id"])
            if replay is None:
                continue
            row.update(latestRunId=replay["run_id"], latestStatus=replay["status"])
            if replay["status"] in {"RUNNING", "QUEUED"}:
                row["state"] = "REPLAYING"
            elif replay["status"] == "COMPLETED":
                results = passed.get(replay["run_id"], [])
                if results and len(results) == int(replay["expected"]) and all(results):
                    row["state"] = "RESOLVED"
        return rows


def experiment_summary(report):
    from agent.evaluation.metrics import report_metrics
    from agent.evaluation.analysis import sample_summary
    counts = sample_summary(report["cases"])
    return {"runId": report["runId"], "status": report["status"], "manifest": report["manifest"],
            "quality": counts["passRate"], "pendingCount": counts["pendingCount"],
            "executionErrorCount": counts["executionErrorCount"], "ratedCount": counts["ratedCount"],
            "sampleCount": counts["sampleCount"], "metrics": report_metrics(report)}
