"""MCP adapter for deterministic procurement policies.

Scoring lives in :mod:`agent.policies.procurement`; this module owns ERP I/O
and persists actionable comparisons through the durable decision repository.
There is intentionally no process-local decision snapshot fallback.
"""

from __future__ import annotations

import hashlib
import json

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastmcp import Context, FastMCP

from agent.policies.procurement import (
    POLICY_VERSION,
    SCORE_WEIGHTS,
    ProcurementSource,
    compare_candidates,
    parse_decimal,
)
from agent.invocation_context import verify_invocation
from agent.decision_repository import DecisionEvidence, DecisionRepository
from agent.evidence_sanitizer import sanitize_request, sanitize_result, sanitize_source
from agent.policies.canonical import (
    CANONICALIZATION_VERSION,
    decision_id_from_fingerprint,
    evidence_fingerprint,
)


DECISION_TTL_SECONDS = 15 * 60

# Backward-compatible private name used by the existing MCP adapter and tests.
_decimal = parse_decimal


def build_durable_evidence(
    *,
    identity: dict[str, Any],
    request: dict[str, Any],
    source: dict[str, Any],
    result: dict[str, Any],
    now: datetime | None = None,
) -> tuple[DecisionEvidence, dict[str, Any]]:
    """Create evidence and its externally returned result without persistence I/O."""
    clean_request = sanitize_request(request)
    clean_source = sanitize_source(source)
    clean_result = sanitize_result(result)
    fingerprint = evidence_fingerprint(
        policy_version=result["policyVersion"],
        request=clean_request,
        source=clean_source,
        result=clean_result,
    )
    # Evidence content stays reproducible, while each verified acquisition has
    # its own owner/thread/nonce-scoped ID. Repeating a comparison must not
    # collide with an expired or claimed historic decision. Existing decisions
    # and callers without an invocation nonce retain their legacy ID format.
    nonce = identity.get("nonce")
    identity_hash = hashlib.sha256(json.dumps(
        [fingerprint, identity["sub"], identity["thread"], nonce],
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest() if nonce else fingerprint
    decision_id = decision_id_from_fingerprint(identity_hash)
    created = now or datetime.now(timezone.utc).replace(tzinfo=None)
    evidence = DecisionEvidence(
        decision_id=decision_id,
        owner_user_id=identity["sub"],
        thread_id=identity["thread"],
        policy_version=result["policyVersion"],
        canonicalization_version=CANONICALIZATION_VERSION,
        evidence_fingerprint=fingerprint,
        request=clean_request,
        source=clean_source,
        result=clean_result,
        trace_id=identity["trace"],
        created_at=created,
        expires_at=created + timedelta(seconds=DECISION_TTL_SECONDS),
    )
    returned = {
        **result,
        "decisionId": decision_id,
        "evidenceFingerprint": fingerprint,
        "traceId": identity["trace"],
    }
    return evidence, returned


class QuoteCandidateLimitError(ValueError):
    pass


async def _load_quote_candidates(http_client, part_name: str) -> ProcurementSource:
    response = await http_client.get("/procurement/quote-candidates", params={"name": part_name})
    if response.status_code == 409:
        try:
            conflict = response.json().get("data")
        except (ValueError, AttributeError):
            conflict = None
        if isinstance(conflict, dict) and conflict.get("reason") == "TOO_MANY_CANDIDATES":
            raise QuoteCandidateLimitError("候选物料过多，请使用更精确的型号或料号。")
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != 200:
        raise RuntimeError(
            f"ERP API 失败: code={payload.get('code')}, message={payload.get('message')}"
        )
    data = payload["data"]
    if data.get("orderQuoteVersion") != 3:
        raise RuntimeError("当前 ERP 无法在建单时复核报价，请核对助手和 ERP 版本。")
    return ProcurementSource(
        parts=data["parts"], suppliers=data["suppliers"], inventories=data["inventories"],
    )


def register_procurement_tools(mcp: FastMCP) -> None:
    @mcp.tool(name="procurement_compare")
    async def compare_procurement(
        part_name: str,
        quantity: int,
        budget: Optional[float] = None,
        max_lead_time_days: Optional[int] = None,
        unit: Optional[str] = None,
        invocation_envelope: dict | None = None,
        ctx: Context = None,
    ) -> dict:
        """使用固定版本规则进行供应商比价和推荐，并返回可审计决策ID。

        用户明确说了计量单位时务必原样传入 unit，不得换算或丢弃。
        AI 只能解释本工具结果，不得自行改写分数、淘汰原因或推荐候选。若
        recommendedPartId 为空，表示没有候选通过预算、交期、MOQ 与供应商状态等
        硬约束，此时不得创建订单。
        """
        try:
            lifespan = ctx.request_context.lifespan_context
            identity = verify_invocation(
                invocation_envelope,
                audience="procurement_compare",
                replay_guard=lifespan.get("invocation_replay_guard"),
            )
            candidates = await _load_quote_candidates(lifespan["http_client"], part_name.strip())
            source = candidates.model_dump()
            result = compare_candidates(
                part_name=part_name,
                quantity=quantity,
                unit=unit,
                budget=parse_decimal(budget),
                max_lead_time_days=max_lead_time_days,
                **source,
            )
            evidence, returned = build_durable_evidence(
                identity=identity,
                request=result["request"],
                source=source,
                result=result,
            )
            repository = DecisionRepository(lifespan.get("decision_storage"))
            await repository.insert(evidence)
            return returned
        except QuoteCandidateLimitError as exc:
            return {
                "error": str(exc),
                "errorCode": "TOO_MANY_CANDIDATES",
                "policyVersion": POLICY_VERSION,
                "recommendedPartId": None,
            }
        except Exception as exc:
            return {
                "error": str(exc),
                "policyVersion": POLICY_VERSION,
                "recommendedPartId": None,
            }


__all__ = [
    "POLICY_VERSION",
    "SCORE_WEIGHTS",
    "build_durable_evidence",
    "compare_candidates",
    "register_procurement_tools",
]
