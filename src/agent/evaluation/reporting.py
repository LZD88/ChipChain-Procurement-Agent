"""Portable evaluation report exports built from one canonical payload."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Any

from fastapi.encoders import jsonable_encoder


EXPORT_VERSION = "procurement-evaluation-report-v1"


def retry_usage(cases: list[dict], manifest: dict) -> dict:
    """Count agent invocation usage only. An unknown price is not free."""
    from agent.prompt_releases.usage import aggregate_usage

    samples = [case.get("usage") or (case.get("result") or {}).get("usage") for case in cases]
    summary = {"totalTokens": None, "cost": None, "currency": None, "sampleCount": len(samples)}
    if not samples:
        return {**summary, "totalTokens": 0, "cost": 0}
    if any(not isinstance(row, dict) for row in samples):
        return summary
    if any(row.get("accountingVersion") == "invocation-v2" for row in samples):
        combined = aggregate_usage(samples)
        if combined["usageState"] == "not-applicable":
            return {**summary, "totalTokens": 0, "cost": 0}
        if combined["usageState"] != "complete" or len(combined["accountingScopes"]) != 1:
            return summary
        summary["totalTokens"] = combined["inputTokens"] + combined["outputTokens"]
        if combined["costState"] == "complete" and len(combined["priceFingerprints"]) == 1:
            summary.update(cost=combined["estimatedCost"], currency=combined["currency"])
        return summary
    if any(not isinstance(row.get(k), int) or row[k] < 0 for row in samples
           for k in ("inputTokens", "outputTokens")):
        return summary
    incoming = sum(row["inputTokens"] for row in samples)
    outgoing = sum(row["outputTokens"] for row in samples)
    summary["totalTokens"] = incoming + outgoing
    if (manifest.get("inputPricePer1k") is not None and manifest.get("outputPricePer1k") is not None
            and manifest.get("priceCurrency")):
        summary.update(cost=(incoming * manifest["inputPricePer1k"] + outgoing * manifest["outputPricePer1k"]) / 1000,
                       currency=manifest["priceCurrency"])
    return summary


def retry_summary(report: dict) -> dict:
    from agent.evaluation.analysis import assessment

    manifest = report["manifest"]
    selection = manifest["retry"]
    cases = report.get("cases", [])
    outcomes = {(case["scenarioId"], case["repetition"]): assessment(case) for case in cases}
    changes = [{**item, "after": outcomes.get((item["scenarioId"], item["repetition"]))}
               for item in selection["samples"]]
    return {"sourceRunId": selection["sourceRunId"], "sourceCount": selection["sourceCount"],
            "selectedCount": len(changes), "recoveredCount": sum(item["after"] == "PASSED" for item in changes),
            "changes": changes, "actual": retry_usage(cases, manifest) if cases else None,
            "estimatedSaved": selection.get("skippedUsage"), "accountingScope": "agent-only"}


def portable_report(report: dict[str, Any]) -> dict[str, Any]:
    """Return a JSON-safe self-describing report with an integrity fingerprint."""
    body = jsonable_encoder(deepcopy(report))
    from agent.evaluation.analysis import report_analysis
    body['analysis']=report_analysis(body)
    if (body.get("manifest") or {}).get("retry"):
        body["retrySummary"] = retry_summary(body)
    if body.get("metrics"):
        from agent.evaluation.metrics import report_metrics
        body["metrics"] = report_metrics(body)
    body["exportVersion"] = EXPORT_VERSION
    body["incomplete"] = body.get("status") != "COMPLETED" or bool(body.get("incomplete"))
    body["completionLabel"] = "INCOMPLETE" if body["incomplete"] else "COMPLETE"
    body.pop("exportFingerprint", None)
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    body["exportFingerprint"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return body


def render_markdown(report: dict[str, Any]) -> str:
    """Render the canonical report without recomputing any metric or status."""
    body = portable_report(report)
    lines = [
        f"# Evaluation run {body.get('runId', 'unknown')}",
        "",
        f"- Status: **{body.get('status', 'UNKNOWN')}**",
        f"- Completion: **{body['completionLabel']}**",
        f"- Suite: `{body.get('suiteId', 'unknown')}@{body.get('suiteVersion', 'unknown')}`",
        f"- Execution mode: `{body.get('executionMode', 'unknown')}`",
        f"- Scenarios produced: **{len(body.get('cases', []))}**",
        "",
        "## Metrics",
        "",
        "| Metric | Value | Numerator | Denominator | Excluded | Unit |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for metric in body.get("metrics", []):
        value = metric.get("value")
        rendered_value = json.dumps(value, ensure_ascii=False, sort_keys=True) if value is not None else "N/A"
        lines.append(
            f"| {metric.get('name', '')} | {rendered_value} | "
            f"{metric.get('numerator', 'N/A')} | {metric.get('denominator', 'N/A')} | "
            f"{metric.get('excluded', 0)} | {metric.get('unit', '')} |"
        )
    lines.extend([
        "",
        "## Scenarios",
        "",
        "| Scenario | Repetition | Status | Assertions |",
        "| --- | ---: | --- | ---: |",
    ])
    from agent.evaluation.analysis import assessment
    for case in body.get("cases", []):
        lines.append(
            f"| {case.get('scenarioId', '')} | {case.get('repetition', 1)} | "
            f"{assessment(case)} | {len(case.get('assertions', []))} |"
        )
    if summary := body.get("retrySummary"):
        lines.extend(["", "## 定向重跑", "", f"原报告 `{summary['sourceRunId']}`",
                      f"原有 {summary['sourceCount']} 条，重跑 {summary['selectedCount']} 条，"
                      f"本次通过 {summary['recoveredCount']} 条。仅供排查。", ""])
        for label, usage in (("本次已记录", summary["actual"]), ("预计节省", summary["estimatedSaved"])):
            usage = usage or {}
            tokens = usage.get("totalTokens")
            cost = usage.get("cost")
            money = f"{cost:.8f} {usage.get('currency') or ''}" if cost is not None else "未知"
            lines.append(f"- {label} Token {tokens if tokens is not None else '未知'}，费用 {money}")
        lines.extend(["", "按原报告未重跑样本估算，仅统计主执行，不含辅助评分。", "",
                      "| 场景 | 次数 | 原因 | 原结果 | 本次结果 |", "| --- | ---: | --- | --- | --- |"])
        for item in summary["changes"]:
            lines.append(f"| {item['scenarioId']} | {item['repetition']} | {item['category']} | "
                         f"{item['status']} | {item['after'] or '暂无'} |")
    lines.extend([
        "",
        f"Report fingerprint: `{body['exportFingerprint']}`",
        "",
    ])
    return "\n".join(lines)
