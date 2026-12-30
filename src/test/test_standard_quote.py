import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel

from agent.diagnostics import CURRENT_DIAGNOSTIC, RequestDiagnostic
from agent.invocation_context import verify_invocation
from agent.request_routing import StandardQuote, route_request
from agent.standard_quote import build_standard_quote_graph
from api_view.api import chat


QUESTION = "标准比价：500片六轴惯性传感器，预算9000.50元，14天内交付"


def test_quote_fields_and_routing_bounds():
    assert route_request(QUESTION).quote == StandardQuote("六轴惯性传感器", 500, Decimal("9000.50"), 14, "片")
    assert route_request(QUESTION.replace("500片", "500套")).quote.unit == "套"
    for other in (
        QUESTION + "；然后创建订单",
        QUESTION + "（另外生成文件）",
        "标准比价：500片六轴惯性传感器，预算9000元",
        QUESTION.replace("9000.50", "0.00"),
    ):
        assert route_request(other).mode == "sandbox"
    assert route_request(QUESTION, enabled=False).mode == "sandbox"
    assert route_request(QUESTION, resume=True).mode == "sandbox"
    assert route_request("查询物料编号24的净补货建议").mode == "lightweight"
    assert route_request("查询物料编号24的净补货建议并下单").mode == "sandbox"


class CompareArgs(BaseModel):
    part_name: str
    quantity: int
    unit: str
    budget: float
    max_lead_time_days: int
    invocation_envelope: dict


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_standard_quote_stream_only_invokes_signed_comparison(monkeypatch, success):
    secret = "local-test-secret-for-quote-signatures"
    monkeypatch.setenv("MCP_INVOCATION_SIGNING_SECRET", secret)
    monkeypatch.setenv("AGENT_REQUEST_ROUTING_ENABLED", "true")
    decision_id = "DEC-TEST-QUOTE"
    calls = []

    async def compare(**kwargs):
        calls.append(kwargs)
        assert verify_invocation(kwargs["invocation_envelope"], audience="procurement_compare",
                                 secret=secret.encode())["sub"] == "alice"
        data = {"candidates": [], "recommendedPartId": None}
        data.update({"decisionId": decision_id} if success else {"error": "private test reason"})
        return [{"type": "text", "text": json.dumps(data)}], data

    tool = StructuredTool.from_function(coroutine=compare, name="procurement_compare",
                                        description="test comparison", args_schema=CompareArgs,
                                        response_format="content_and_artifact")
    saver = InMemorySaver()
    graph = build_standard_quote_graph(tool, route_request(QUESTION).quote, checkpointer=saver)
    config = {"configurable": {"thread_id": "test-thread", "user_id": "alice"}}
    loader = SimpleNamespace(
        create_config=Mock(return_value=config), get_standard_quote_agent=Mock(return_value=graph),
        get_lightweight_agent=Mock(side_effect=AssertionError("No model graph")),
        get_agent_for_user=AsyncMock(side_effect=AssertionError("No sandbox")),
        get_display_messages=AsyncMock(return_value=[]), save_display_messages=AsyncMock(),
    )
    monkeypatch.setattr(chat, "agent_loader", loader)
    monkeypatch.setattr(chat, "write_debug_log", Mock())
    diagnostic = RequestDiagnostic()
    token = CURRENT_DIAGNOSTIC.set(diagnostic)
    try:
        events = [json.loads(item[5:]) async for item in chat.stream_chat_response(
            QUESTION, "test-thread", user_id="alice")]
    finally:
        CURRENT_DIAGNOSTIC.reset(token)

    assert len(calls) == 1
    assert {key: value for key, value in calls[0].items() if key != "invocation_envelope"} == {
        "part_name": "六轴惯性传感器", "quantity": 500, "unit": "片", "budget": 9000.50, "max_lead_time_days": 14,
    }
    assert diagnostic.route == "standard_quote"
    assert events[0]["type"] == "session"
    loader.get_agent_for_user.assert_not_awaited()
    if success:
        assert events[-1]["type"] == "done" and decision_id in events[-1]["content"]
        assert "没有候选" in events[-1]["content"]
        assert diagnostic.links["decisionId"] == decision_id
        assert (await graph.aget_state(config)).values["messages"][-1].content == events[-1]["content"]
        assert decision_id in loader.save_display_messages.call_args.args[1][-1]["content"]
    else:
        assert events[-1]["type"] == "error"
        assert "暂未完成" in events[-1]["message"] and "private" not in events[-1]["message"]
        assert "decisionId" not in diagnostic.links
