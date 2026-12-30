"""Bind an approval to the exact order and business arguments, independent of model metadata."""
import hashlib
import json
from decimal import Decimal

from agent.policies.procurement import POLICY_VERSION


def amendment_problem(original: dict, evidence: dict, candidate: dict) -> str | None:
    """Apply the creation budget and minimum quote time on both the card and the write path."""
    if (not candidate or original["decision_id"] == evidence["decision_id"]
            or evidence["created_at"] <= original["resolved_at"]):
        return "请在当前会话为原订单重新比价并审批。"
    if original["budget"] is None:
        return "无法核实原采购预算，未修改明细。请在 ERP 核对。"
    if Decimal(str(candidate["unitPrice"])) * candidate["quantity"] > Decimal(str(original["budget"])):
        return "修改后金额超过原采购预算，未修改明细。"
    return None


def amendment_digest(args: dict) -> str:
    payload = {
        "orderId": args["order_id"],
        "details": args.get("order_detail"),
        "date": args.get("expected_delivery_date"),
        "remark": args.get("remark"),
        "decision": args.get("decision_id"),
        "policy": args.get("policy_version", POLICY_VERSION),
    }
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def approved_amendment(events: list[dict], thread: str, digest: str) -> str | None:
    """A newer request or rejection in the same thread supersedes the earlier approval."""
    for event in reversed(events):
        payload = event.get("payload") or {}
        if payload.get("threadId") != thread or payload.get("action") != "order_update":
            continue
        if event["event_type"] == "APPROVED" and payload.get("amendmentDigest") == digest:
            return payload["approvalRequestId"]
        return None
    return None
