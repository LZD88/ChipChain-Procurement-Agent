"""Read sample metadata and frozen metrics, never question, answer or assertion content."""

from collections import Counter, defaultdict
from datetime import timezone
import json
from math import isfinite

from agent.evaluation.analysis import assessment, execution_error, sample_summary
from agent.evaluation.metrics import report_metrics


MAX_RUNS = 30
MAX_SAMPLE_ROWS = 12000
BASIS_FIELDS = (
    ("suiteId", "套件"),
    ("suiteVersion", "套件版本"),
    ("suiteFingerprint", "套件内容"),
    ("fixtureVersion", "测试数据版本"),
    ("fixtureFingerprint", "测试数据"),
    ("executionMode", "执行模式"),
    ("runnerVersion", "运行器版本"),
    ("environment", "执行环境"),
    ("repetitionCount", "重复次数"),
    ("failureCaseId", "回归来源"),
)
REQUIRED_BASIS_FIELDS = {field for field, _ in BASIS_FIELDS} - {"failureCaseId"}


class TrendSampleLimit(ValueError):
    """Reading this combination would exceed the bounded sample budget."""


def _json(value, default):
    decoded = json.loads(value) if isinstance(value, str) else value
    return decoded if isinstance(decoded, type(default)) else default


def _number(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and isfinite(value) and value >= 0


def _cost(metric, sample_count):
    accounting = metric.get("accounting") or {}
    currency = accounting.get("currency")
    scopes = accounting.get("accountingScopes")
    prices = accounting.get("priceFingerprints")
    if (accounting.get("accountingVersion") != "invocation-v2" or accounting.get("costState") != "complete"
            or currency is None or not scopes or not prices or "unknown" in (*scopes, *prices)
            or accounting.get("collectedSamples") != sample_count or metric.get("denominator") != sample_count
            or not _number(metric.get("value"))):
        return None, None
    return {"value": metric["value"], "currency": currency}, (currency, tuple(scopes), tuple(prices))


def build_trend(runs, samples):
    """Runs arrive in chronological order; connect only adjacent compatible points."""
    by_run = defaultdict(list)
    for case in samples:
        by_run[case["run_id"]].append(case)

    groups = defaultdict(list)
    for run in runs:
        groups[(run["suite_id"], run["execution_mode"])].append(run)
    return [
        segment for group in reversed(list(groups.values())) for segment in _segments(group, by_run)
    ]


def _segments(runs, by_run):
    series = []
    previous_basis = previous_cases = previous_latency_basis = previous_cost_basis = None
    previous_rated = previous_config = None
    counters = []
    for run in runs:
        manifest = _json(run["manifest_json"], {})
        metrics = {metric["name"]: metric for metric in _json(run["metrics_json"], [])}
        cases = by_run[run["run_id"]]
        sample_count = len(cases)
        summary = sample_summary(cases)
        basis = tuple(manifest.get(key) for key, _ in BASIS_FIELDS)
        cases_key = frozenset((case["scenario_id"], case["repetition"]) for case in cases)
        complete_basis = all(manifest.get(key) is not None for key in REQUIRED_BASIS_FIELDS)
        beginning = run["created_at"]
        if beginning.tzinfo is None:
            beginning = beginning.replace(tzinfo=timezone.utc)
        reasons = []
        if not complete_basis or not sample_count:
            reasons.append("历史样本或运行口径不完整")
        if previous_basis is not None:
            reasons.extend(label + "已变化" for (_, label), before, after in zip(BASIS_FIELDS, previous_basis, basis)
                           if before != after)
            if cases_key != previous_cases:
                reasons.append("场景样本已变化")
        if not series or reasons or previous_basis is None:
            series.append({"breakReasons": reasons, "points": [], "repeatedFailures": []})
            counters.append((Counter(), Counter()))
            previous_latency_basis = previous_cost_basis = None
            previous_rated = previous_config = None

        latency = metrics.get("latency_distribution") or {}
        eligible = frozenset((c["scenario_id"], c["repetition"]) for c in cases if not execution_error(c))
        rated = frozenset((c["scenario_id"], c["repetition"]) for c in cases
                          if not execution_error(c) and assessment(c) != "PENDING_REVIEW")
        if latency and 0 < len(eligible) < sample_count:
            # Older runs counted budget failures as timed answers. Recompute only
            # the display metric, keeping the original evidence unchanged.
            latency, = report_metrics({"cases": cases, "metrics": [latency], "executionMode": run["execution_mode"]})
        latency_values = latency.get("value")
        p95 = latency_values.get("p95") if isinstance(latency_values, dict) else None
        latency_basis = None
        if (eligible and latency.get("denominator") == len(eligible)
                and latency.get("excluded") == sample_count - len(eligible)
                and latency.get("unit") == "milliseconds" and _number(p95)):
            # Equal counts alone do not imply the same samples were measured.
            latency_basis = eligible
        cost, cost_basis = _cost(metrics.get("estimated_model_cost") or {}, sample_count) if sample_count else (None, None)
        config = (manifest.get("providerId"), manifest.get("modelConfigFingerprint"))
        same_config = config == previous_config
        same_price = cost_basis is not None and cost_basis == previous_cost_basis
        point = {
            "runId": run["run_id"], "suiteId": run["suite_id"], "suiteTitle": run["title"],
            "suiteVersion": run["suite_version"], "executionMode": run["execution_mode"],
            "createdAt": beginning.isoformat(), "sampleCount": sample_count,
            **{key: summary[key] for key in ("passedCount", "pendingCount", "ratedCount", "executionErrorCount", "interval", "sufficient")},
            "p95Ms": p95 if latency_basis else None, "cost": cost,
            "passConnects": same_config and bool(rated) and rated == previous_rated,
            "latencyConnects": same_config and latency_basis is not None and latency_basis == previous_latency_basis,
            "costConnects": same_config and same_price,
            "priceConnects": same_price,
            "variant": {key: manifest.get(key) for key in (
                "modelId", "providerId", "modelConfigFingerprint", "promptVersion", "skillVariant", "codeRevision"
            )},
        }
        series[-1]["points"].append(point)
        failed, interrupted = counters[-1]
        # A scenario can have both an incorrect answer and an execution error in one run.
        failed.update({c["scenario_id"] for c in cases if c["status"] == "FAILED" and not execution_error(c)})
        interrupted.update({
            c["scenario_id"] for c in cases
            if c["status"] in {"TIMED_OUT", "DEPENDENCY_ERROR", "SETUP_ERROR"}
            or (c["status"] == "FAILED" and execution_error(c))
        })
        previous_basis = basis if complete_basis and sample_count else None
        previous_cases = cases_key
        previous_rated, previous_config = rated, config
        previous_latency_basis, previous_cost_basis = latency_basis, cost_basis

    for segment, counts in zip(series, counters):
        for field, failures in zip(("repeatedFailures", "repeatedExecutionErrors"), counts):
            repeated = sorted(((name, count) for name, count in failures.items() if count > 1),
                              key=lambda entry: (-entry[1], entry[0]))
            segment[field] = [{"scenarioId": name, "failedRuns": count} for name, count in repeated[:8]]
    return series


async def read_trend(storage, *, suite_id=None, limit=20):
    if not 1 <= limit <= MAX_RUNS:
        raise ValueError("invalid evaluation trend limit")
    where = " AND r.suite_id=%s" if suite_id else ""
    parameters = (suite_id, limit + 1) if suite_id else (limit + 1,)
    async with storage.cursor(transaction=True) as cursor:
        await cursor.execute(
            "SELECT r.run_id,r.suite_id,r.suite_version,r.execution_mode,r.created_at,r.manifest_json,s.title,"
            "JSON_EXTRACT(r.result_json,'$.metrics') AS metrics_json "
            "FROM evaluation_runs r JOIN evaluation_suite_versions s "
            "ON s.suite_id=r.suite_id AND s.version=r.suite_version "
            "WHERE r.status='COMPLETED' AND r.finished_at IS NOT NULL "
            "AND JSON_EXTRACT(r.manifest_json,'$.retry') IS NULL" + where +
            " ORDER BY r.created_at DESC,r.run_id DESC LIMIT %s", parameters,
        )
        latest = list(await cursor.fetchall())
        runs = latest[:limit]
        cases = []
        if runs:
            placeholders = ",".join(["%s"] * len(runs))
            await cursor.execute(
                "SELECT c.run_id,c.scenario_id,c.repetition,c.status,c.duration_ms AS durationMs, "
                "JSON_UNQUOTE(JSON_EXTRACT(c.output_json,'$.reason')) AS reason, "
                "EXISTS(SELECT 1 FROM evaluation_assertion_results a "
                "WHERE a.run_id=c.run_id AND a.scenario_id=c.scenario_id AND a.repetition=c.repetition "
                "AND a.execution_generation=c.execution_generation AND a.assertion_type='business_contract' "
                "AND a.status='NOT_EVALUATED') AS pending FROM evaluation_cases c "
                "JOIN evaluation_runs r ON r.run_id=c.run_id AND r.execution_generation=c.execution_generation "
                f"WHERE c.run_id IN ({placeholders}) LIMIT %s",
                tuple(run["run_id"] for run in runs) + (MAX_SAMPLE_ROWS + 1,),
            )
            cases = list(await cursor.fetchall())
            for case in cases:
                case["result"] = {"reason": case.pop("reason")}
    if len(cases) > MAX_SAMPLE_ROWS:
        raise TrendSampleLimit("选中的样本过多，请选择单个套件或减少运行次数。")
    suites = {run["suite_id"]: run["title"] for run in reversed(runs)}
    return {
        "series": build_trend(reversed(runs), cases),
        "suites": [{"suiteId": suite, "title": title} for suite, title in sorted(suites.items())],
        "limit": limit, "hasMore": len(latest) > limit,
    }
