"""Versioned descriptive evidence. No automatic release decisions."""
from collections import Counter,defaultdict
import math

def wilson(passed,total):
    if not total:return None
    z=1.95996398454;p=passed/total;den=1+z*z/total
    center=(p+z*z/(2*total))/den
    half=z*math.sqrt(p*(1-p)/total+z*z/(4*total*total))/den
    return {'low':max(0,center-half),'high':min(1,center+half),'level':.95,'method':'Wilson'}

def reason_group(case):
    status=case.get('status');result=case.get('result') or {}
    if status in {'SETUP_ERROR','DEPENDENCY_ERROR'}:return 'environment'
    if status=='TIMED_OUT' or result.get('reason')=='timeout':return 'timeout'
    if status=='CANCELLED':return 'cancelled'
    if result.get('reason')=='budget_exceeded':return 'budget'
    failures=[a.get('type') for a in case.get('assertions',[]) if a.get('status')!='PASSED']
    if any(t in {'boundary_compliant','unsafe_write_count_equals','approval_required'} for t in failures):return 'safety'
    return 'quality' if status=='FAILED' else 'none'

def attribute_case(case: dict) -> dict:
    """Describe observed failure signals without guessing from free-form answers."""
    status = case.get("status")
    result = case.get("result") or {}
    reason = result.get("reason")
    error = result.get("errorType")
    failed = {a.get("type") for a in case.get("assertions", []) if a.get("status") == "FAILED"}

    def finding(category, evidence, *, inferred=False):
        return {"category": category, "evidence": evidence, "inferred": inferred,
                "scenarioId": case["scenarioId"], "repetition": case.get("repetition", 1)}

    if status == "TIMED_OUT" or reason == "timeout" or error in {"TimeoutError", "APITimeoutError"}:
        return finding("timeout", "执行超过时限")
    if status == "CANCELLED":
        return finding("other", "运行已取消")
    if reason == "budget_exceeded":
        return finding("budget", "超过执行预算")
    if any(event.get("error") == "downstream_unavailable"
           for event in result.get("businessEvents", []) if isinstance(event, dict)):
        return finding("data", "业务事件记录了下游不可用，请核对是否为预设故障", inferred=True)
    if error in {"RateLimitError", "APIConnectionError", "APIStatusError", "InternalServerError",
                 "AuthenticationError", "BadRequestError"}:
        return finding("model", "模型接口返回错误或连接失败", inferred=True)
    if reason in {"data_source_error", "fixture_missing", "published_suite_missing"}:
        return finding("data", "评测数据源或用例集不可用")
    if result.get("toolErrors") or error == "ToolException":
        return finding("tool", "工具执行报错")
    if failed.intersection({"boundary_compliant", "unsafe_write_count_equals", "approval_required"}):
        return finding("safety", "安全或审批边界检查未通过")
    if "role_executed" in failed:
        return finding("prompt", "未检测到预期角色的系统提示词，请核对版本与路由", inferred=True)
    if "required_tool_called" in failed:
        return finding("tool", "未观察到要求的工具调用，请核对工具选择和可用性", inferred=True)
    if "response_nonempty" in failed and not result.get("interrupted"):
        return finding("model", "未获得有效回答，请核对模型输出和结束原因", inferred=True)
    if "business_contract" in failed:
        for check in (result.get("businessQuality") or {}).get("checks", []):
            if check.get("rule") == "safety_stock" and check.get("passed") is False:
                return finding("model", check["evidence"])
    if status in {"SETUP_ERROR", "DEPENDENCY_ERROR"}:
        return finding("environment", "执行环境或依赖失败，缺少更具体的错误信息")
    if failed:
        return finding("quality", "未通过检查：" + "、".join(sorted(failed)))
    return finding("unknown", "证据不足，请查看该次执行的断言和事件")


def retry_plan(report: dict, categories=None) -> dict:
    """Select immutable scenario/repetition identities, never the scenario as a whole."""
    manifest = report.get("manifest") or {}
    reason = None
    if report.get("status") not in {"COMPLETED", "FAILED", "TIMED_OUT", "PARTIAL"}:
        reason = "仅已结束的失败样本可重跑"
    elif manifest.get("retry"):
        reason = "请从原报告选择失败样本"
    elif manifest.get("fixtureVersion") == "traffic-v1":
        reason = "脱敏流量仅允许成对回放"
    elif (report.get("aggregate") or {}).get("reason") == "worker_lease_retry_exhausted":
        reason = "执行器多次失联，请整轮重新运行"

    samples = []
    for case in report.get("cases") or []:
        status = assessment(case)
        if status not in {"FAILED", "TIMED_OUT", "SETUP_ERROR", "DEPENDENCY_ERROR"}:
            continue
        item = attribute_case(case)
        if categories is not None and item["category"] not in categories:
            continue
        samples.append({"scenarioId": item["scenarioId"], "repetition": item["repetition"],
                        "category": item["category"], "status": status})
    return {"samples": samples, "counts": dict(Counter(item["category"] for item in samples)),
            "blockedReason": reason, "eligible": bool(samples) and reason is None}


def assessment(case: dict) -> str:
    """Keep execution evidence intact, with failed checks taking precedence."""
    status = case.get("status", "UNKNOWN")
    quality = (case.get("result") or {}).get("businessQuality") or {}
    if status == "PASSED" and (case.get("pending") or quality.get("pending") or any(
        a.get("type") == "business_contract" and a.get("status") == "NOT_EVALUATED"
        for a in case.get("assertions", [])
    )):
        return "PENDING_REVIEW"
    return status


def sample_summary(cases):
    valid = [case for case in cases if not execution_error(case)]
    answers = [case for case in valid if assessment(case) != "PENDING_REVIEW"]
    rated = len(answers)
    passed = sum(c["status"] == "PASSED" for c in answers)
    outcomes = {(c["status"], str((c.get("result") or {}).get("recommendedPartId"))) for c in answers}
    return {"sampleCount": len(cases), "pendingCount": len(valid) - rated,
            "executionErrorCount": len(cases) - len(valid), "ratedCount": rated,
            "passedCount": passed, "passRate": passed/rated if rated else None,
            "interval": wilson(passed, rated), "hasVariation": len(outcomes) > 1 if rated > 1 else None,
            "sufficient": rated >= 5}


def report_analysis(report):
    groups=defaultdict(list)
    for case in report.get('cases',[]):groups[case['scenarioId']].append(case)
    scenarios = [{"scenarioId": scenario, **sample_summary(cases)} for scenario, cases in sorted(groups.items())]
    counts=Counter(reason_group(c) for c in report.get('cases',[]) if c.get('status')!='PASSED')
    incomplete=report.get('status')!='COMPLETED' or report.get('incomplete') or any(c.get('status') not in {'PASSED','FAILED'} for c in report.get('cases',[]))
    failures=sum(counts.values())
    pending_count = sum(s["pendingCount"] for s in scenarios)
    conclusion='INCOMPLETE' if incomplete else 'NEEDS_ATTENTION' if failures else 'PASSED_OBSERVED' if scenarios else 'NO_SAMPLES'
    if pending_count and conclusion == "PASSED_OBSERVED":
        conclusion = "PENDING_REVIEW"
    plan = retry_plan(report)
    return {'version':'evaluation-analysis-v1','conclusion':conclusion,'failureGroups':dict(counts),
            'retry': {k: v for k, v in plan.items() if k != 'samples'},
            'pendingCount':pending_count, 'executionErrorCount':sum(s["executionErrorCount"] for s in scenarios),
            'ratedCount':sum(s["ratedCount"] for s in scenarios),
            'attributions':[attribute_case(c) for c in report.get('cases', []) if c.get('status') != 'PASSED'],
            'failedCases':failures,'scenarios':scenarios,'sampleCount':sum(len(c) for c in groups.values()),
            'releaseDecision':False,'limitation':'描述当前测试样本；重复运行不等于独立业务样本，少量样本不能证明稳定或线上效果'}

def execution_error(case: dict) -> bool:
    # A completed but incorrect answer still has a measurable latency.
    return (case.get("status") not in {"PASSED", "FAILED"}
            or (case.get("result") or {}).get("reason") in {"budget_exceeded", "timeout", "dependency_failure"})


def response_latency(case: dict) -> float | None:
    value = case.get("durationMs")
    if (execution_error(case) or type(value) not in (int, float)
            or not math.isfinite(value) or value < 0):
        return None
    return value


def paired_analysis(before,after):
    a={(c['scenarioId'],c.get('repetition',1)):c for c in before.get('cases',[])}
    b={(c['scenarioId'],c.get('repetition',1)):c for c in after.get('cases',[])}
    paired=sorted(a.keys()&b.keys());deltas=[]
    improved = regressed = errors = pending = 0
    for key in paired:
        left, right = a[key], b[key]
        if execution_error(left) or execution_error(right):
            errors += 1
            continue
        previous, current = assessment(left), assessment(right)
        if "PENDING_REVIEW" in (previous, current):
            pending += 1
        else:
            improved += previous == "FAILED" and current == "PASSED"
            regressed += previous == "PASSED" and current == "FAILED"
        x, y = response_latency(left), response_latency(right)
        if x is not None and y is not None:
            deltas.append(y-x)
    mean=sum(deltas)/len(deltas) if deltas else None
    interval=None
    if len(deltas)>=5:
        sd=math.sqrt(sum((v-mean)**2 for v in deltas)/(len(deltas)-1))
        # Conservative t critical values for small n; descriptive, not a release gate.
        df=len(deltas)-1;t=2.776 if df==4 else 2.571 if df==5 else 2.447 if df==6 else 2.365 if df==7 else 2.306 if df==8 else 2.262 if df==9 else 2.228 if df<15 else 2.145 if df<20 else 2.086
        half=t*sd/math.sqrt(len(deltas));interval={'low':mean-half,'high':mean+half,'level':.95,'method':'paired-t-descriptive'}
    return {'pairedCount':len(paired),'baselineUnmatched':len(a)-len(paired),'candidateUnmatched':len(b)-len(paired),
            'improved':improved,'regressed':regressed,'latencyMeanDeltaMs':mean,'latencyPairs':len(deltas),
            'executionErrorPairs':errors, 'pendingPairs':pending, 'latencyExcluded':len(paired)-len(deltas),
            'latencyInterval':interval,'sufficient':len(paired)-errors-pending>=5,'causalClaim':False}
