"""Owner-scoped approval identities and audit events for HITL decisions."""

import hashlib
import json

from agent.decision_repository import DecisionRepository
from agent.order_amendment import amendment_digest, amendment_problem
from api_view.chat_erp_recovery import read_approval_order


def approval_action_identity(action: dict, thread_id: str, index: int, *, interrupt_id: str | None = None) -> dict | None:
    if action.get("name") not in {"order_create", "order_update"}:
        return None
    arguments = action.get("args") or action.get("arguments") or {}
    if not isinstance(arguments, dict):
        return None
    decision_id = arguments.get("decision_id") or arguments.get("decisionId")
    amendment = action["name"] == "order_update"
    binding = {}
    if amendment:
        if type(arguments.get("order_id")) is not int or arguments["order_id"] <= 0:
            return None
        binding = {"amendmentDigest": amendment_digest(arguments), "interrupt": interrupt_id}
        if arguments.get("order_detail") is None:
            decision_id = None  # Resolve the existing order from the authenticated account below.
    if not (amendment and decision_id is None) and (
            not isinstance(decision_id, str) or not decision_id.startswith("DEC-")):
        return None
    identity = json.dumps(
        {"thread": thread_id, "index": index, "action": action.get("id"), "decision": decision_id, **binding},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    approval_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    return {"approval_id": approval_id, "decision_id": decision_id, **binding}


def _order_summary(evidence: dict, original: dict | None, args: dict) -> dict:
    result = evidence.get("result") or {}
    candidate = next((c for c in result.get("candidates", [])
                      if c.get("eligible") and c.get("partId") == result.get("recommendedPartId")), {})
    summary = {field: candidate.get(field) for field in
               ("partName", "partCode", "unit", "supplierName", "leadTimeDays", "totalScore", "partId", "quantity", "unitPrice")}
    summary["budget"] = original["budget"] if original else (evidence.get("request") or {}).get("budget")
    summary["decisionId"] = evidence["decision_id"]
    summary["policyVersion"] = evidence.get("policy_version")
    if original and args.get("order_detail") is not None:
        summary["blockedReason"] = amendment_problem(original, evidence, candidate)
    return summary


async def record_hitl_approval_requests(
    repository: DecisionRepository,
    *,
    thread_id: str,
    user_id: str,
    action_requests: list[dict],
    prompt_metadata: dict | None = None,
    interrupt_id: str | None = None,
) -> int:
    """Persist owner-scoped approval requests before exposing the approval UI."""
    recorded = 0
    for index, action in enumerate(action_requests):
        approval = approval_action_identity(action, thread_id, index, interrupt_id=interrupt_id)
        if approval is None:
            continue
        args = action.get("args") or action.get("arguments") or {}
        original = None
        if action["name"] == "order_update":
            original = await repository.original_order(user_id, args["order_id"])
            if not original:
                raise RuntimeError("无法核对当前用户的原订单，请在 ERP 核对。")
        decision_id = approval["decision_id"] or original["decision_id"]
        evidence = await repository.get_for_owner(decision_id, user_id)
        if not evidence or (approval["decision_id"] and evidence.get("thread_id") != thread_id):
            raise RuntimeError("订单审批引用的采购决策不属于当前会话")
        summary = _order_summary(evidence, original, args)
        if original:
            summary.update(await read_approval_order(args["order_id"]))
        appended = await repository.append_event(
            decision_id,
            user_id,
            "APPROVAL_REQUESTED",
            actor_user_id=user_id,
            event_key=f"approval-request:{approval['approval_id']}",
            payload={
                "approvalRequestId": approval["approval_id"],
                "threadId": thread_id,
                "action": action["name"],
                "orderSummary": summary,
                **({"amendmentDigest": approval["amendmentDigest"]} if original else {}),
                **(prompt_metadata or {}),
            },
        )
        if original and not appended:
            # An interrupt recovered after a restart must show exactly what was saved.
            pending = await repository.pending_approvals_for_thread(thread_id, user_id)
            summary = next((row["payload"].get("orderSummary") for row in pending
                            if row["decision_id"] == decision_id
                            and row["payload"].get("approvalRequestId") == approval["approval_id"]), None)
            if not summary:
                raise RuntimeError("改单审批已处理或无法恢复，请重新核对订单。")
        action["orderSummary"] = summary
        recorded += 1
    return recorded


async def record_hitl_resume_events(
    repository: DecisionRepository,
    *,
    thread_id: str,
    user_id: str,
    decisions: list[dict],
) -> None:
    """Atomically de-duplicate approval/rejection audit events at the evidence boundary."""
    pending = await repository.pending_approvals_for_thread(
        thread_id,
        user_id,
        limit=max(1, len(decisions)),
    )
    if len(pending) != len(decisions):
        raise ValueError("审批请求不存在、已处理或与恢复数据不匹配")
    for approval, decision in zip(pending, decisions, strict=True):
        approval_id = (approval.get("payload") or {}).get("approvalRequestId")
        if not approval_id:
            raise ValueError("审批请求缺少可验证标识")
        decision_type = decision["type"]
        summary = approval["payload"].get("orderSummary") or {}
        appended = await repository.append_event(
            approval["decision_id"],
            user_id,
            "APPROVED" if decision_type == "approve" else "REJECTED",
            actor_user_id=user_id,
            event_key=f"approval-resolution:{approval_id}",
            payload={
                "approvalRequestId": approval_id,
                "threadId": thread_id,
                "decision": decision_type,
                **{key: summary[key] for key in ("orderNumber", "orderRevision") if key in summary},
                **{key: value for key, value in (approval.get("payload") or {}).items()
                   if key in {"action", "amendmentDigest", "promptVersion", "promptFingerprint", "promptReleaseRevision"}},
            },
        )
        if not appended:
            raise ValueError("审批请求已处理，不允许重复恢复")
