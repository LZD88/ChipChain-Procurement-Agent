import random
import hashlib
import json
import secrets
import asyncio
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from fastmcp import FastMCP, Context
from agent.decision_repository import (
    DecisionClaimedError,
    DecisionIntegrityError,
    DecisionRepository,
    DecisionUnavailableError,
)
from agent.invocation_context import verify_invocation
from agent.order_amendment import amendment_digest, amendment_problem, approved_amendment
from agent.policies.part_match import SPEC_FIELDS
from agent.policies.procurement import POLICY_VERSION

from typing import Optional, List

GROUP_NAME = "order"


class OrderDecisionValidationError(ValueError):
    """The requested order does not exactly match durable decision evidence."""


@dataclass(frozen=True)
class AuthorizedOrderClaim:
    claim_token: str
    idempotency_key: str
    evidence: dict
    quote: dict | None = None


def _positive_decimal(value) -> Optional[Decimal]:
    try:
        parsed = Decimal(str(value))
        return parsed if parsed > 0 and parsed.as_tuple().exponent >= -2 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _generate_order_number() -> str:
    """生成订单编号：PO + 年月日(8位) + 3位随机数字"""
    today = datetime.now().strftime("%Y%m%d")
    suffix = str(random.randint(0, 999)).zfill(3)
    return f"PO{today}{suffix}"


def _idempotency_key(decision_id: str, order_detail: List[dict], expected_delivery_date: Optional[str]) -> str:
    canonical = json.dumps({
        "decisionId": decision_id,
        "orderDetail": order_detail,
        "expectedDeliveryDate": expected_delivery_date,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "agent-order:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _deterministic_order_number(decision_id: str) -> str:
    digest = hashlib.sha256(decision_id.encode("utf-8")).hexdigest()[:10].upper()
    return f"POA{datetime.now().strftime('%Y%m%d')}{digest}"


def _erp_audit_request_id(idempotency_key: str) -> str:
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:32].upper()
    return f"ERP-AUD-{digest}"


def _utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def validate_order_evidence(
    evidence: dict | None,
    *,
    policy_version: str,
    order_detail: List[dict],
    now: datetime | None = None,
) -> dict:
    """Validate expiry and exact order fields against verified stored evidence."""
    if evidence is None or evidence.get("purged_at") is not None:
        raise OrderDecisionValidationError("采购决策不存在或不可用，请重新执行 procurement_compare")

    current = _utc_naive(now or datetime.now(timezone.utc))
    expires_at = evidence.get("expires_at")
    if not isinstance(expires_at, datetime) or _utc_naive(expires_at) <= current:
        raise OrderDecisionValidationError("采购决策已过期，请重新比价并确认")

    result = evidence.get("result") or {}
    if (policy_version != POLICY_VERSION or evidence.get("policy_version") != policy_version
            or result.get("policyVersion") != policy_version):
        raise OrderDecisionValidationError("采购决策规则版本不匹配，请重新比价并确认")
    if len(order_detail) != 1:
        raise OrderDecisionValidationError("订单明细与采购决策证据不一致")

    recommended_id = result.get("recommendedPartId")
    recommended = next(
        (
            item for item in result.get("candidates", [])
            if item.get("partId") == recommended_id and item.get("eligible") is True
        ),
        None,
    )
    if recommended_id is None or recommended is None:
        raise OrderDecisionValidationError("采购决策没有可下单的合格推荐")

    detail = order_detail[0]
    requested_price = _positive_decimal(detail.get("unitPrice"))
    expected_price = _positive_decimal(recommended.get("unitPrice"))
    if (detail.get("partId") != recommended_id
            or detail.get("quantity") != recommended.get("quantity")
            or requested_price is None
            or expected_price is None
            or requested_price != expected_price):
        raise OrderDecisionValidationError("订单物料、数量或价格与采购决策证据不一致")
    return recommended


def _approved_quote(recommended: dict, expires_at: datetime) -> dict:
    """Bind the ERP write to the approved recommendation, never to fields from a tool argument."""
    fields = (
        "partId", "partCode", "partName", *SPEC_FIELDS, "supplierId", "supplierName", "creditRating", "minOrderQuantity",
        "leadTimeDays", "quantity", "unitPrice", "partQuoteRevision", "supplierQuoteRevision",
    )
    expiry = _utc_naive(expires_at).replace(tzinfo=timezone.utc)
    return {**{field: recommended.get(field) for field in fields},
            "expiresAtEpochMs": int(expiry.timestamp() * 1000)}


async def authorize_order_from_evidence(
    repository: DecisionRepository,
    *,
    owner_user_id: str,
    decision_id: str,
    policy_version: str,
    order_detail: List[dict],
    expected_delivery_date: Optional[str] = None,
    now: datetime | None = None,
    claim_token: str | None = None,
    original: dict | None = None,
    thread_id: str | None = None,
) -> AuthorizedOrderClaim:
    """Verify owner-scoped evidence, then atomically claim it before ERP dispatch."""
    current = _utc_naive(now or datetime.now(timezone.utc))
    evidence = await repository.get_for_owner(decision_id, owner_user_id)
    recommended = validate_order_evidence(
        evidence,
        policy_version=policy_version,
        order_detail=order_detail,
        now=current,
    )
    quote = _approved_quote(recommended, evidence["expires_at"])
    quote.update(decisionId=decision_id, budget=(evidence.get("request") or {}).get("budget"))
    token = claim_token or secrets.token_hex(32)
    idempotency_key = _idempotency_key(decision_id, order_detail, expected_delivery_date)
    if original is not None:
        if evidence.get("thread_id") != thread_id:
            raise OrderDecisionValidationError("请在当前会话为原订单重新比价并审批。")
        if problem := amendment_problem(original, evidence, recommended):
            raise OrderDecisionValidationError(problem)
        quote["originalDecisionId"] = original["decision_id"]
        idempotency_key = "agent-update:" + decision_id
    await repository.claim(
        decision_id,
        owner_user_id,
        claim_token=token,
        idempotency_key=idempotency_key,
        lease_expires_at=current + timedelta(seconds=30),
        now=current,
    )
    return AuthorizedOrderClaim(
        claim_token=token,
        idempotency_key=idempotency_key,
        evidence=evidence,
        quote=quote,
    )


def _response_trace_id(response, fallback: str) -> str:
    return response.headers.get("X-Trace-Id") or fallback


def _erp_audit_ref(response, data: dict) -> str | None:
    return (
        response.headers.get("X-ERP-Audit-Ref")
        or data.get("erpAuditRef")
        or data.get("auditRef")
    )


async def _reconciliation_result(
    repository: DecisionRepository,
    *,
    owner_user_id: str,
    decision_id: str,
    authorization: AuthorizedOrderClaim,
    order_number: str,
    trace_id: str,
    reason: str,
) -> dict:
    await repository.mark_reconciliation_required(
        decision_id,
        owner_user_id,
        claim_token=authorization.claim_token,
        reason=reason,
        order_number=order_number,
        trace_id=trace_id,
    )
    return {
        "error": reason,
        "reconciliationRequired": True,
        "orderNumber": order_number,
        "traceId": trace_id,
    }


def _quote_rejection(payload: dict) -> dict:
    data = payload.get("data")
    code = data.get("reason") if isinstance(data, dict) else None
    if code == "ORDER_REVISION_CONFLICT":
        return {"errorCode": code, "requiresReapproval": True, "requiresRequote": True}
    if code in ("QUOTE_REQUIRED", "QUOTE_CHANGED", "QUOTE_EXPIRED", "ORIGINAL_BUDGET_EXCEEDED", "ORIGINAL_ORDER_REQUIRED"):
        return {"errorCode": code, "requiresRequote": True}
    return {}


async def _send_order(client, request: dict, key: str, trace_id: str, audit_id: str):
    """The persisted operation determines both the first write and an authorized retry."""
    headers = {"Idempotency-Key": key, "X-Trace-Id": trace_id, "X-Request-Id": audit_id}
    if key.startswith("agent-update:"):
        target = request["orderId"]
        body = {k: v for k, v in request.items() if k not in {"orderId", "orderNumber"}}
        return await client.put(f"/orders/update/{target}", json=body, headers=headers)
    return await client.post("/orders/create", json=request, headers=headers)


def _matches_order(order, number: str, request: dict) -> bool:
    if not isinstance(order, dict) or type(order.get("id")) is not int or order["id"] <= 0:
        return False
    if "orderId" in request:
        # The immutable ID binds a change to its order, even for pre-upgrade receipts.
        return (request["orderId"] == order["id"] and isinstance(order.get("orderNumber"), str)
                and bool(order["orderNumber"].strip()))
    return order.get("orderNumber") == number


async def dispatch_claimed_order(
    repository: DecisionRepository,
    http_client,
    *,
    owner_user_id: str,
    decision_id: str,
    authorization: AuthorizedOrderClaim,
    request_data: dict,
    trace_id: str,
) -> dict:
    """Dispatch a claimed order and persist an unambiguous lifecycle outcome."""
    request_data = {**request_data, "quote": authorization.quote}
    order_number = request_data["orderNumber"]
    audit_request_id = _erp_audit_request_id(authorization.idempotency_key)
    await repository.append_event(
        decision_id,
        owner_user_id,
        "ERP_DISPATCHED",
        actor_user_id=owner_user_id,
        event_key=f"dispatch:{authorization.claim_token}",
        payload={
            "orderNumber": order_number,
            "traceId": trace_id,
            "idempotencyKey": authorization.idempotency_key,
            "erpAuditRequestId": audit_request_id,
            "orderRequest": request_data,
        },
    )
    try:
        response = await _send_order(
            http_client, request_data, authorization.idempotency_key, trace_id, audit_request_id,
        )
    except Exception as exc:
        return await _reconciliation_result(
            repository,
            owner_user_id=owner_user_id,
            decision_id=decision_id,
            authorization=authorization,
            order_number=order_number,
            trace_id=trace_id,
            reason=f"ERP 请求发送后结果不明确: {exc}",
        )

    resolved_trace = _response_trace_id(response, trace_id)
    if response.status_code >= 500:
        return await _reconciliation_result(
            repository,
            owner_user_id=owner_user_id,
            decision_id=decision_id,
            authorization=authorization,
            order_number=order_number,
            trace_id=resolved_trace,
            reason=f"ERP 请求发送后返回 {response.status_code}，结果需要核对",
        )

    try:
        payload = response.json()
    except Exception as exc:
        return await _reconciliation_result(
            repository,
            owner_user_id=owner_user_id,
            decision_id=decision_id,
            authorization=authorization,
            order_number=order_number,
            trace_id=resolved_trace,
            reason=f"ERP 返回无法确认的响应: {exc}",
        )

    api_code = payload.get("code")
    if response.status_code >= 400 or api_code != 200:
        message = payload.get("message") or f"HTTP {response.status_code}"
        rejection = _quote_rejection(payload)
        await repository.resolve_claim(
            decision_id,
            owner_user_id,
            claim_token=authorization.claim_token,
            state="REJECTED",
            order_number=order_number,
            trace_id=resolved_trace,
            outcome={
                "idempotencyOutcome": "REJECTED",
                **rejection,
                "httpStatus": response.status_code,
                "apiCode": api_code,
                "message": str(message),
            },
        )
        return {"error": str(message) if rejection else f"API error: code={api_code}, message={message}", **rejection}

    data = payload.get("data")
    if not _matches_order(data, order_number, request_data):
        return await _reconciliation_result(
            repository,
            owner_user_id=owner_user_id,
            decision_id=decision_id,
            authorization=authorization,
            order_number=order_number,
            trace_id=resolved_trace,
            reason="ERP 返回成功但缺少匹配的订单标识，结果需要核对",
        )

    replayed = response.headers.get("Idempotency-Replayed", "false").lower() == "true"
    audit_ref = _erp_audit_ref(response, data)
    await repository.resolve_claim(
        decision_id,
        owner_user_id,
        claim_token=authorization.claim_token,
        state="SUCCEEDED",
        order_number=data["orderNumber"],
        order_id=data["id"],
        trace_id=resolved_trace,
        erp_audit_ref=audit_ref,
        outcome={
            "idempotencyOutcome": "REPLAYED" if replayed else (
                "UPDATED" if "orderId" in request_data else "CREATED"
            ),
            "erpAuditRefStatus": "AVAILABLE" if audit_ref else "PENDING",
        },
    )
    return data


async def _resolved_order(
    repository: DecisionRepository, owner: str, decision_id: str, *, order_number: str | None,
    details: list[dict], expected_delivery_date: str | None, remark: str,
) -> dict | None:
    """Only an identical, owner-scoped completed request can reuse the original order."""
    claim = await repository.get_claim(decision_id, owner)
    if not claim:
        return None
    if claim["claim_state"] == "REJECTED":
        return {"error": "该订单申请已被拒绝，请重新比价并确认。", "requiresRequote": True}
    if claim["claim_state"] != "SUCCEEDED":
        return None
    key = _idempotency_key(decision_id, details, expected_delivery_date)
    events = await repository.events_for_owner(decision_id, owner)
    original = _dispatch_payload(events, key).get("orderRequest") or {}
    if (key != claim["idempotency_key"] or not claim["order_id"] or not claim["order_number"]
            or order_number not in (None, claim["order_number"])
            or original.get("orderNumber") != claim["order_number"] or original.get("remark") != remark):
        return {"error": "该决策已建单，不能更改原申请。请核对原单。"}
    return {"id": claim["order_id"], "orderNumber": claim["order_number"], "replayed": True}


def _dispatch_payload(events: list[dict], key: str) -> dict:
    return next((event["payload"] for event in reversed(events)
                 if event.get("event_type") == "ERP_DISPATCHED"
                 and (event.get("payload") or {}).get("idempotencyKey") == key), {})


async def reconcile_ambiguous_order(
    repository: DecisionRepository,
    http_client,
    *,
    owner_user_id: str,
    decision_id: str,
    max_attempts: int = 3,
    retry_if_absent: bool = False,
    retry_delay_seconds: float = 0.25,
) -> dict:
    """Bounded reconciliation using ERP idempotency state and the exact stored request."""
    if max_attempts < 1 or max_attempts > 5:
        raise ValueError("reconciliation attempts must be between 1 and 5")
    claim = await repository.get_claim(decision_id, owner_user_id)
    if not claim or claim.get("claim_state") != "RECONCILIATION_REQUIRED":
        raise OrderDecisionValidationError("采购决策没有待协调的订单结果")

    events = await repository.events_for_owner(decision_id, owner_user_id)
    dispatch_payload = _dispatch_payload(events, claim["idempotency_key"])
    order_request = dispatch_payload.get("orderRequest")
    order_number = claim.get("order_number") or dispatch_payload.get("orderNumber")
    trace_id = claim.get("trace_id") or dispatch_payload.get("traceId")
    if not isinstance(order_request, dict) or not order_number or not trace_id:
        raise OrderDecisionValidationError("待协调订单缺少原始派发证据")

    idempotency_key = claim["idempotency_key"]
    audit_request_id = _erp_audit_request_id(idempotency_key)
    last_error = "ERP 幂等状态仍未确定"
    for attempt in range(1, max_attempts + 1):
        await repository.append_event(
            decision_id,
            owner_user_id,
            "RECONCILIATION_CHECK",
            actor_user_id=owner_user_id,
            event_key=f"reconciliation-check:{claim['claim_token']}:{attempt}",
            payload={"attempt": attempt, "maxAttempts": max_attempts},
        )
        try:
            response = await http_client.get(f"/orders/idempotency/{idempotency_key}")
            payload = response.json()
        except Exception as exc:
            last_error = f"ERP 幂等查询失败: {exc}"
            if attempt < max_attempts and retry_delay_seconds:
                await asyncio.sleep(retry_delay_seconds)
            continue

        if response.status_code >= 500 or payload.get("code") != 200:
            last_error = (
                f"ERP 幂等查询未成功: HTTP {response.status_code}, "
                f"code={payload.get('code')}"
            )
            if attempt < max_attempts and retry_delay_seconds:
                await asyncio.sleep(retry_delay_seconds)
            continue

        lookup = payload.get("data") or {}
        status = lookup.get("status")
        if status == "COMPLETED":
            order = lookup.get("order") or {}
            if not _matches_order(order, order_number, order_request):
                last_error = "ERP 幂等结果与派发订单标识不一致"
                break
            resolved_trace = _response_trace_id(response, trace_id)
            await repository.resolve_claim(
                decision_id,
                owner_user_id,
                claim_token=claim["claim_token"],
                state="SUCCEEDED",
                order_number=order["orderNumber"],
                order_id=order["id"],
                trace_id=resolved_trace,
                erp_audit_ref=audit_request_id,
                outcome={
                    "idempotencyOutcome": "RECONCILED_EXISTING",
                    "erpAuditRefStatus": "AVAILABLE",
                    "reconciliationAttempts": attempt,
                },
            )
            return {**order, "reconciled": True, "createdDuringReconciliation": False}

        if status == "PROCESSING":
            last_error = "ERP 幂等请求仍在处理中"
            if attempt < max_attempts and retry_delay_seconds:
                await asyncio.sleep(retry_delay_seconds)
            continue

        if status != "ABSENT":
            last_error = f"ERP 返回未知幂等状态: {status}"
            break
        if not retry_if_absent:
            # ABSENT describes the idempotency key, not the purchase order.
            if idempotency_key.startswith("agent-update:"):
                return {
                    "error": "ERP 暂未查到本次改单记录。请核对原单，先不要重复提交。",
                    "errorCode": "AMENDMENT_RECORD_NOT_FOUND",
                    "reconciliationRequired": True,
                    "retryAllowed": False,
                }
            return {
                "error": "ERP 确认订单不存在，但当前策略不允许自动重试",
                "reconciliationRequired": True,
                "retryAllowed": False,
            }

        await repository.append_event(
            decision_id,
            owner_user_id,
            "RECONCILIATION_RETRY_DISPATCHED",
            actor_user_id=owner_user_id,
            event_key=f"reconciliation-retry:{claim['claim_token']}",
            payload={
                "orderNumber": order_number,
                "traceId": trace_id,
                "idempotencyKey": idempotency_key,
            },
        )
        try:
            retry_response = await _send_order(
                http_client, order_request, idempotency_key, trace_id, audit_request_id,
            )
            retry_payload = retry_response.json()
        except Exception as exc:
            return {
                "error": f"协调重试后结果仍不明确: {exc}",
                "reconciliationRequired": True,
                "retryAllowed": True,
            }

        resolved_trace = _response_trace_id(retry_response, trace_id)
        if retry_response.status_code >= 500:
            return {
                "error": f"协调重试返回 {retry_response.status_code}，结果仍需核对",
                "reconciliationRequired": True,
                "retryAllowed": True,
            }
        if retry_response.status_code >= 400 or retry_payload.get("code") != 200:
            message = retry_payload.get("message") or f"HTTP {retry_response.status_code}"
            rejection = _quote_rejection(retry_payload)
            await repository.resolve_claim(
                decision_id,
                owner_user_id,
                claim_token=claim["claim_token"],
                state="REJECTED",
                order_number=order_number,
                trace_id=resolved_trace,
                outcome={
                    "idempotencyOutcome": "RECONCILIATION_RETRY_REJECTED",
                    **rejection,
                    "message": str(message),
                },
            )
            return {"error": f"协调重试被 ERP 拒绝: {message}", "reconciled": True, **rejection}

        order = retry_payload.get("data") or {}
        if not _matches_order(order, order_number, order_request):
            return {
                "error": "协调重试返回成功但订单标识不明确",
                "reconciliationRequired": True,
                "retryAllowed": True,
            }
        audit_ref = _erp_audit_ref(retry_response, order) or audit_request_id
        await repository.resolve_claim(
            decision_id,
            owner_user_id,
            claim_token=claim["claim_token"],
            state="SUCCEEDED",
            order_number=order["orderNumber"],
            order_id=order["id"],
            trace_id=resolved_trace,
            erp_audit_ref=audit_ref,
            outcome={
                "idempotencyOutcome": "RECONCILIATION_RETRY_UPDATED" if "orderId" in order_request else "RECONCILIATION_RETRY_CREATED",
                "erpAuditRefStatus": "AVAILABLE",
                "reconciliationAttempts": attempt,
            },
        )
        return {**order, "reconciled": True, "createdDuringReconciliation": "orderId" not in order_request}

    return {
        "error": last_error,
        "reconciliationRequired": True,
        "attempts": max_attempts,
    }


def _prepare_create_request(data: dict) -> dict:
    """仅为创建请求生成订单号；时间、金额、状态和创建人均由 ERP 服务端生成。"""
    # 自动生成 orderNumber
    if not data.get("orderNumber"):
        data["orderNumber"] = _generate_order_number()

    return _serialize_request(data)


def _serialize_request(data: dict) -> dict:
    """递归处理：Decimal → float，date/datetime → ISO 字符串"""
    for key, value in data.items():
        if isinstance(value, Decimal):
            data[key] = float(value)
        elif hasattr(value, "isoformat"):
            data[key] = value.isoformat()
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    _serialize_request(item)
        elif isinstance(value, dict):
            _serialize_request(value)
    return data


async def _amend_order(repository: DecisionRepository, client, identity: dict, args: dict) -> dict:
    owner, thread = identity["sub"], identity["thread"]
    order_id, details = args["order_id"], args["order_detail"]
    if order_id <= 0 or (details is None and args["expected_delivery_date"] is None and args["remark"] is None):
        return {"error": "请指定原订单和需要修改的内容。"}
    if details is not None and not args["decision_id"]:
        return {"error": "修改明细必须重新比价并审批，未修改原订单。", "requiresRequote": True}
    original = await repository.original_order(owner, order_id)
    if not original:
        return {"error": "无法核对当前用户的原订单，未执行修改。"}
    decision_id = args["decision_id"] if details is not None else original["decision_id"]
    events = await repository.events_for_owner(decision_id, owner)
    approval = approved_amendment(events, thread, amendment_digest(args))
    if not approval:
        return {"error": "没有与本次修改匹配的人工批准记录，未修改原订单。"}
    patch = {key: value for key, value in (
        ("expectedDeliveryDate", args["expected_delivery_date"]), ("remark", args["remark"]),
    ) if value is not None}
    # Legacy approvals can recover receipts, but must never authorize a fresh write.
    claim = await repository.get_claim(decision_id, owner) if details is not None else None
    revision, number = approval.get("orderRevision"), approval.get("orderNumber")
    if not claim and (type(revision) is not int or revision < 0 or not isinstance(number, str) or not number.strip()):
        return {"error": "旧申请缺少订单版本，请重新发起修改并确认。", "requiresReapproval": True}
    if details is None:
        # An approval for a note/date cannot be reused to overwrite a later change.
        approval_id = approval["approvalRequestId"]
        if not await repository.append_event(
                decision_id, owner, "METADATA_UPDATE_DISPATCHED", actor_user_id=owner,
                event_key=f"metadata:{approval_id}",
                payload={"orderId": order_id, "approvalRequestId": approval_id,
                         "orderRevision": revision, "orderNumber": number}):
            return {"error": "这次修改已提交，请核对原单。"}
        response = await client.put(f"/orders/update/{order_id}", json={**patch, "orderRevision": revision})
        payload = response.json()
        if response.status_code >= 400 or payload.get("code") != 200:
            if _quote_rejection(payload).get("errorCode") == "ORDER_REVISION_CONFLICT":
                return {"error": payload.get("message") or "请核对最新订单并重新确认。",
                        "errorCode": "ORDER_REVISION_CONFLICT", "requiresReapproval": True}
            return {"error": payload.get("message") or "更新失败，请核对原单。"}
        return payload["data"]

    if (len(details) != 1 or set(details[0]) - {"partId", "quantity", "unitPrice", "remark"}
            or type(details[0].get("partId")) is not int or type(details[0].get("quantity")) is not int):
        return {"error": "请使用新比价推荐的单项明细。", "requiresRequote": True}
    request = {**patch, "orderId": order_id, "orderDetail": details}
    if claim:
        key = "agent-update:" + decision_id
        sent = _dispatch_payload(events, key).get("orderRequest") or {}
        business = {k: v for k, v in sent.items() if k not in {"quote", "orderRevision", "orderNumber"}}
        if claim["idempotency_key"] != key or business != request:
            return {"error": "该决策已用于其他申请，不能改写。", "requiresRequote": True}
        if claim["claim_state"] == "SUCCEEDED":
            return {"id": claim["order_id"], "orderNumber": claim["order_number"], "replayed": True}
        if claim["claim_state"] == "RECONCILIATION_REQUIRED":
            return await reconcile_ambiguous_order(repository, client, owner_user_id=owner, decision_id=decision_id)
        if claim["claim_state"] == "REJECTED":
            return {"error": "原申请已失效，请重新比价并审批。", "requiresRequote": True}
        return {"error": "改单结果待核对，请勿重复提交。"}
    request.update(orderNumber=number, orderRevision=revision)
    authorization = await authorize_order_from_evidence(
        repository, owner_user_id=owner, decision_id=decision_id, policy_version=args["policy_version"],
        order_detail=details, original=original, thread_id=thread,
    )
    result = await dispatch_claimed_order(
        repository, client, owner_user_id=owner, decision_id=decision_id, authorization=authorization,
        request_data=request, trace_id=identity["trace"],
    )
    if result.get("reconciliationRequired"):
        return await reconcile_ambiguous_order(repository, client, owner_user_id=owner, decision_id=decision_id)
    return result


def register_order_tools(mcp: FastMCP):
    """注册订单分组的所有工具"""

    @mcp.tool(name=f"{GROUP_NAME}_create")
    async def create_order(
        order_detail: List[dict],
        decision_id: str,
        order_number: Optional[str] = None,
        expected_delivery_date: Optional[str] = None,
        policy_version: str = POLICY_VERSION,
        remark: Optional[str] = None,
        invocation_envelope: dict | None = None,
        ctx: Context = None,
    ) -> dict:
        """
        创建采购订单（POST /orders/create）。

        orderNumber 不传则自动生成（规则：PO+年月日+3位随机数字）。
        orderDetail 必填，至少包含一个明细项；每项需提供 partId、quantity、unitPrice。
        decisionId 必须来自 procurement_compare 的原始结果，用于审计回放。

        Args:
            order_detail: 订单明细列表，每项需提供 partId, quantity, unitPrice，可选 remark
            decision_id: procurement_compare 返回的决策 ID
            order_number: 订单编号（唯一标识），不传则自动生成
            expected_delivery_date: 预计交货日期，格式 yyyy-MM-dd
            policy_version: 比价规则版本，必须与决策结果一致
            remark: 备注
        """
        lifespan = ctx.request_context.lifespan_context
        try:
            identity = verify_invocation(
                invocation_envelope,
                audience="order_create",
                replay_guard=lifespan.get("invocation_replay_guard"),
            )
        except Exception as exc:
            return {"error": str(exc)}
        http_client = lifespan.get("http_client")

        if not decision_id or not decision_id.startswith("DEC-"):
            return {"error": "创建订单必须携带 procurement_compare 返回的有效 decision_id"}
        if not order_detail:
            return {"error": "订单至少需要一项物料明细"}
        allowed_detail_fields = {"partId", "quantity", "unitPrice", "remark"}
        for detail in order_detail:
            if not isinstance(detail, dict) or set(detail) - allowed_detail_fields:
                return {"error": "订单明细只允许 partId、quantity、unitPrice、remark 字段"}
            if not isinstance(detail.get("partId"), int) or not isinstance(detail.get("quantity"), int) \
                    or detail["quantity"] <= 0 or _positive_decimal(detail.get("unitPrice")) is None:
                return {"error": "订单明细必须包含有效的 partId、正整数 quantity 和正数 unitPrice"}
        audit_remark = f"decisionId={decision_id}; policyVersion={policy_version}"
        order_remark = f"{audit_remark}; {remark}" if remark else audit_remark
        repository = DecisionRepository(lifespan.get("decision_storage"))
        try:
            previous = await _resolved_order(
                repository, identity["sub"], decision_id, order_number=order_number,
                details=order_detail, expected_delivery_date=expected_delivery_date, remark=order_remark,
            )
            if previous is not None:
                return previous
            if policy_version != POLICY_VERSION:
                return {"error": "采购规则已更新，请重新比价并确认后再下单", "requiresRequote": True}
            deterministic_order_number = _deterministic_order_number(decision_id)
            if order_number is not None and order_number != deterministic_order_number:
                return {"error": "订单编号由决策确定，不允许改写"}
            authorization = await authorize_order_from_evidence(
                repository,
                owner_user_id=identity["sub"],
                decision_id=decision_id,
                policy_version=policy_version,
                order_detail=order_detail,
                expected_delivery_date=expected_delivery_date,
            )
        except DecisionClaimedError:
            return {"error": "采购决策已被认领或用于创建订单，不允许重复使用"}
        except DecisionUnavailableError:
            return {"error": "采购决策不存在、已过期或不可用，请重新比价并确认", "requiresRequote": True}
        except OrderDecisionValidationError as exc:
            return {"error": str(exc), "requiresRequote": True}
        except DecisionIntegrityError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            return {"error": f"采购决策校验或认领失败: {exc}"}

        # 构建请求体（映射到 API 字段名）
        request_data = {}
        request_data["orderNumber"] = deterministic_order_number
        if expected_delivery_date is not None:
            request_data["expectedDeliveryDate"] = expected_delivery_date
        request_data["remark"] = order_remark
        if order_detail is not None:
            request_data["orderDetail"] = order_detail

        request_data = _prepare_create_request(request_data)

        try:
            dispatch_result = await dispatch_claimed_order(
                repository,
                http_client,
                owner_user_id=identity["sub"],
                decision_id=decision_id,
                authorization=authorization,
                request_data=request_data,
                trace_id=identity["trace"],
            )
            if not dispatch_result.get("reconciliationRequired"):
                return dispatch_result
            return await reconcile_ambiguous_order(
                repository,
                http_client,
                owner_user_id=identity["sub"],
                decision_id=decision_id,
                max_attempts=int(os.getenv("ORDER_RECONCILIATION_MAX_ATTEMPTS", "3")),
                retry_if_absent=(
                    os.getenv("ORDER_RECONCILIATION_RETRY_IF_ABSENT", "false").lower()
                    == "true"
                ),
            )
        except Exception as exc:
            return {"error": f"订单结果持久化失败: {exc}"}

    @mcp.tool(name=f"{GROUP_NAME}_update")
    async def update_order(
        order_id: int,
        order_detail: Optional[List[dict]] = None,
        expected_delivery_date: Optional[str] = None,
        remark: Optional[str] = None,
        decision_id: Optional[str] = None,
        policy_version: str = POLICY_VERSION,
        invocation_envelope: dict | None = None,
        ctx: Context = None,
    ) -> dict:
        """仅更新本人待审核订单。修改明细须按原预算重新比价并审批。

        order_id 是原订单 ID。只改预计交期或备注时，不传 order_detail 和 decision_id。
        替换明细时，传本次新比价的 decision_id、policy_version 及推荐的唯一一项
        order_detail（partId、quantity、unitPrice）。不允许提高原预算或修改状态。
        """
        lifespan = ctx.request_context.lifespan_context
        try:
            identity = verify_invocation(
                invocation_envelope, audience="order_update", replay_guard=lifespan.get("invocation_replay_guard"),
            )
            args = dict(order_id=order_id, order_detail=order_detail, expected_delivery_date=expected_delivery_date,
                        remark=remark, decision_id=decision_id, policy_version=policy_version)
            return await _amend_order(DecisionRepository(lifespan["decision_storage"]), lifespan["http_client"],
                                      identity, args)
        except (OrderDecisionValidationError, DecisionUnavailableError) as exc:
            return {"error": str(exc), "requiresRequote": True}
        except DecisionClaimedError:
            return {"error": "该决策已用于其他申请，请先核对订单状态。"}
        except Exception:
            return {"error": "未能确认改单结果，请核对审批记录和 ERP 原单。"}

    @mcp.tool(name=f"{GROUP_NAME}_search_details")
    async def search_order_details(
        part_name: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        ctx: Context = None,
    ) -> list:
        """
        搜索采购订单明细。

        支持按零部件名称、日期范围筛选，所有参数均为可选。
        返回的每条明细包含零部件详情（partDetail）及供应商信息（supplier）。

        Args:
            part_name: 零部件名称（模糊查询），可选
            start_date: 开始日期（yyyy-MM-dd 格式），可选
            end_date: 结束日期（yyyy-MM-dd 格式），可选
        """
        http_client = ctx.request_context.lifespan_context.get("http_client")

        # 构建请求参数（过滤 None 值，映射到 API 字段名）
        request_params = {}
        if part_name is not None:
            request_params["partName"] = part_name
        if start_date is not None:
            request_params["startDate"] = start_date
        if end_date is not None:
            request_params["endDate"] = end_date

        try:
            response = await http_client.get(
                "/orders/search-details",
                params=request_params
            )
            response.raise_for_status()
            result = response.json()

            if result.get("code") != 200:
                return [f"API error: code={result.get('code')}"]

            return result.get("data", [])
        except Exception as e:
            return [f'没有查询到任何信息，而且报错: {e}']
