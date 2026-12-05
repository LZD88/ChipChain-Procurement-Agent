"""Verify an ERP dispatch that outlived its original chat process."""

import asyncio
from dataclasses import dataclass
from typing import Literal

import httpx

from agent.decision_repository import DecisionClaimStateError, DecisionRepository
from agent.env_utils import JAVA_API_BASE_URL, JAVA_API_PASSWORD, JAVA_API_USERNAME
from agent.mysql_storage import MySQLStorage
from mcp_server.http_base import AuthenticatedERPClient
from mcp_server.tools.order_tools import reconcile_ambiguous_order


@dataclass(frozen=True)
class ERPRecoveryResult:
    status: Literal["success", "needs_review"]
    decision_id: str | None = None
    order_id: int | None = None
    order_number: str | None = None


def _open_erp_client() -> httpx.AsyncClient | None:
    if not JAVA_API_USERNAME or not JAVA_API_PASSWORD:
        return None
    return AuthenticatedERPClient(
        base_url=JAVA_API_BASE_URL, username=JAVA_API_USERNAME, password=JAVA_API_PASSWORD,
        timeout=3.0,
    )


async def recover_erp_outcome(
    storage: MySQLStorage, *, user_id: str, thread_id: str, diagnostic_id: str,
) -> ERPRecoveryResult | None:
    """Resolve a single proven dispatch using the original ERP idempotency key."""
    async with storage.cursor() as cur:
        await cur.execute(
            "SELECT c.decision_id, c.claim_token, c.claim_state, c.order_id, c.order_number, "
            "JSON_UNQUOTE(JSON_EXTRACT(e.payload_json, '$.orderNumber')) AS dispatched_order "
            "FROM procurement_decisions d "
            "JOIN procurement_decision_claims c ON c.decision_id = d.decision_id "
            "AND c.owner_user_id = d.owner_user_id "
            "JOIN procurement_decision_events e ON e.decision_id = c.decision_id "
            "AND e.owner_user_id = c.owner_user_id AND e.event_key = CONCAT('dispatch:', c.claim_token) "
            "WHERE d.owner_user_id = %s AND d.thread_id = %s AND e.event_type = 'ERP_DISPATCHED' "
            "AND JSON_UNQUOTE(JSON_EXTRACT(e.payload_json, '$.traceId')) = %s "
            "AND JSON_UNQUOTE(JSON_EXTRACT(e.payload_json, '$.idempotencyKey')) = c.idempotency_key "
            "AND JSON_UNQUOTE(JSON_EXTRACT(e.payload_json, '$.orderRequest.orderNumber')) "
            "= JSON_UNQUOTE(JSON_EXTRACT(e.payload_json, '$.orderNumber')) LIMIT 2",
            (user_id, thread_id, diagnostic_id),
        )
        claims = await cur.fetchall()

    if not claims:
        return None
    if len(claims) != 1:
        return ERPRecoveryResult("needs_review")
    claim = claims[0]
    decision_id, order_number = claim["decision_id"], claim["dispatched_order"]
    unresolved = ERPRecoveryResult("needs_review", decision_id=decision_id, order_number=order_number)
    if claim["order_number"] not in (None, order_number):
        return unresolved

    repository = DecisionRepository(storage)
    try:
        if claim["claim_state"] == "CLAIMED":
            await repository.mark_reconciliation_required(
                decision_id, user_id, claim_token=claim["claim_token"],
                reason="服务重启后核对原订单", order_number=order_number, trace_id=diagnostic_id,
            )
        if claim["claim_state"] in {"CLAIMED", "RECONCILIATION_REQUIRED"}:
            client = _open_erp_client()
            if client is None:
                return unresolved
            async with client, asyncio.timeout(12):
                await reconcile_ambiguous_order(
                    repository, client, owner_user_id=user_id, decision_id=decision_id,
                    max_attempts=2, retry_if_absent=False,
                )
    except (DecisionClaimStateError, TimeoutError):
        # The original ERP response or a concurrent read-only lookup may have already resolved it.
        pass

    current = await repository.get_claim(decision_id, user_id)
    if (current and current["claim_token"] == claim["claim_token"] and current["claim_state"] == "SUCCEEDED"
            and current["order_number"] == order_number and type(current["order_id"]) is int
            and current["order_id"] > 0):
        return ERPRecoveryResult("success", decision_id, current["order_id"], order_number)
    return unresolved
