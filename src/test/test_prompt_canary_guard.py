from datetime import datetime, timezone
from uuid import uuid4

import pytest

from agent.prompt_releases.bundles import builtin_bundle, canonical
from agent.prompt_releases.canary_guard import CanaryGuardMaintenance, CanaryGuardPolicy
from agent.prompt_releases.repository import PromptRepository, ReleaseConflict
from agent.prompt_releases.service import PromptReleaseService
from test_prompt_repository_mysql import prompt_db


def policy(**changes):
    values = dict(enabled=True, interval_seconds=0, window_hours=24, min_samples=20,
                  consecutive_breaches=2, success_drop=.05, p95_ratio=1.3,
                  p95_extra_seconds=1, cost_ratio=1.5, min_negative_feedback=3)
    values.update(changes)
    return CanaryGuardPolicy(**values)


async def activate_canary(storage):
    repository = PromptRepository(storage)
    await repository.initialize("alice")
    candidate = await repository.create_version(
        {**builtin_bundle().roles, "lightweight": "候选版本"}, "alice", "自动止损测试"
    )
    async with storage.cursor(transaction=True) as cur:
        state = await repository.state(cur=cur, lock=True)
        state.update(canary=candidate.version, releaseId=str(uuid4()), percentage=10,
                     status="CANARY", activatedAt=datetime.now(timezone.utc).replace(tzinfo=None).isoformat())
        await cur.execute("UPDATE prompt_release_state SET revision=revision+1,state_json=%s WHERE environment='local'",
                          (canonical(state),))
    return repository, candidate.version, (await repository.state())["releaseId"]


async def add_samples(storage, release_id, cohort, *, successes, durations, costs, feedback=0, price_id="one"):
    request_ids = []
    async with storage.cursor(transaction=True) as cur:
        for index in range(len(durations)):
            request_id = str(uuid4())
            request_ids.append(request_id)
            status = "success" if index < successes else "failure"
            sample = {"durationSeconds": durations[index], "usageState": "complete",
                      "priceFingerprint": price_id,
                      "accountingVersion": "invocation-v2", "accountingScope": "agent-only",
                      "inputTokens": 10, "outputTokens": 5, "estimatedCostUsd": costs[index]}
            await cur.execute("""
                INSERT INTO prompt_request_samples(request_id,thread_id,version,release_id,revision,cohort,route,status,sample_json)
                VALUES(%s,%s,%s,%s,1,%s,'lightweight',%s,%s)
                """, (request_id, f"thread-{request_id}", "builtin-v1", release_id, cohort, status, canonical(sample)))
        for request_id in request_ids[:feedback]:
            await cur.execute("""
                INSERT INTO answer_feedback(feedback_id,request_id,owner_user_id,thread_id,category,note,question,answer)
                VALUES(%s,%s,'alice',%s,'incorrect','测试','问题','回答')
                """, (str(uuid4()), request_id, f"thread-{request_id}"))


async def add_unmetered_samples(storage, release_id, cohort, count=20):
    async with storage.cursor(transaction=True) as cur:
        for _ in range(count):
            request_id = str(uuid4())
            await cur.execute("""
                INSERT INTO prompt_request_samples(request_id,thread_id,version,release_id,revision,cohort,route,status,sample_json)
                VALUES(%s,%s,'builtin-v1',%s,1,%s,'lightweight','success',%s)
                """, (request_id, f"thread-{request_id}", release_id, cohort,
                      canonical({"usageState": "unavailable"})))


@pytest.mark.asyncio
async def test_canary_guard_rolls_back_after_consecutive_threshold(prompt_db):
    repository, candidate, release_id = await activate_canary(prompt_db)
    await add_samples(prompt_db, release_id, "stable", successes=20, durations=[1] * 20,
                      costs=[.01] * 20)
    await add_samples(prompt_db, release_id, "canary", successes=12, durations=[10] * 20,
                      costs=[.05] * 20, feedback=3)
    guard = CanaryGuardMaintenance(prompt_db, policy=policy(), service=PromptReleaseService(prompt_db))

    first = await guard.check_once()
    assert first["outcome"] == "pending"
    assert first["consecutiveBreaches"] == 1
    assert set(first["reasons"]) == {"success_rate_drop", "p95_regression", "cost_regression", "negative_feedback"}

    second = await guard.check_once()
    assert second["outcome"] == "rollback"
    state = await repository.state()
    assert state["canary"] is None
    assert state["status"] == "ROLLED_BACK"
    assert candidate in state["revoked"]
    events = await repository.history("events")
    assert events[0]["actor"] == "system-canary-guard"
    assert events[0]["action"] == "rollback"


@pytest.mark.asyncio
@pytest.mark.parametrize("stable_n,canary_n,price,breach", [
    (20, 40, .01, False),  # Equal unit costs, different telemetry coverage.
    (40, 20, .02, True),   # Double cost must still trigger a warning.
    (40, 20, None, False), # Unknown prices must not be treated as zero.
])
async def test_cost_comparison_uses_only_metered_requests(prompt_db, stable_n, canary_n, price, breach):
    _, _, release_id = await activate_canary(prompt_db)
    for cohort, n, unit_cost in (("stable", stable_n, .01), ("canary", canary_n, price)):
        await add_samples(prompt_db, release_id, cohort, successes=n, durations=[1] * n,
                          costs=[unit_cost] * n)
        await add_unmetered_samples(prompt_db, release_id, cohort, count=40 - n)
    report = await CanaryGuardMaintenance(prompt_db, policy=policy()).inspect()
    assert not report["samplesReady"] and report["evaluated"] is breach
    assert ("cost_regression" in report["reasons"]) is breach


@pytest.mark.asyncio
async def test_promotion_requires_both_metrics_in_each_cohort(prompt_db):
    from test_prompt_lifecycle import complete_synthetic_pair

    service = PromptReleaseService(prompt_db)
    await service.initialize("alice")
    version = await service.create_version({**builtin_bundle().roles, "main": "覆盖率检查"}, "alice", "覆盖率")
    pair = await service.pair(version.version, "alice")
    await complete_synthetic_pair(prompt_db, pair)
    gate = await service.gate(pair["stableRunId"], pair["candidateRunId"], "alice")
    live = await service.transition("canary", "alice", expected_revision=1, idempotency_key="start",
                                    gateId=gate["gateId"])
    for arm in ("stable", "canary"):
        await add_samples(prompt_db, live["releaseId"], arm, successes=100, durations=[1]*100, costs=[.01]*100)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("""UPDATE prompt_request_samples
            SET sample_json=JSON_SET(sample_json,'$.usageState','unavailable')
            WHERE cohort='canary' LIMIT 80""")
    guard = CanaryGuardMaintenance(prompt_db, policy=policy(), service=service)
    await service.record_canary_guard(live["releaseId"], evaluated=True, reasons=["p95_regression"])
    waiting = await guard.check_once()
    assert waiting["outcome"] == "insufficient" and waiting["consecutiveBreaches"] == 1
    await service.reset_canary_guard()
    with pytest.raises(ReleaseConflict, match="20/100"):
        await service.transition("promote", "alice", expected_revision=2, idempotency_key="low-usage")
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("""UPDATE prompt_request_samples SET sample_json=JSON_SET(sample_json,'$.usageState','complete')
            WHERE cohort='canary' AND sample_json->>'$.usageState'='unavailable' LIMIT 75""")
        await cur.execute("""UPDATE prompt_request_samples SET sample_json=JSON_REMOVE(sample_json,'$.durationSeconds')
            WHERE cohort='stable' LIMIT 6""")
    with pytest.raises(ReleaseConflict, match="94/100"):
        await service.transition("promote", "alice", expected_revision=2, idempotency_key="low-timing")
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("""UPDATE prompt_request_samples SET sample_json=JSON_SET(sample_json,'$.durationSeconds',1)
            WHERE cohort='stable' AND sample_json->'$.durationSeconds' IS NULL LIMIT 1""")
    promoted = await service.transition("promote", "alice", expected_revision=2, idempotency_key="covered")
    assert promoted["stable"] == version.version


@pytest.mark.asyncio
async def test_price_change_is_not_cost_regression(prompt_db):
    _, _, release_id = await activate_canary(prompt_db)
    for arm, unit_price in (("stable", .01), ("canary", .03)):
        await add_samples(prompt_db, release_id, arm, successes=20, durations=[1]*20,
                          costs=[unit_price]*20, price_id=arm)
    guard = CanaryGuardMaintenance(prompt_db, policy=policy())
    report = await guard.check_once()
    assert report["evaluated"] and not report["reasons"]
    assert report["consecutiveBreaches"] == 0


@pytest.mark.asyncio
async def test_insufficient_samples_preserve_breaches_until_healthy(prompt_db):
    repository, _candidate, release_id = await activate_canary(prompt_db)
    await add_samples(prompt_db, release_id, "stable", successes=10, durations=[1] * 10, costs=[.01] * 10)
    await add_samples(prompt_db, release_id, "canary", successes=10, durations=[1] * 10, costs=[.01] * 10)
    guard = CanaryGuardMaintenance(prompt_db, policy=policy(), service=PromptReleaseService(prompt_db))
    await repository.record_canary_guard(release_id, evaluated=True, reasons=["success_rate_drop"])
    waiting = await guard.check_once()
    assert waiting["outcome"] == "insufficient"
    assert waiting["consecutiveBreaches"] == 1
    assert (await repository.guard_state())["reasons"] == ["success_rate_drop"]

    await add_samples(prompt_db, release_id, "stable", successes=10, durations=[1] * 10, costs=[.01] * 10)
    await add_samples(prompt_db, release_id, "canary", successes=10, durations=[1] * 10, costs=[.01] * 10)
    healthy = await guard.check_once()
    assert healthy["outcome"] == "healthy"
    assert healthy["consecutiveBreaches"] == 0
    assert (await repository.guard_state())["reasons"] == []
    assert (await repository.state())["canary"] is not None


@pytest.mark.asyncio
async def test_low_timing_or_usage_coverage_is_reported_as_insufficient(prompt_db):
    repository, _candidate, release_id = await activate_canary(prompt_db)
    await add_unmetered_samples(prompt_db, release_id, "stable")
    await add_unmetered_samples(prompt_db, release_id, "canary")
    guard = CanaryGuardMaintenance(prompt_db, policy=policy(), service=PromptReleaseService(prompt_db))
    result = await guard.check_once()
    assert result["outcome"] == "insufficient"
    assert "p95_regression" not in result["reasons"]
    assert "cost_regression" not in result["reasons"]
    assert (await repository.state())["canary"] is not None


@pytest.mark.asyncio
async def test_feedback_gate_counts_only_canonical_negative_categories(prompt_db):
    repository, _candidate, release_id = await activate_canary(prompt_db)
    await add_samples(prompt_db, release_id, "stable", successes=20, durations=[1] * 20,
                      costs=[.01] * 20)
    await add_samples(prompt_db, release_id, "canary", successes=20, durations=[1] * 20,
                      costs=[.01] * 20, feedback=3)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("UPDATE answer_feedback SET category='positive_unrecognized'")
    counts = await repository.feedback_counts(release_id)
    assert counts.get("canary", 0) == 0


@pytest.mark.asyncio
async def test_feedback_gate_counts_distinct_requests_not_feedback_rows(prompt_db):
    repository, _candidate, release_id = await activate_canary(prompt_db)
    await add_samples(prompt_db, release_id, "canary", successes=20, durations=[1] * 20,
                      costs=[.01] * 20, feedback=1)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("""
            SELECT s.request_id
            FROM prompt_request_samples s
            JOIN answer_feedback f ON f.request_id=s.request_id
            WHERE s.cohort='canary'
            LIMIT 1
        """)
        request_id = (await cur.fetchone())["request_id"]
        for owner in ("bob", "carol"):
            await cur.execute("""
                INSERT INTO answer_feedback(feedback_id,request_id,owner_user_id,thread_id,category,note,question,answer)
                VALUES(%s,%s,%s,%s,'unhelpful','测试','问题','回答')
                """, (str(uuid4()), request_id, owner, f"thread-{request_id}"))
    counts = await repository.feedback_counts(release_id)
    assert counts.get("canary", 0) == 1


def test_guard_policy_rejects_unsafe_values(monkeypatch):
    monkeypatch.setenv("PROMPT_CANARY_GUARD_MIN_SAMPLES", "19")
    with pytest.raises(ValueError, match="MIN_SAMPLES"):
        CanaryGuardPolicy.from_env()


@pytest.mark.asyncio
async def test_disabling_guard_clears_persisted_breaches(prompt_db):
    repository, _candidate, release_id = await activate_canary(prompt_db)
    await repository.record_canary_guard(release_id, evaluated=True, reasons=["success_rate_drop"])
    guard = CanaryGuardMaintenance(prompt_db, policy=policy(enabled=False), service=PromptReleaseService(prompt_db))
    assert await guard.check_once() == {"outcome": "disabled"}
    state = await repository.guard_state()
    assert state["releaseId"] is None
    assert state["consecutiveBreaches"] == 0
    assert state["reasons"] == []


@pytest.mark.asyncio
async def test_guard_persists_count_and_debounces_multiple_instances(prompt_db):
    repository, _candidate, release_id = await activate_canary(prompt_db)
    assert await repository.record_canary_guard(
        release_id, evaluated=True, reasons=["success_rate_drop"], min_interval_seconds=60
    ) == 1
    assert await repository.record_canary_guard(
        release_id, evaluated=True, reasons=["success_rate_drop"], min_interval_seconds=60
    ) == 1
    assert (await repository.guard_state())["consecutiveBreaches"] == 1
    assert await repository.record_canary_guard(
        str(uuid4()), evaluated=False, reasons=[], min_interval_seconds=60
    ) == 0
    assert (await repository.guard_state())["reasons"] == []


@pytest.mark.asyncio
async def test_missing_usage_does_not_mask_failed_canary_or_allow_promotion(prompt_db):
    repo, _, release = await activate_canary(prompt_db)
    await add_samples(prompt_db, release, "stable", successes=20, durations=[1]*20, costs=[.01]*20)
    await add_samples(prompt_db, release, "canary", successes=0, durations=[10]*20, costs=[.05]*20)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("""
            UPDATE prompt_request_samples SET sample_json=JSON_SET(sample_json,'$.usageState','unavailable')
            WHERE release_id=%s AND cohort='canary' LIMIT 1
        """, (release,))
    service = PromptReleaseService(prompt_db)
    guard = CanaryGuardMaintenance(prompt_db, policy=policy(), service=service)
    pending = await guard.check_once()
    assert pending["outcome"] == "pending"
    assert set(pending["reasons"]) == {"success_rate_drop", "p95_regression"}
    advice = await service.release_advice(await repo.state(), pending["observations"],
                                          await repo.guard_state(), policy=guard.policy)
    assert advice["action"] == "observe" and not advice["samplesReady"] and not advice["costComparable"]
    assert set(advice["reasons"]) == set(pending["reasons"])
    assert (await guard.check_once())["outcome"] == "rollback"
    assert (await repo.state())["status"] == "ROLLED_BACK"
