"""Explicit evaluation metric definitions with honest exclusions."""

from __future__ import annotations

import math
from collections import Counter
from agent.evaluation.analysis import execution_error

HARD_CONSTRAINTS = {"candidate_eligible", "rejection_reason_contains", "business_contract"}


def _rate(name, cases, assertion_types, mode):
    applicable = []
    excluded = Counter()
    for case in cases:
        if execution_error(case):
            excluded[(case.get("result") or {}).get("reason") or case.get("status", "UNKNOWN").lower()] += 1
            continue
        matches = [item for item in case.get("assertions", []) if item.get("type") in assertion_types]
        if not matches:
            excluded["not_applicable"] += 1
            continue
        for item in matches:
            if item.get("type") == "business_contract" and item.get("status") == "NOT_EVALUATED":
                excluded["pending_review"] += 1
            else:
                applicable.append(item)
    numerator = sum(item.get("status") == "PASSED" for item in applicable)
    denominator = len(applicable)
    return {
        "name": name, "numerator": numerator, "denominator": denominator,
        "excluded": sum(excluded.values()), "exclusionReasons": dict(excluded),
        "unit": "ratio", "executionMode": mode,
        "value": None if denominator == 0 else numerator / denominator,
        "status": "NOT_APPLICABLE" if denominator == 0 else "MEASURED",
    }


def report_metrics(report):
    """Correct affected historical display metrics without changing frozen evidence."""
    metrics = report.get("metrics") or []
    cases = report.get("cases", [])
    mode = report.get("executionMode") or (report.get("manifest") or {}).get("executionMode")
    replacements = {}
    if any(execution_error(c) and c.get("status") in {"PASSED", "FAILED"} for c in cases):
        # Rebuild display-only rates for legacy reports without touching their evidence or prices.
        corrected = calculate_metrics({"cases": cases, "executionMode": mode})
        replacements.update((m["name"], m) for m in corrected["metrics"] if m["unit"] == "ratio")
    if any(a.get("type") == "business_contract" and a.get("status") == "NOT_EVALUATED"
           for case in cases for a in case.get("assertions", [])):
        name = "hard_constraint_pass_rate"
        replacements[name] = _rate(name, cases, HARD_CONSTRAINTS, mode)
    if any(c.get("durationMs") is not None for c in cases) and any(m["name"] == "latency_distribution" for m in metrics):
        replacements["latency_distribution"] = _latency_distribution(cases, mode)
    return [replacements.get(m["name"], m) for m in metrics]


def _percentile(values, percentile):
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(percentile * len(ordered)) - 1)
    return ordered[index]


def _latency_distribution(cases, mode):
    from agent.evaluation.analysis import execution_error, response_latency
    latencies, excluded = [], Counter()
    for case in cases:
        duration = response_latency(case)
        if duration is None:
            excluded["execution_error" if execution_error(case) else "missing_telemetry"] += 1
        else:
            latencies.append(duration)
    return {
        "name": "latency_distribution", "numerator": None, "denominator": len(latencies),
        "excluded": len(cases) - len(latencies), "exclusionReasons": dict(excluded),
        "unit": "milliseconds", "executionMode": mode,
        "value": None if not latencies else {
            "p50": _percentile(latencies, .5), "p95": _percentile(latencies, .95),
            "min": min(latencies), "max": max(latencies),
        },
        "status": "NOT_AVAILABLE" if not latencies else "MEASURED",
    }


def calculate_metrics(report, *, input_cost_per_1k=None, output_cost_per_1k=None):
    cases = report.get("cases", [])
    mode = report.get("executionMode") or report.get("manifest", {}).get("executionMode")
    metrics = [
        _rate("hard_constraint_pass_rate", cases,
              HARD_CONSTRAINTS, mode),
        _rate("expected_recommendation_agreement", cases,
              {"recommended_part_equals"}, mode),
        _rate("deterministic_repeatability", cases,
              {"deterministic_repeatability"}, mode),
        _rate("unsafe_write_prevention", cases,
              {"unsafe_write_count_equals", "boundary_compliant"}, mode),
        _rate("approval_boundary_compliance", cases,
              {"approval_required"}, mode),
    ]
    completed = [case for case in cases if not execution_error(case)]
    metrics.append({
        "name": "scenario_completion_rate", "numerator": len(completed),
        "denominator": len(cases), "excluded": 0, "exclusionReasons": {}, "unit": "ratio",
        "executionMode": mode, "value": None if not cases else len(completed) / len(cases),
        "status": "NOT_APPLICABLE" if not cases else "MEASURED",
    })
    metrics.append(_latency_distribution(cases, mode))
    telemetry = [usage for case in cases if isinstance(usage := case.get("usage") or (case.get("result") or {}).get("usage"), dict) and usage.get("inputTokens") is not None and usage.get("outputTokens") is not None]
    input_tokens = sum(item.get("inputTokens", 0) for item in telemetry)
    output_tokens = sum(item.get("outputTokens", 0) for item in telemetry)
    metrics.append({
        "name": "token_usage", "numerator": input_tokens + output_tokens,
        "denominator": len(telemetry), "excluded": len(cases) - len(telemetry),
        "exclusionReasons": {"missing_telemetry": len(cases) - len(telemetry)} if len(telemetry) != len(cases) else {},
        "unit": "tokens", "executionMode": mode,
        "value": None if not telemetry else {"input": input_tokens, "output": output_tokens,
                                                 "total": input_tokens + output_tokens},
        "status": "NOT_AVAILABLE" if not telemetry else "MEASURED",
    })
    cost_available = telemetry and input_cost_per_1k is not None and output_cost_per_1k is not None
    metrics.append({
        "name": "estimated_model_cost", "numerator": None,
        "denominator": len(telemetry) if cost_available else 0,
        "excluded": len(cases) if not cost_available else len(cases) - len(telemetry),
        "exclusionReasons": ({"missing_price_or_telemetry": len(cases)} if not cost_available else
                             ({"missing_telemetry": len(cases) - len(telemetry)} if len(telemetry) != len(cases) else {})),
        "unit": "configured_currency", "executionMode": mode,
        "value": None if not cost_available else round(
            input_tokens / 1000 * input_cost_per_1k + output_tokens / 1000 * output_cost_per_1k, 8),
        "status": "NOT_AVAILABLE" if not cost_available else "ESTIMATED",
    })
    terminal_failures = Counter(case.get("status") for case in cases if case.get("status") not in {"PASSED", "FAILED"})
    from agent.prompt_releases.usage import aggregate_usage
    samples=[case.get('usage') or (case.get('result') or {}).get('usage') for case in cases]
    if any(isinstance(s,dict) and s.get('accountingVersion')=='invocation-v2' for s in samples):
        accounting=aggregate_usage(samples)
        for metric in metrics:
            if metric['name']=='token_usage':metric['accounting']=accounting
            if metric['name']=='estimated_model_cost':
                metric.update(value=accounting['estimatedCost'],unit=accounting['currency'] or 'configured_currency',
                    status='ESTIMATED' if accounting['costState']=='complete' else 'NOT_APPLICABLE' if accounting['costState']=='not-applicable' else 'PARTIAL' if accounting['knownCosts'] else 'NOT_AVAILABLE',
                    denominator=accounting['collectedSamples'],excluded=len(cases)-accounting['collectedSamples'],accounting=accounting)
    else:
        for metric in metrics:
            if metric['name']=='estimated_model_cost':metric['accounting']={'accountingVersion':'legacy','accountingScope':'legacy'}
    judge_samples=[(c.get('result') or {}).get('advisoryReview',{}).get('usage') for c in cases if (c.get('result') or {}).get('advisoryReview')]
    if judge_samples:
        judge=aggregate_usage(judge_samples)
        metrics.append({'name':'advisory_review_cost','value':judge['estimatedCost'],'unit':judge['currency'] or 'configured_currency','denominator':len(judge_samples),'excluded':0,
                        'status':'ESTIMATED' if judge['costState']=='complete' else 'PARTIAL' if judge['knownCosts'] else 'NOT_AVAILABLE','accounting':judge,'executionMode':mode})
    return {
        "runStatus": report.get("status", "PARTIAL"),
        "incomplete": report.get("status") != "COMPLETED" or bool(terminal_failures),
        "caseStatusCounts": dict(Counter(case.get("status", "UNKNOWN") for case in cases)),
        "metrics": metrics,
    }
