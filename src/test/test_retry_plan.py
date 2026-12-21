from agent.evaluation.analysis import report_analysis, retry_plan


def test_select_only_eight_failed_attempts_across_one_hundred_samples():
    cases = [{"scenarioId": f"case-{i // 10}", "repetition": i % 10 + 1, "status": "PASSED"}
             for i in range(100)]
    for case in cases[:5]:
        case.update(status="TIMED_OUT")
    for case in cases[5:8]:
        case.update(status="DEPENDENCY_ERROR", result={"errorType": "APIConnectionError"})
    cases[8]["result"] = {"businessQuality": {"pending": 1}}
    cases[9]["result"] = {"output": "timeout"}
    report = {"status": "COMPLETED", "cases": cases}
    plan = retry_plan(report)
    assert plan["eligible"] and plan["counts"] == {"timeout": 5, "model": 3}
    assert [s["repetition"] for s in plan["samples"]] == list(range(1, 9))
    assert [s["repetition"] for s in retry_plan(report, ["model"])["samples"]] == [6, 7, 8]
    assert report_analysis(report)["pendingCount"] == 1


def test_retries_never_reopen_a_running_job_or_bypass_paired_replay():
    source = {"status": "COMPLETED", "cases": [{"scenarioId": "a", "status": "FAILED"}]}
    assert not retry_plan(dict(source, status="RUNNING"))["eligible"]
    assert not retry_plan(dict(source, manifest={"fixtureVersion": "traffic-v1"}))["eligible"]
    assert not retry_plan(dict(source, manifest={"retry": {"sourceRunId": "old"}}))["eligible"]
