"""Online canary guard that rolls back sustained regressions automatically."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os

from prometheus_client import Counter

from .repository import ReleaseConflict
from .service import PromptReleaseService


logger = logging.getLogger(__name__)
POLICY_VERSION = "prompt-canary-guard-v1"
MIN_COVERAGE_PERCENT = 95
CHECKS = Counter("agent_prompt_canary_guard_checks_total", "Canary guard evaluation outcomes", ("outcome",))
AUTO_ROLLBACKS = Counter(
    "agent_prompt_canary_auto_rollback_total", "Automatic canary rollbacks by reason", ("reason",)
)
ROLLBACK_REASONS = ("success_rate_drop", "p95_regression", "cost_regression", "negative_feedback")
for _reason in ROLLBACK_REASONS:
    AUTO_ROLLBACKS.labels(_reason).inc(0)


def _enabled(name, default):
    raw = os.getenv(name, "true" if default else "false").strip().lower()
    if raw not in {"true", "false", "1", "0", "yes", "no"}:
        raise ValueError(f"{name} 必须是布尔值")
    return raw in {"true", "1", "yes"}


def _number(name, default, *, kind, minimum, maximum):
    raw = os.getenv(name, str(default)).strip()
    try:
        value = kind(raw)
    except ValueError as error:
        raise ValueError(f"{name} 必须是数字") from error
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须在 {minimum}–{maximum} 之间")
    return value


@dataclass(frozen=True)
class CanaryGuardPolicy:
    enabled: bool = True
    interval_seconds: int = 60
    window_hours: int = 24
    min_samples: int = 20
    consecutive_breaches: int = 3
    success_drop: float = 0.05
    p95_ratio: float = 1.3
    p95_extra_seconds: float = 1.0
    cost_ratio: float = 1.5
    min_negative_feedback: int = 3

    @classmethod
    def from_env(cls):
        return cls(
            enabled=_enabled("PROMPT_CANARY_GUARD_ENABLED", True),
            interval_seconds=_number("PROMPT_CANARY_GUARD_INTERVAL_SECONDS", 60, kind=int, minimum=10, maximum=3600),
            window_hours=_number("PROMPT_CANARY_GUARD_WINDOW_HOURS", 24, kind=int, minimum=1, maximum=720),
            min_samples=_number("PROMPT_CANARY_GUARD_MIN_SAMPLES", 20, kind=int, minimum=20, maximum=10000),
            consecutive_breaches=_number("PROMPT_CANARY_GUARD_CONSECUTIVE_BREACHES", 3, kind=int, minimum=1, maximum=10),
            success_drop=_number("PROMPT_CANARY_GUARD_SUCCESS_DROP", 0.05, kind=float, minimum=.01, maximum=.5),
            p95_ratio=_number("PROMPT_CANARY_GUARD_P95_RATIO", 1.3, kind=float, minimum=1, maximum=5),
            p95_extra_seconds=_number("PROMPT_CANARY_GUARD_P95_EXTRA_SECONDS", 1, kind=float, minimum=0, maximum=60),
            cost_ratio=_number("PROMPT_CANARY_GUARD_COST_RATIO", 1.5, kind=float, minimum=1, maximum=10),
            min_negative_feedback=_number("PROMPT_CANARY_GUARD_NEGATIVE_FEEDBACK", 3, kind=int, minimum=1, maximum=100),
        )

    def sample_gaps(self, cohort):
        """Check each metric against this arm's completed requests, without rounding."""
        total = cohort["completedCount"]
        if total < self.min_samples:
            return [f"完成 {total} 条"]
        return [
            f"{label} {count}/{total}"
            for label, count in (("耗时", cohort["durationSamples"]), ("用量", cohort["usageSamples"]))
            if count < self.min_samples or count * 100 < total * MIN_COVERAGE_PERCENT
        ]

    def public(self):
        return {
            "policyVersion": POLICY_VERSION, "enabled": self.enabled,
            "intervalSeconds": self.interval_seconds, "windowHours": self.window_hours,
            "minSamples": self.min_samples, "consecutiveBreaches": self.consecutive_breaches,
            "minCoveragePercent": MIN_COVERAGE_PERCENT,
            "successDrop": self.success_drop, "p95Ratio": self.p95_ratio,
            "p95ExtraSeconds": self.p95_extra_seconds, "costRatio": self.cost_ratio,
            "minNegativeFeedback": self.min_negative_feedback,
        }


class CanaryGuardMaintenance:
    def __init__(self, storage, *, policy=None, service=None):
        self.storage = storage
        self.policy = policy or CanaryGuardPolicy.from_env()
        self.service = service or PromptReleaseService(storage)
        self.task: asyncio.Task | None = None

    async def inspect(self):
        state = await self.service.state()
        if not state.get("canary") or not state.get("releaseId"):
            return {"active": False, "evaluated": False, "reasons": [], "state": state,
                    "policy": self.policy.public()}
        observations = await self.service.observations(
            hours=self.policy.window_hours, release_id=state["releaseId"]
        )
        feedback = await self.service.feedback_counts(state["releaseId"], hours=self.policy.window_hours)
        return self.assess(state, observations, feedback)

    def assess(self, state, observations, feedback):
        """Evaluate a snapshot without persisting a check or advancing the guard."""
        stable, canary = observations["cohorts"]["stable"], observations["cohorts"]["canary"]
        minimum = self.policy.min_samples
        success_ready = min(stable["completedCount"], canary["completedCount"]) >= minimum
        timing_ready = min(stable["durationSamples"], canary["durationSamples"]) >= minimum
        usage_ready = min(stable["usageSamples"], canary["usageSamples"]) >= minimum
        gaps = {name: self.policy.sample_gaps(arm) for name, arm in (("stable", stable), ("canary", canary))}
        samples_ready = not any(gaps.values())
        reasons = []
        if (success_ready and stable["successRate"] is not None and canary["successRate"] is not None
                and stable["successRate"] - canary["successRate"] > self.policy.success_drop):
            reasons.append("success_rate_drop")
        if (timing_ready and stable["p95Seconds"] is not None and canary["p95Seconds"] is not None
                and canary["p95Seconds"] > stable["p95Seconds"] * self.policy.p95_ratio + self.policy.p95_extra_seconds):
            reasons.append("p95_regression")
        if usage_ready and comparable_costs(stable, canary):
            stable_cost = stable["estimatedCostUsd"] / stable["usageSamples"]
            canary_cost = canary["estimatedCostUsd"] / canary["usageSamples"]
            if stable_cost > 0 and canary_cost > stable_cost * self.policy.cost_ratio:
                reasons.append("cost_regression")
        if success_ready and feedback.get("canary", 0) >= self.policy.min_negative_feedback:
            reasons.append("negative_feedback")
        # Partial evidence may prove a regression, never a recovery or readiness to promote.
        return {
            "active": True, "evaluated": samples_ready or bool(reasons), "reasons": reasons, "state": state,
            "samplesReady": samples_ready, "usageReady": usage_ready, "sampleGaps": gaps,
            "policy": self.policy.public(), "observations": observations,
            "feedback": {"stable": feedback.get("stable", 0), "canary": feedback.get("canary", 0)},
        }

    async def check_once(self):
        if not self.policy.enabled:
            await self.service.reset_canary_guard()
            CHECKS.labels("disabled").inc()
            return {"outcome": "disabled"}
        report = await self.inspect()
        if not report["active"]:
            await self.service.reset_canary_guard()
            CHECKS.labels("idle").inc()
            return {**report, "outcome": "idle", "consecutiveBreaches": 0}
        release_id = report["state"]["releaseId"]
        count = await self.service.record_canary_guard(
            release_id, evaluated=report["evaluated"], reasons=report["reasons"],
            min_interval_seconds=self.policy.interval_seconds,
        )
        report["consecutiveBreaches"] = count
        if not report["evaluated"]:
            CHECKS.labels("insufficient").inc()
            return {**report, "outcome": "insufficient"}
        if not report["reasons"]:
            CHECKS.labels("healthy").inc()
            return {**report, "outcome": "healthy"}
        if count < self.policy.consecutive_breaches:
            CHECKS.labels("pending").inc()
            return {**report, "outcome": "pending"}

        state = report["state"]
        try:
            await self.service.transition(
                "rollback", "system-canary-guard", expected_revision=state["revision"],
                idempotency_key=f"canary-guard:{release_id}:{state['revision']}",
                automatic=True, reasonCodes=report["reasons"], consecutiveBreaches=count,
                policyVersion=POLICY_VERSION,
            )
        except ReleaseConflict as error:
            CHECKS.labels("race").inc()
            logger.warning("Canary guard rollback skipped after state changed: %s", error)
            return {**report, "outcome": "race"}
        for reason in report["reasons"]:
            AUTO_ROLLBACKS.labels(reason).inc()
        CHECKS.labels("rollback").inc()
        logger.warning("Prompt canary auto rollback release=%s reasons=%s", release_id, report["reasons"])
        return {**report, "outcome": "rollback"}

    async def run(self):
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                CHECKS.labels("error").inc()
                logger.exception("提示词试用自动止损检查失败")
            await asyncio.sleep(self.policy.interval_seconds)

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run(), name="prompt-canary-guard")

    async def close(self):
        if self.task is None:
            return
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.task = None


def comparable_costs(stable, canary):
    """Never compare mixed prices, missing price metadata or different scopes."""
    return bool(stable.get("priceFingerprint")
                and stable["priceFingerprint"] == canary.get("priceFingerprint")
                and stable["estimatedCostUsd"] is not None and canary["estimatedCostUsd"] is not None
                and stable["accountingScopes"] == canary["accountingScopes"])
