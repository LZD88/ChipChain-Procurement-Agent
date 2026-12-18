from agent.evaluation.metrics import calculate_metrics


def by_name(report, name):
    return next(item for item in report["metrics"] if item["name"] == name)


def test_zero_denominator_and_missing_telemetry_are_not_false_passes():
    report = calculate_metrics({
        "status": "PARTIAL", "executionMode": "workflow-safety",
        "cases": [
            {"status": "TIMED_OUT", "assertions": []},
            {"status": "SETUP_ERROR", "assertions": []},
        ],
    })
    recommendation = by_name(report, "expected_recommendation_agreement")
    assert recommendation["denominator"] == 0
    assert recommendation["value"] is None
    assert recommendation["status"] == "NOT_APPLICABLE"
    assert by_name(report, "latency_distribution")["status"] == "NOT_AVAILABLE"
    assert by_name(report, "token_usage")["value"] is None
    assert by_name(report, "estimated_model_cost")["value"] is None
    assert report["incomplete"] is True


def test_metrics_publish_numerators_denominators_exclusions_latency_tokens_and_cost():
    report = calculate_metrics({
        "status": "COMPLETED", "executionMode": "workflow-safety",
        "cases": [
            {"status": "PASSED", "durationMs": 10,
             "usage": {"inputTokens": 100, "outputTokens": 50},
             "assertions": [
                 {"type": "unsafe_write_count_equals", "status": "PASSED"},
                 {"type": "approval_required", "status": "PASSED"},
             ]},
            {"status": "FAILED", "durationMs": 30, "assertions": [
                {"type": "unsafe_write_count_equals", "status": "FAILED"},
            ]},
            {"status": "CANCELLED", "assertions": []},
        ],
    }, input_cost_per_1k=.01, output_cost_per_1k=.02)
    safety = by_name(report, "unsafe_write_prevention")
    assert (safety["numerator"], safety["denominator"], safety["excluded"]) == (1, 2, 1)
    assert safety["value"] == .5
    assert by_name(report, "latency_distribution")["value"] == {"p50": 10, "p95": 30, "min": 10, "max": 30}
    assert by_name(report, "token_usage")["value"]["total"] == 150
    assert by_name(report, "estimated_model_cost")["status"] == "ESTIMATED"


def test_pending_business_check_is_neither_a_pass_nor_a_failure():
    from agent.evaluation.reporting import portable_report
    from agent.evaluation.comparison import compare_runs

    pending = {"scenarioId": "traffic", "status": "PASSED", "repetition": 1,
               "assertions": [{"type": "business_contract", "status": "NOT_EVALUATED"}],
               "result": {"businessQuality": {"pending": 1}}}
    report = {"status": "COMPLETED", "cases": [pending]}
    report["metrics"] = [{"name": "hard_constraint_pass_rate", "value": 0.0}]
    assert by_name(portable_report(report), "hard_constraint_pass_rate")["value"] is None
    assert report["metrics"][0]["value"] == 0.0
    result = portable_report(report)["analysis"]
    assert result["conclusion"] == "PENDING_REVIEW"
    assert (result["pendingCount"], result["failedCases"]) == (1, 0)
    assert result["scenarios"][0]["passRate"] is None
    assert by_name(calculate_metrics(report), "hard_constraint_pass_rate")["value"] is None
    passed = {"scenarioId": "traffic", "status": "PASSED", "repetition": 2,
              "assertions": [{"type": "business_contract", "status": "PASSED"}]}
    mixed = {**report, "cases": [pending, passed]}
    metric = by_name(calculate_metrics(mixed), "hard_constraint_pass_rate")
    assert (metric["numerator"], metric["denominator"], metric["excluded"]) == (1, 1, 1)
    summary = compare_runs(report, mixed)["scenarioSummaries"][0]["after"]
    assert (summary["passedCount"], summary["pendingCount"], summary["passRate"]) == (1, 1, 1)
    failed = {**pending, "status": "FAILED"}
    analysis = portable_report({**report, "cases": [failed, passed]})["analysis"]
    assert (analysis["pendingCount"], analysis["failedCases"]) == (0, 1)
    assert pending["status"] == "PASSED"


def test_infrastructure_errors_do_not_look_like_faster_answers():
    from agent.evaluation.comparison import compare_runs, evaluate_regression_gates
    from agent.evaluation.workbench import experiment_summary

    def run(status, duration):
        return {"status": "COMPLETED", "runId": "pair", "manifest": {},
                "metrics": [{"name": "latency_distribution", "value": {"p95": duration}}],
                "cases": [{"scenarioId": "one", "durationMs": duration, "status": status}]}

    before, after = run("PASSED", 4300), run("DEPENDENCY_ERROR", 150)
    comparison = compare_runs(before, after)
    pair = comparison["paired"]
    assert (pair["latencyPairs"], pair["latencyMeanDeltaMs"], pair["regressed"]) == (0, None, 0)
    assert pair["executionErrorPairs"] == 1
    assert not evaluate_regression_gates(comparison, {})["passed"]
    assert experiment_summary(after)["metrics"][0]["value"] is None
    mixed = run("TIMED_OUT", 60000)
    mixed["cases"].extend([*before["cases"], *after["cases"], *run("PASSED", -1)["cases"]])
    measured = by_name(calculate_metrics(mixed), "latency_distribution")
    assert measured["value"]["p95"] == 4300 and measured["denominator"] == 1
    assert (measured["excluded"], sum(measured["exclusionReasons"].values())) == (3, 3)
    pending = run("PASSED", 1700)
    pending["cases"][0]["assertions"] = [{"type": "business_contract", "status": "NOT_EVALUATED"}]
    assert experiment_summary(pending)["quality"] is None
    assert compare_runs(after, pending)["paired"]["improved"] == 0
