"""Observable stream order, durable display state and cancellation behavior."""
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessageChunk, ToolMessage

from agent.diagnostics import RequestDiagnostic
from agent.platform.runtime import PINNED_CONFIG
from api_view.api import chat
from api_view.chat_transcript import ChatTranscript
from api_view.observability import StreamObservation
from api_view.runtime_preparation import GraphLease


def test_parallel_tool_results_are_not_agent_tokens_and_keep_their_owner():
    diagnostic = RequestDiagnostic()
    history = ChatTranscript("thread", StreamObservation("chat"), diagnostic)
    history.start([], "比价", resume=False)

    def feed(token, ns=()):
        return history.feed({"type": "messages", "data": (token, {}), "ns": ns})

    events = feed(AIMessageChunk(content="", tool_call_chunks=[
        {"name": "task", "id": "outer", "index": 0, "args": '{"subagent_type":"supply"}'},
    ]))
    nested = ("tools:inner",)
    events += feed(AIMessageChunk(content="", tool_call_chunks=[
        {"name": "inventory", "id": "inner", "index": 0, "args": '{"part":'},
    ]), nested)
    events += feed(AIMessageChunk(content="", tool_call_chunks=[{"index": 0, "args": "2}"}]), nested)
    events += feed(ToolMessage(content='{"decisionId":"DEC-1"}', name="inventory", tool_call_id="inner"), nested)
    events += feed(ToolMessage(content='{"orderId":7}', name="task", tool_call_id="outer"))
    events += feed(AIMessageChunk(content="已核对"))
    assert [event["type"] for event in events] == [
        "tool_start", "tool_args", "tool_start", "tool_args", "tool_args",
        "tool_result", "tool_end", "tool_result", "tool_end", "token",
    ]
    assert events[5]["source"] == "supply"
    assert history.content == "已核对"
    assert diagnostic.links == {"decisionId": "DEC-1", "orderId": "7"}
    assert [(row["id"], json.loads(row["args"]), row["tool_status"])
            for row in history.messages if row["role"] == "tool"] == [
        ("outer", {"subagent_type": "supply"}, "done"), ("inner", {"part": 2}, "done"),
    ]


@pytest.mark.asyncio
async def test_early_close_releases_graph_and_model_snapshot_before_returning(monkeypatch):
    closed = []

    async def chunks(**kwargs):
        try:
            yield {"type": "messages", "data": (AIMessageChunk(content="收到"), {})}
        finally:
            closed.append("stream")

    async def release(entry):
        closed.append("lease")

    async def acquire(*args, **kwargs):
        return GraphLease(SimpleNamespace(release=release), SimpleNamespace(graph=SimpleNamespace(astream=chunks)))

    async def history(thread_id):
        return []

    monkeypatch.setattr(chat.agent_loader, "get_agent_for_user", acquire)
    monkeypatch.setattr(chat.agent_loader, "get_display_messages", history)
    before = PINNED_CONFIG.get()
    stream = chat.stream_chat_response("采购计划", "early-close", user_id="qa")
    async for frame in stream:
        if json.loads(frame[5:])["type"] == "token":
            break
    await stream.aclose()
    assert closed == ["stream", "lease"]
    assert PINNED_CONFIG.get() is before
