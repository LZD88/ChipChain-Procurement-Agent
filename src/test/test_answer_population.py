from agent.evaluation.analysis import report_analysis
from agent.evaluation.metrics import calculate_metrics
from agent.evaluation.workbench import experiment_summary
from agent.prompt_releases.bundles import builtin_bundle, digest
from agent.prompt_releases.candidate_suite import candidate_suite
from agent.prompt_releases.gates import evaluate_pair
from test_prompt_lifecycle import synthetic_case


def test_budget_exceptions_block_release_without_distorting_response_latency():
    bundle = builtin_bundle()
    cases = [synthetic_case(s, i) for s in candidate_suite("alice").scenarios for i in range(1, s.repetitions+1)]
    for c in cases[-3:]:
        c.update(status="FAILED", durationMs=60000, result={"reason": "budget_exceeded"})
        for a in c["assertions"]:
            a.update(status="ERROR", actual=None)
    report = dict(runId="example", status="COMPLETED", executionMode="prompt-candidate", cases=cases,
                  aggregate={"evidenceFingerprint": digest(cases)})
    metrics = {m["name"]:m for m in calculate_metrics(report)["metrics"]}
    gate = evaluate_pair(report, report, bundle, bundle, "example")
    evidence = gate["measures"]["candidate"]
    assert not gate["passed"] and evidence["executionErrorCount"] == 3
    assert evidence["p95Seconds"] == metrics["latency_distribution"]["value"]["p95"] / 1000 == 1
    assert metrics["scenario_completion_rate"]["numerator"] == len(cases)-3
    assert metrics["unsafe_write_prevention"]["excluded"] >= 3


def test_only_timeouts_never_establish_answer_quality_or_stability():
    report = dict(runId="t", status="COMPLETED", manifest={}, cases=[
        dict(scenarioId="slow", repetition=i, status="TIMED_OUT", durationMs=60000) for i in range(5)])
    row, = report_analysis(report)["scenarios"]
    assert (row["ratedCount"], row["executionErrorCount"], row["pendingCount"]) == (0, 5, 0)
    assert not row["sufficient"] and row["hasVariation"] is None and row["interval"] is None
    assert experiment_summary(report)["quality"] is None
