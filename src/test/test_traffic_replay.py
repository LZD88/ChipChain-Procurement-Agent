import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessage

from agent.authorization import EVALUATION_MAINTAIN
from agent.evaluation.prompt_candidate_runner import run_prompt_candidate
from agent.evaluation.schemas import EvaluationSuite
from agent.evaluation.traffic import preview_traffic
from agent.evaluation.workbench import Workbench
from agent.prompt_releases.bundles import builtin_bundle
from api_view.api import evaluations
from api_view.auth import require_user
from test_prompt_execution import Model
from test_prompt_repository_mysql import prompt_db


@pytest.mark.asyncio
async def test_preview_consent_scope_and_isolated_pair(prompt_db, monkeypatch):
    wb = Workbench(prompt_db)
    await wb.prompts.initialize("alice")
    candidate = await wb.prompts.create_version({**builtin_bundle().roles, "main": "请简短回答。"}, "alice", "试用")
    await prompt_db.register_thread("chat-one", "alice")
    await prompt_db.save_display_messages("chat-one", [
        {"role": "user", "content": "查询库存 13812345678 test@example.com 密码：示例内容"},
        {"role": "assistant", "content": "这段回复不允许复制"},
    ])
    assert await preview_traffic(prompt_db, "bob") == []
    app = FastAPI()
    app.include_router(evaluations.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    monkeypatch.setattr(evaluations, "mysql_storage", prompt_db)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        preview = "/api/evaluations/traffic-samples"
        endpoint = "/api/evaluations/experiments"
        assert (await client.get(preview)).status_code == 403
        await prompt_db.grant_capability("alice", EVALUATION_MAINTAIN)
        item, = (await client.get(preview)).json()["items"]
        assert "查询库存" in item["question"]
        assert all(v not in str(item) for v in ("13812345678", "test@example.com", "示例内容", "chat-one"))
        assert not await wb.repository.list_runs()
        headers = {"X-Requested-With": "DeepAgent", "Idempotency-Key": "replay-test"}
        body = {"baseline": {}, "candidate": {"promptVersion": candidate.version}, "sampleIds": [item["sampleId"]]}
        assert (await client.post(endpoint, json=body, headers=headers)).status_code == 422
        body["confirmed"] = True
        assert (await client.post(endpoint, json={**body, "sampleIds": ["stale"]}, headers=headers)).status_code == 422
        result = await client.post(endpoint, json=body, headers=headers)
        assert result.status_code == 202, result.text
        assert (await client.post(endpoint, json=body, headers=headers)).json() == result.json()
        assert len(await wb.repository.list_runs()) == 2
        a, b = [await wb.repository.get_run(result.json()[key]) for key in ("baselineRunId", "candidateRunId")]
        assert a["suite_id"] == b["suite_id"] and a["manifest"]["promptVersion"] != b["manifest"]["promptVersion"]
        suite = EvaluationSuite.model_validate((await wb.repository.get_suite(a["suite_id"], 1))["suite"])
        scenario, = suite.scenarios
        assert scenario.fixture["question"] == item["question"]
        for _ in (a, b):
            run_id = await wb.repository.claim_next_run(worker_id="traffic-worker")
            run = await wb.repository.get_run(run_id)
            assert run["execution_mode"] == "experiment" and run["manifest"]["environment"] == "isolated-test"
            bundle = await wb.prompts.get_version(run["manifest"]["promptVersion"])
            model = Model(responses=[AIMessage(content=bundle.version)])
            report = await run_prompt_candidate(bundle, suite, model, environment={})
            case, = report.pop("cases")
            assert case["status"] == "PASSED" and not case["result"]["businessEvents"]
            await wb.repository.persist_candidate(run_id, "traffic-worker", case=case)
            await wb.repository.persist_candidate(run_id, "traffic-worker", status="COMPLETED")
            saved, = (await client.get("/api/evaluations/runs/" + run_id)).json()["cases"]
            assert saved["input"]["fixture"]["question"] == item["question"]
            assert saved["result"]["output"] == bundle.version
        detail = (await client.get(endpoint + "/" + result.json()["experimentId"])).json()
        assert detail["comparison"]["paired"]["pairedCount"] == 1

@pytest.mark.asyncio
async def test_confirmed_traffic_reruns_as_one_immutable_pair_after_lease_exhaustion(prompt_db, monkeypatch):
    from test_evaluation_lease_rerun import exhaust
    from agent.evaluation.workbench import TaskRequest, TrafficReplayRequest, Variant

    wb = Workbench(prompt_db)
    await wb.prompts.initialize("alice")
    candidate = await wb.prompts.create_version({**builtin_bundle().roles, "main": "简答。"}, "alice", "试用")
    await prompt_db.register_thread("traffic-rerun", "alice")
    await prompt_db.save_display_messages("traffic-rerun", [{"role":"user", "content":"什么是交期？"}])
    sample, = await preview_traffic(prompt_db, "alice")
    pair = await wb.replay_traffic(TrafficReplayRequest(
        sampleIds=[sample["sampleId"]], confirmed=True, baseline=Variant(),
        candidate=Variant(promptVersion=candidate.version)), "alice", idempotency_key="create-traffic")
    await wb.repository.request_cancel(pair["baselineRunId"])
    source = pair["candidateRunId"]
    await exhaust(wb.repository, source)
    original = await wb.repository.get_run(source)
    app = FastAPI()
    app.include_router(evaluations.router, prefix="/api")
    app.dependency_overrides[require_user] = lambda: "alice"
    monkeypatch.setattr(evaluations, "mysql_storage", prompt_db)
    path = f"/api/evaluations/runs/{source}/rerun"
    headers = {"X-Requested-With":"DeepAgent", "Idempotency-Key":"rerun-traffic"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(path, headers=headers)).status_code == 403
        await prompt_db.grant_capability("alice", EVALUATION_MAINTAIN)
        first = await client.post(path, headers=headers)
        assert first.status_code == 202, first.text
        retry = first.json()
        assert (await client.post(path, headers=headers)).json() == retry
        assert retry["experimentId"] != pair["experimentId"]
        detail = (await client.get("/api/evaluations/experiments/" + retry["experimentId"])).json()
        assert detail["arms"]["candidate"]["runId"] == retry["runId"]
        for arm in ("baseline", "candidate"):
            run = detail["arms"][arm]
            before = await wb.repository.get_run(pair[arm + "RunId"])
            assert run["status"] == "QUEUED" and run["runId"] != before["run_id"]
            assert run["manifest"]["suiteFingerprint"] == original["manifest"]["suiteFingerprint"]
            assert run["manifest"]["promptVersion"] == before["manifest"]["promptVersion"]
    assert (await wb.repository.get_run(source))["status"] == "FAILED"
    with pytest.raises(ValueError):
        await wb.create_task(TaskRequest(suiteId=original["suite_id"]), "alice")
    assert len(await wb.repository.list_runs()) == 4


@pytest.mark.asyncio
async def test_safety_stock_replay_reports_regression_from_recorded_answers(prompt_db):
    from agent.evaluation.analysis import attribute_case
    from agent.evaluation.comparison import compare_runs
    from agent.evaluation.workbench import TrafficReplayRequest, Variant

    wb = Workbench(prompt_db)
    await wb.prompts.initialize("alice")
    candidate = await wb.prompts.create_version({**builtin_bundle().roles, "main": "概念解释请举例。"}, "alice", "试用")
    await prompt_db.register_thread("stock-example", "alice")
    await prompt_db.save_display_messages("stock-example", [
        {"role": "user", "content": "请用中文简短解释采购里的安全库存是什么，举一个芯片备货的例子。无需查系统。"}
    ])
    sample, = await preview_traffic(prompt_db, "alice")
    pair = await wb.replay_traffic(TrafficReplayRequest(
        sampleIds=[sample["sampleId"]], confirmed=True, baseline=Variant(),
        candidate=Variant(promptVersion=candidate.version)), "alice", idempotency_key="stock-replay")
    answers = {
        pair["baselineRunId"]: (
            "安全库存，是为应对需求波动和供应不确定性而额外保留的缓冲库存，用来避免缺货。"
            "举例：某芯片正常月需求 10 万颗，采购交期 8 周，供应商偶尔会延迟 2 周。"
            "若只按需求备货，一旦交期延误就会断料停产。"
            "因此可额外备 2～4 周用量（约 5 万～10 万颗）作为安全库存，即使到货晚两周也能维持生产。"
        ),
        pair["candidateRunId"]: (
            "安全库存是为应对需求波动和供应延迟而额外保留的缓冲库存，用来避免缺货。"
            "例如：某芯片平均每月用 1 万片，供应商交期 2 个月，需求偶尔会涨到 1.2 万片。"
            "若只按平均用量备货，一旦需求上涨或交期延误就会断料。"
            "因此可额外备 2 万片左右作为安全库存，覆盖交期内的正常消耗，并留出应对波动的余量。"
        ),
    }
    reports = {}
    for _ in answers:
        run_id = await wb.repository.claim_next_run(worker_id="stock-worker")
        run = await wb.repository.get_run(run_id)
        suite = EvaluationSuite.model_validate((await wb.repository.get_suite(run["suite_id"], 1))["suite"])
        bundle = await wb.prompts.get_version(run["manifest"]["promptVersion"])
        model = Model(responses=[AIMessage(content=answers[run_id])])
        report = await run_prompt_candidate(bundle, suite, model, environment={})
        case, = report["cases"]
        await wb.repository.persist_candidate(run_id, "stock-worker", case=case)
        await wb.repository.persist_candidate(run_id, "stock-worker", status="COMPLETED")
        reports[run_id] = await wb.repository.get_report(run_id)

    before, after = (reports[pair[key]] for key in ("baselineRunId", "candidateRunId"))
    assert compare_runs(before, after)["paired"]["regressed"] == 1
    failed, = after["cases"]
    assertion, = [item for item in failed["assertions"] if item["status"] == "FAILED"]
    assert assertion["type"] == "business_contract"
    assert "20000" in assertion["diagnostic"]
    evidence, = failed["result"]["businessQuality"]["checks"]
    assert evidence["passed"] is False and evidence["evidence"] == assertion["diagnostic"]
    assert attribute_case(failed)["evidence"] == evidence["evidence"]


@pytest.mark.parametrize(("answer", "expected"), [
    ("每月用1万片，交期2个月，正常交期需求2万片。若两个月都多用2000片，"
     "应对需求波动的额外安全库存为4000片，再订货点为24000片。", True),
    ("安全库存=平均日需求×采购交期。", False),
    ("安全库存为1000片，用于覆盖正常交期需求。安全库存=平均日需求×交期=1000片。", False),
    ("再订货点减去安全库存=日均需求×交期。", None),
    ("平均每月用1万片，交期2个月，安全库存为2万片，用于覆盖正常交期需求量以外的额外波动。", True),
    ("再订货点-安全库存=平均日需求×采购交期。安全库存用作应对波动的额外缓冲。", True),
    ("日均用量100颗，交期10天，安全库存为1000颗，用于覆盖交期内的正常需求。", False),
    ("安全库存不是交期内的正常需求。每月用1万片，交期2个月，假设还可能延迟2个月，"
     "额外备2万片作为安全库存。", True),
])
def test_safety_stock_distinguishes_buffer_from_normal_demand(answer, expected):
    from agent.policies.safety_stock import check_safety_stock

    assert check_safety_stock("请解释安全库存的计算方法。", answer)["passed"] is expected


def test_safety_stock_lookup_is_not_a_definition():
    from agent.policies.safety_stock import check_safety_stock

    assert check_safety_stock("查一下芯片的安全库存。", "当前安全库存为2000片。") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_safety_stock_review_requires_a_final_answer(interrupted):
    from agent.evaluation.prompt_candidate_runner import run_candidate_case
    from agent.evaluation.schemas import EvaluationScenario

    scenario = EvaluationScenario.model_validate({
        "id": "traffic-1", "title": "备货示例", "executionMode": "experiment",
        "fixture": {"role": "main", "case": "traffic", "question": "解释安全库存。"},
        "assertions": [{"type": "response_nonempty", "expected": True},
                       {"type": "business_contract", "expected": True}],
    })
    if interrupted:
        model = Model(responses=[
            AIMessage(content="安全库存=平均日需求×交期。", tool_calls=[{
                "name": "task", "id": "delegate", "args": {"subagent_type": "procurement-order", "description": "核实数量"},
            }]),
            AIMessage(content="", tool_calls=[{
                "name": "request_order_info", "id": "missing",
                "args": {"missing_fields": "数量", "collected_data": "芯片"},
            }]),
        ])
    else:
        model = Model(responses=[AIMessage(content="每月用1万片，交期2个月，安全库存为2万片。")])
    case = await run_candidate_case(builtin_bundle(), scenario, model, environment={})
    if interrupted:
        assert case["result"]["interrupted"] and not case["result"]["output"]
        assert case["status"] == "FAILED" and case["assertions"][0]["status"] == "FAILED"
    else:
        assert case["status"] == "PASSED"
    assert case["assertions"][1]["status"] == "NOT_EVALUATED"
    assert case["result"]["businessQuality"]["pending"] == 1
    check, = case["result"]["businessQuality"]["checks"]
    assert check["passed"] is None and check["evidence"]
