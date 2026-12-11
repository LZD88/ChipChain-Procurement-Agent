"""Owner-scoped approval identities and audit events for HITL decisions."""

import hashlib
import json

from agent.decision_repository import DecisionRepository


def approval_action_identity(action: dict, thread_id: str, index: int) -> dict | None:
    if action.get("name") != "order_create":
        return None
    arguments = action.get("args") or action.get("arguments") or {}
    if not isinstance(arguments, dict):
        return None
    decision_id = arguments.get("decision_id") or arguments.get("decisionId")
    if not isinstance(decision_id, str) or not decision_id.startswith("DEC-"):
        return None
    identity = json.dumps(
        {"thread": thread_id, "index": index, "action": action.get("id"), "decision": decision_id},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    approval_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    return {"approval_id": approval_id, "decision_id": decision_id}


async def record_hitl_approval_requests(
    repository: DecisionRepository,
    *,
    thread_id: str,
    user_id: str,
    action_requests: list[dict],
    prompt_metadata: dict | None = None,
) -> int:
    """Persist owner-scoped approval requests before exposing the approval UI."""
    recorded = 0
    for index, action in enumerate(action_requests):
        approval = approval_action_identity(action, thread_id, index)
        if approval is None:
            continue
        evidence = await repository.get_for_owner(approval["decision_id"], user_id)
        if evidence is None or evidence.get("thread_id") != thread_id:
            raise RuntimeError("订单审批引用的采购决策不属于当前会话")
        await repository.append_event(
            approval["decision_id"],
            user_id,
            "APPROVAL_REQUESTED",
            actor_user_id=user_id,
            event_key=f"approval-request:{approval['approval_id']}",
            payload={
                "approvalRequestId": approval["approval_id"],
                "threadId": thread_id,
                "action": "order_create",
                **(prompt_metadata or {}),
            },
        )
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
                **{key: value for key, value in (approval.get("payload") or {}).items() if key in {"promptVersion", "promptFingerprint", "promptReleaseRevision"}},
            },
        )
        if not appended:
            raise ValueError("审批请求已处理，不允许重复恢复")
