from datetime import datetime

from agent.evaluation.trends import REQUIRED_BASIS_FIELDS, build_trend


def test_repeated_execution_errors_are_counted_per_run_and_separate_from_answers():
    runs = [dict(run_id=str(i), suite_id="demo", suite_version=1, title="demo", execution_mode="experiment",
                 manifest_json=dict.fromkeys(REQUIRED_BASIS_FIELDS, "same"), metrics_json=[],
                 created_at=datetime(2026, 1, i)) for i in (1, 2)]
    cases = []
    for run in runs:
        for scenario, status in [("slow", "TIMED_OUT"), ("model", "DEPENDENCY_ERROR"), ("wrong", "FAILED"),
                                 ("single", "SETUP_ERROR" if run == runs[0] else "PASSED"),
                                 ("budget", "FAILED"), ("cancel", "CANCELLED")]:
            for number in (1, 2):
                cases.append(dict(run_id=run["run_id"], scenario_id=scenario, repetition=number,
                                  status=status, result={"reason": "budget_exceeded"} if scenario == "budget" else {}))
    segment, = build_trend(runs, cases)
    assert segment["repeatedFailures"] == [{"scenarioId": "wrong", "failedRuns": 2}]
    assert segment["repeatedExecutionErrors"] == [
        {"scenarioId": name, "failedRuns": 2} for name in ("budget", "model", "slow")
    ]
