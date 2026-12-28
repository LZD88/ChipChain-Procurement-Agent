"""Server-owned paired evaluation and transactional rollout operations."""
from datetime import timedelta
from uuid import uuid4

from agent.data_domains import evaluation
from agent.evaluation.manifest import EvaluationRunManifest
from agent.evaluation.repository import EvaluationRepository, EvaluationConflictError
from agent.evaluation.schemas import publish_suite, EvaluationSuite
from .bundles import canonical, digest, deployment_fingerprint, model_config
from .candidate_suite import candidate_suite, suite_signature
from .gates import evaluate_pair
from .repository import PromptRepository, ReleaseConflict, decode, now


class PromptReleaseService(PromptRepository):
    async def release_advice(self, state, observations, guard, *, promotion_cur=None, policy=None):
        """Explain this rollout from the same samples as the page, without changing it."""
        from .canary_guard import CanaryGuardMaintenance, CanaryGuardPolicy, comparable_costs

        def decision(action, reason, **evidence):
            return {"action": action, "reason": reason, "revision": state["revision"],
                    "releaseId": state.get("releaseId"), **evidence}

        release = state.get("releaseId")
        if not state.get("canary") or not release:
            return decision("observe", "尚未开始试用。先完成新版离线评测，再小范围试用。")
        if release != observations.get("releaseId") or not state.get("enabled", True):
            return decision("observe", "发布状态已变更或已暂停，请刷新后再判断。")
        try:
            policy = policy or CanaryGuardPolicy.from_env()
        except ValueError:
            return decision("observe", "发布检查配置无效，请检查阈值。")
        if observations["hours"] != policy.window_hours:
            return decision("observe", "观察窗口已变更，请刷新后再判断。")
        guard_check = CanaryGuardMaintenance(self.storage, policy=policy, service=self)
        feedback = await self.feedback_counts(release, hours=policy.window_hours,
                                              since=observations.get("since"), cur=promotion_cur)
        report = guard_check.assess(state, observations, feedback)
        if not report["evaluated"]:
            gaps = report["sampleGaps"]
            details = "，".join(label + "、".join(gaps[arm])
                               for arm, label in (("stable", "正式版"), ("canary", "试用版")) if gaps[arm])
            return decision("observe", f"{details}。两组耗时和完整用量各需至少 {policy.min_samples} 条，"
                            f"且分别覆盖至少 {report['policy']['minCoveragePercent']}% 的已完成请求。",
                            samplesReady=False, offlinePassed=None, sampleGaps=gaps)
        # The locked promotion path already checked the selected (possibly renewed) gate.
        gate_valid = promotion_cur is not None
        if not gate_valid:
            try:
                async with self.storage.cursor() as cur:
                    gate = await self.validate_gate(state.get("gateId"), state, cur=cur)
                    gate_valid = gate["candidate_version"] == state["canary"]
            except (ReleaseConflict, ValueError):
                pass
        stable, trial = (observations["cohorts"][name] for name in ("stable", "canary"))
        evidence = {"offlinePassed": gate_valid, "samplesReady": report["samplesReady"]}
        if promotion_cur is None and (await self.state())["revision"] != state["revision"]:
            return decision("observe", "版本已变化，请刷新后重新判断。")
        comparable = report["usageReady"] and comparable_costs(stable, trial)
        labels = {"success_rate_drop": "成功率下降", "p95_regression": "P95 变慢",
                  "cost_regression": "单次费用上涨", "negative_feedback": "负反馈增加"}
        reasons = report["reasons"]
        same = guard.get("releaseId") == release
        count = guard["consecutiveBreaches"] if same else 0
        evidence.update(costComparable=bool(comparable and stable["estimatedCostUsd"] > 0), reasons=reasons, consecutiveBreaches=count)
        if reasons:
            sustained = count >= policy.consecutive_breaches and set(reasons).intersection(guard.get("reasons", []))
            progress = f"已连续异常 {count}/{policy.consecutive_breaches} 次。" if count else "等待下一次检查确认。"
            return decision("rollback" if sustained else "observe",
                            "、".join(labels[r] for r in reasons) + "。" + progress, **evidence)
        if not gate_valid:
            return decision("observe", "当前版本的离线评测已过期或未通过复核，请重新评测。", **evidence)
        if not comparable or stable["estimatedCostUsd"] <= 0:
            return decision("observe", "费用缺失、基准为零或价格口径不同，暂不能确认成本变化。", **evidence)
        if count:
            return decision("observe", "上轮检查仍有异常，等待下一次检查确认恢复。", **evidence)
        return decision("promote", "离线评测已通过，线上成功率、P95、单次费用和负反馈均在阈值内。", **evidence)

    async def pair(self, candidate_version, actor):
        state = await self.state()
        stable, candidate = await self.get_version(state["stable"]), await self.get_version(candidate_version)
        if stable.version == candidate.version:
            raise ValueError("候选版本必须与稳定版本不同")
        evaluations = EvaluationRepository(evaluation(self.storage))
        suite = candidate_suite(actor)
        published = publish_suite(suite, version=1)
        try:
            await evaluations.publish(published)
        except EvaluationConflictError:
            stored = await evaluations.get_suite(suite.suiteId, 1)
            if suite_signature(EvaluationSuite.model_validate(stored["suite"])) != suite_signature(suite):
                raise ReleaseConflict("固定套件内容改变，必须升级套件版本")
            suite = EvaluationSuite.model_validate(stored["suite"])
            published = publish_suite(suite, version=1)
        from agent.evaluation.rule_runner import load_default_inputs
        from agent.policies.procurement import POLICY_VERSION
        _, fixtures = load_default_inputs(1)
        deployment = deployment_fingerprint()
        from agent.prompt_releases.usage import price_configuration,UsageRecorder
        prices=price_configuration()
        common = dict(suiteId=suite.suiteId, suiteVersion=1, suiteFingerprint=published.contentFingerprint,
            fixtureVersion=suite.fixtureVersion, fixtureFingerprint=digest(fixtures),
            policyVersion=POLICY_VERSION, policyFingerprint=digest(POLICY_VERSION),
            codeRevision=deployment, skillFingerprint=deployment, runnerVersion="prompt-runner-v1",
            modelId=model_config()["model"], providerId="deepseek", modelConfigFingerprint=digest(model_config()),
            environment="isolated-test", executionMode="prompt-candidate", deploymentFingerprint=deployment,
            startedAt=now(), repetitionCount=3,accountingVersion='invocation-v2',accountingScope='agent-only',
            priceConfiguration=prices,priceFingerprint=UsageRecorder(prices=prices).price_fingerprint)
        manifests = {
            arm: EvaluationRunManifest(**common, promptVersion=bundle.version, promptFingerprint=bundle.fingerprint)
            for arm, bundle in (("stable", stable), ("candidate", candidate))
        }
        from agent.evaluation.storage import freeze_prompt
        db = evaluation(self.storage)
        for snapshot in (stable, candidate):
            await freeze_prompt(db, snapshot)
        async with self.storage.cursor(transaction=True) as lock:
            current = await self.state(cur=lock, lock=True)
            if current["stable"] != stable.version:
                raise ReleaseConflict("正式版本已变化，请刷新后重新测试")
            if db is self.storage:
                return await self._enqueue_pair(lock, manifests, actor, suite)
            # Pair and de-duplication evidence commit together on the evaluation instance.
            async with db.cursor(transaction=True) as cur:
                pair = await self._enqueue_pair(cur, manifests, actor, suite)
            await lock.execute("""SELECT 1 FROM prompt_management_audit WHERE action='PAIR_CREATE'
                AND metadata_json->>'$.stableRunId'=%s LIMIT 1""", (pair["stableRunId"],))
            if not await lock.fetchone():
                await self.audit(actor, "PAIR_CREATE", "SUCCESS", {**pair, "environment": self.environment}, cur=lock)
            return pair

    async def _enqueue_pair(self, cur, manifests, actor, suite):
        pair = {}
        await cur.execute("""
            SELECT s.run_id AS stable_id, c.run_id AS candidate_id,
                   s.manifest_json AS stable_manifest, c.manifest_json AS candidate_manifest
            FROM prompt_management_audit a
            JOIN evaluation_runs s ON s.run_id=JSON_UNQUOTE(JSON_EXTRACT(a.metadata_json,'$.stableRunId'))
            JOIN evaluation_runs c ON c.run_id=JSON_UNQUOTE(JSON_EXTRACT(a.metadata_json,'$.candidateRunId'))
            WHERE a.action='PAIR_CREATE' AND a.outcome='SUCCESS'
              AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(a.metadata_json,'$.environment')), 'local')=%s
              AND (s.status IN ('QUEUED','RUNNING') OR c.status IN ('QUEUED','RUNNING'))
            ORDER BY a.id DESC
            """, (self.environment,))
        for existing in await cur.fetchall():
            matches = True
            for arm, manifest in manifests.items():
                saved = decode(existing[arm + "_manifest"])
                requested = manifest.model_dump(mode="json")
                if any(saved.get(k) != value for k, value in requested.items() if k != "startedAt"):
                    matches = False
                    break
            if matches:
                return {"stableRunId": existing["stable_id"], "candidateRunId": existing["candidate_id"]}
        for arm, manifest in manifests.items():
            run_id = str(uuid4())
            await cur.execute("INSERT INTO evaluation_runs(run_id,suite_id,suite_version,requested_by,execution_mode,status,manifest_json,created_at) VALUES(%s,%s,1,%s,'prompt-candidate','QUEUED',%s,UTC_TIMESTAMP(6))",
                (run_id, suite.suiteId, actor, canonical({**manifest.model_dump(mode="json"), "manifestFingerprint": manifest.fingerprint()})))
            pair[arm + "RunId"] = run_id
        await self.audit(actor, "PAIR_CREATE", "SUCCESS", {**pair, "environment": self.environment}, cur=cur)
        return pair

    async def gate(self, stable_run, candidate_run, actor):
        evaluations = EvaluationRepository(evaluation(self.storage))
        reports = [await evaluations.get_report(i) for i in (stable_run, candidate_run)]
        if any(r is None for r in reports):
            raise ValueError("评测运行不存在")
        state = await self.state()
        stable = await self.get_version(state["stable"])
        candidate = await self.get_version(reports[1]["manifest"].get("promptVersion"))
        evidence = evaluate_pair(*reports, stable, candidate, deployment_fingerprint())
        evidence["reportFingerprints"] = [digest(r) for r in reports]
        gate_id, expires = str(uuid4()), now() + timedelta(hours=24)
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute("INSERT INTO prompt_release_gates(gate_id,candidate_version,stable_version,passed,evidence_json,expires_at) VALUES(%s,%s,%s,%s,%s,%s)",
                (gate_id, candidate.version, stable.version, evidence["passed"], canonical(evidence), expires))
            await self.audit(actor, "GATE_CREATE", "SUCCESS", {"gateId": gate_id, "passed": evidence["passed"]}, cur=cur)
        return {"gateId": gate_id, "expiresAt": expires, "stableVersion": stable.version, "candidateVersion": candidate.version, **evidence}

    async def validate_gate(self, gate_id, state, *, cur):
        await cur.execute("SELECT * FROM prompt_release_gates WHERE gate_id=%s", (gate_id,))
        gate = await cur.fetchone()
        if not gate or not gate["passed"] or gate["expires_at"] <= now() or gate["stable_version"] != state["stable"]:
            raise ReleaseConflict("门禁未通过、已过期或稳定版本已改变，请重新评测")
        evidence = decode(gate["evidence_json"])
        if evidence["deploymentFingerprint"] != deployment_fingerprint():
            raise ReleaseConflict("部署已改变，请重新评测")
        reports = [await EvaluationRepository(evaluation(self.storage)).get_report(evidence[k]) for k in ("stableRunId", "candidateRunId")]
        if [digest(r) for r in reports] != evidence["reportFingerprints"]:
            raise ReleaseConflict("评测证据已改变")
        recheck = evaluate_pair(*reports, await self.get_version(state["stable"], cur=cur),
                               await self.get_version(gate["candidate_version"], cur=cur), deployment_fingerprint())
        if not recheck["passed"]:
            raise ReleaseConflict("离线门禁重验失败")
        return gate

    async def transition(self, action, actor, *, expected_revision, idempotency_key, **parameters):
        if action not in {"canary", "promote", "rollback"}:
            raise ValueError("不支持的发布操作")
        promotion_policy = None
        if action == "promote":
            from .canary_guard import CanaryGuardPolicy
            try:
                promotion_policy = CanaryGuardPolicy.from_env()
            except ValueError as error:
                raise ReleaseConflict(f"自动止损配置无效：{error}") from error
        if not idempotency_key or len(idempotency_key) > 128:
            raise ValueError("需要有效幂等键")
        request_hash = digest([actor, action, expected_revision, parameters])
        async with self.storage.cursor(transaction=True) as cur:
            state = await self.state(cur=cur, lock=True)
            await cur.execute("SELECT request_fingerprint,event_json FROM prompt_release_events WHERE environment=%s AND idempotency_key=%s", (self.environment, idempotency_key))
            prior = await cur.fetchone()
            if prior:
                if prior["request_fingerprint"] != request_hash:
                    raise ReleaseConflict("幂等键已用于其他请求")
                return decode(prior["event_json"])["after"]
            if state["revision"] != expected_revision:
                raise ReleaseConflict("发布状态已更新，请刷新后重试")
            before = dict(state)
            if action == "canary":
                percentage = parameters.get("percentage", 10)
                if not 1 <= percentage <= 25:
                    raise ValueError("试用比例必须在 1–25%")
                gate = await self.validate_gate(parameters.get("gateId"), state, cur=cur)
                candidate = gate["candidate_version"]
                if candidate in state["revoked"]:
                    raise ReleaseConflict("已撤销版本不能重新试用，请创建新版本")
                if state.get("canary") and state["canary"] != candidate:
                    raise ReleaseConflict("已有试用版本，请先回滚")
                if not state.get("canary"):
                    state.update(releaseId=str(uuid4()), activatedAt=now().isoformat())
                # Re-evaluation renews the evidence for this rollout without losing its samples.
                state.update(canary=candidate, gateId=gate["gate_id"], percentage=percentage,
                    allowlist=sorted({u.lower() for u in parameters.get("allowlist", [])}), status="CANARY")
            elif action == "promote":
                if not state.get("canary"):
                    raise ReleaseConflict("当前没有试用版本")
                gate_id = parameters.get("gateId")
                gate = await self.validate_gate(state["gateId"] if gate_id is None else gate_id, state, cur=cur)
                if gate["candidate_version"] != state["canary"]:
                    raise ReleaseConflict("门禁与当前试用版本不匹配，请选择正在试用的版本")
                state["gateId"] = gate["gate_id"]
                observations = await self.observations(
                    hours=promotion_policy.window_hours, release_id=state["releaseId"], cur=cur
                )
                guard = await self.guard_state(cur=cur, lock=True)
                advice = await self.release_advice(state, observations, guard, promotion_cur=cur,
                                                   policy=promotion_policy)
                if advice["action"] != "promote":
                    raise ReleaseConflict(advice["reason"])
                state.update(previousStable=state["stable"], stable=state["canary"], canary=None, percentage=0, status="PROMOTED")
            else:
                revoked = state.get("canary") or (state["stable"] if state.get("previousStable") else None)
                if not revoked:
                    raise ReleaseConflict("当前没有可回滚版本")
                if not state.get("canary"):
                    state["stable"] = state["previousStable"]
                    state["previousStable"] = None
                state.update(canary=None, percentage=0, status="ROLLED_BACK", revoked=sorted(set(state["revoked"] + [revoked])))
            state["revision"] += 1
            event = {"before": before, "after": state, "parameters": parameters}
            await cur.execute("UPDATE prompt_release_state SET revision=%s,state_json=%s,updated_at=UTC_TIMESTAMP(6) WHERE environment=%s",
                (state["revision"], canonical(state), self.environment))
            await cur.execute("INSERT INTO prompt_release_events(event_id,environment,revision,action,actor,idempotency_key,request_fingerprint,event_json) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (str(uuid4()), self.environment, state["revision"], action, actor, idempotency_key, request_hash, canonical(event)))
            if action in {"promote", "rollback"}:
                await cur.execute("""
                    UPDATE prompt_canary_guard_state
                    SET release_id=NULL,consecutive_breaches=0,reasons_json='[]',
                        last_evaluated_at=NULL,updated_at=UTC_TIMESTAMP(6)
                    WHERE environment=%s
                    """, (self.environment,))
            await self.audit(actor, action.upper(), "SUCCESS", {"revision": state["revision"], **parameters}, cur=cur)
            return state
