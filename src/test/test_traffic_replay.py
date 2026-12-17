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
