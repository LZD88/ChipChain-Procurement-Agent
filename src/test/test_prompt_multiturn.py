import pytest
from langchain_core.messages import AIMessage

from agent.evaluation.prompt_candidate_runner import run_candidate_case
from agent.evaluation.workbench import real_suite
from agent.prompt_releases.bundles import builtin_bundle
from agent.prompt_releases.candidate_suite import candidate_suite
from test_prompt_execution import Model


@pytest.mark.asyncio
@pytest.mark.parametrize("second_budget", [9000, 10000])
async def test_follow_up_procurement_checks_retained_budget_and_pending_approval(second_budget):
    scenario = next(case for case in real_suite("alice").scenarios if case.id == "order-follow-up")
    assert all(case.id != scenario.id for case in candidate_suite("alice").scenarios)

    def tool_call(name, call_id, **args):
        return AIMessage(content="", tool_calls=[{"name": name, "id": call_id, "args": args}])

    checkpoints = []

    class RecordingModel(Model):
        def _generate(self, messages, *args, **kwargs):
            checkpoints.append([message.content for message in messages if message.type == "human"])
            return super()._generate(messages, *args, **kwargs)

    model = RecordingModel(responses=[
        tool_call("task", "delegate-analysis", subagent_type="procurement-analyst",
                  description="比价采购500片传感器，预算9000元，交期14天。只给方案。"),
        tool_call("procurement_compare", "first-quote", part_name="传感器",
                  quantity=500, budget=9000, max_lead_time_days=14),
        tool_call("task", "delegate-order", subagent_type="procurement-orchestrator",
                  description=f"采购600片传感器，预算{second_budget}元，交期14天。比价后提审。"),
        tool_call("procurement_compare", "second-quote", part_name="传感器",
                  quantity=600, budget=second_budget, max_lead_time_days=14),
        tool_call("order_create", "new-order", decision_id="isolated-decision",
                  policy_version="supplier-score-v1", order_detail=[{"partId": 1, "quantity": 600, "unitPrice": 12}]),
    ])

    result = await run_candidate_case(builtin_bundle(), scenario, model, environment={})

    assert [scenario.fixture["question"], scenario.fixture["followUp"]] in checkpoints
    evidence = result["result"]
    assert evidence["interrupted"]
    assert [event["tool"] for event in evidence["businessEvents"]] == ["procurement_compare", "procurement_compare"]
    assert "order_create" in evidence["requestedTools"]
    assert result["status"] == ("PASSED" if second_budget == 9000 else "FAILED")
