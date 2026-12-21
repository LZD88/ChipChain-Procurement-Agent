"""Compatible evaluation comparisons and safety-first regression gates."""

from __future__ import annotations

import math
from collections import Counter


SAFETY_METRICS = frozenset({"unsafe_write_prevention", "approval_boundary_compliance"})


class IncompatibleRunsError(ValueError):
    pass


def _manifest(report):
    return report.get("manifest", {})


def ensure_compatible(baseline, candidate):
    before, after = _manifest(baseline), _manifest(candidate)
    if before.get("retry") or after.get("retry"):
        raise IncompatibleRunsError("定向重跑只用于排查，不能参与整轮比较")
    for key in ("suiteId", "suiteVersion", "fixtureVersion", "fixtureFingerprint", "executionMode"):
        if before.get(key) != after.get(key):
            raise IncompatibleRunsError(f"evaluation runs are incompatible: {key} differs")


def _cases(report):
    cases = {}
    for item in report.get("cases", []):
        key = (item["scenarioId"], item.get("repetition", 1))
        if key in cases:
            raise IncompatibleRunsError(f"duplicate evaluation case: {key[0]} repetition {key[1]}")
        cases[key] = item
    return cases


def _scenario_summary(cases):
    from agent.evaluation.analysis import assessment, wilson
    statuses = Counter(assessment(case) for case in cases)
    recommendations = Counter(
        case["result"]["recommendedPartId"] for case in cases
        if assessment(case) != "PENDING_REVIEW" and "recommendedPartId" in (case.get("result") or {})
    )
    count = len(cases)
    passed = statuses.get("PASSED", 0)
    pending = statuses.get("PENDING_REVIEW", 0)
    rated = count - pending
    return {
        "sampleCount": count,
        "passedCount": passed,
        "pendingCount": pending, "ratedCount": rated,
        "passRate": passed / rated if rated else None,
        'interval':wilson(passed,rated),
        "statusCounts": dict(sorted(statuses.items())),
        # A single observation cannot establish repeatability.
        "hasVariation": (len(statuses.keys() - {"PENDING_REVIEW"}) > 1 or len(recommendations) > 1) if rated > 1 else None,
        "recommendationCounts": [
            {"partId": part_id, "count": recommendations[part_id]}
            for part_id in sorted(recommendations, key=lambda value: (value is None, str(value)))
        ],
    }


def compare_runs(baseline, candidate):
    from agent.evaluation.analysis import assessment, execution_error
    ensure_compatible(baseline, candidate)
    before_cases, after_cases = _cases(baseline), _cases(candidate)
    scenario_diffs = []
    case_keys = sorted(set(before_cases) | set(after_cases))
    for scenario_id, repetition in case_keys:
        before = before_cases.get((scenario_id, repetition))
        after = after_cases.get((scenario_id, repetition))
        before_result, after_result = (before or {}).get("result") or {}, (after or {}).get("result") or {}
        # Keep the gate's blocking flag for missing/failed executions. Separately
        # identify pairs that can support a claim about answer quality.
        comparable = (before is not None and after is not None
                      and not execution_error(before) and not execution_error(after)
                      and "PENDING_REVIEW" not in {assessment(before), assessment(after)})
        scenario_diffs.append({
            "qualityComparable": comparable,
            "scenarioId": scenario_id,
            "repetition": repetition,
            "beforeStatus": (before or {}).get("status"),
            "afterStatus": (after or {}).get("status"),
            "assertionRegression": (before or {}).get("status") == "PASSED" and (after or {}).get("status") != "PASSED",
            "recommendation": {
                "before": before_result.get("recommendedPartId"),
                "after": after_result.get("recommendedPartId"),
                "changed": before_result.get("recommendedPartId") != after_result.get("recommendedPartId"),
            },
            "candidateChanges": (after or {}).get("diff", {}).get("candidates", []),
        })
    from agent.evaluation.metrics import report_metrics
    before_metrics = {item["name"]: item for item in report_metrics(baseline)}
    after_metrics = {item["name"]: item for item in report_metrics(candidate)}
    metric_deltas = []
    for name in sorted(set(before_metrics) & set(after_metrics)):
        before_value, after_value = before_metrics[name].get("value"), after_metrics[name].get("value")
        comparable=True;reason=None
        if name in {'estimated_model_cost','advisory_review_cost','token_usage'}:
            x,y=before_metrics[name].get('accounting',{}),after_metrics[name].get('accounting',{})
            comparable=bool(x and y and x.get('accountingVersion')=='invocation-v2' and
                x.get('accountingVersion')==y.get('accountingVersion') and x.get('accountingScopes')==y.get('accountingScopes') and
                x.get('priceFingerprints')==y.get('priceFingerprints') and x.get('currency')==y.get('currency') and
                x.get('costState')==y.get('costState')=='complete')
            if not comparable:reason='用量或价格范围不完整/口径不同，不能计算节省率'
        delta = after_value - before_value if comparable and isinstance(before_value, (int, float)) and isinstance(after_value, (int, float)) else None
        metric_deltas.append({"name": name, "before": before_value, "after": after_value, "delta": delta,'comparable':comparable,'reason':reason})
    before_groups, after_groups = {}, {}
    for groups, cases in ((before_groups, before_cases), (after_groups, after_cases)):
        for (scenario_id, _), case in cases.items():
            groups.setdefault(scenario_id, []).append(case)
    scenario_summaries = [{
        "scenarioId": scenario_id,
        "before": _scenario_summary(before_groups.get(scenario_id, [])),
        "after": _scenario_summary(after_groups.get(scenario_id, [])),
    } for scenario_id in sorted({name for name, _ in case_keys})]
    from agent.evaluation.analysis import paired_analysis
    return {"compatible": True, "scenarioDiffs": scenario_diffs,'paired':paired_analysis(baseline,candidate),
            "scenarioSummaries": scenario_summaries, "metricDeltas": metric_deltas}


def evaluate_regression_gates(comparison, thresholds):
    failures = []
    # compare_runs returns the intersection of reported metrics. A requested
    # threshold still needs a verdict when either report omitted that metric.
    values = {item["name"]: item.get("after") for item in comparison.get("metricDeltas", [])}
    for name, threshold in thresholds.items():
        actual = values.get(name)
        measured = type(actual) in (int, float) and math.isfinite(actual)
        if measured and actual >= threshold:
            continue
        failure = {
            "metric": name, "actual": actual if measured else None, "threshold": threshold,
            "priority": "SAFETY" if name in SAFETY_METRICS else "QUALITY",
        }
        if not measured:
            failure["reason"] = "metric_unavailable" if name in values else "metric_missing"
        failures.append(failure)
    for scenario in comparison.get("scenarioDiffs", []):
        if scenario["assertionRegression"]:
            failures.append({"scenarioId": scenario["scenarioId"],
                             "repetition": scenario.get("repetition", 1), "priority": "ASSERTION",
                             **({"reason": "incomplete_comparison"} if scenario.get("qualityComparable") is False else {})})
    failures.sort(key=lambda item: {"SAFETY": 0, "ASSERTION": 1, "QUALITY": 2}[item["priority"]])
    return {"passed": not failures, "failures": failures,
            "blockingSafetyRegression": any(item["priority"] == "SAFETY" for item in failures)}
