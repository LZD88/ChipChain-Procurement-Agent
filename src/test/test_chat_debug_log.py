"""Chat debug logs stay opt-in, bounded and off the request event loop."""

import json
from types import SimpleNamespace

import pytest

from api_view import chat_debug_log
from api_view.chat_debug_log import chat_debug_logging, write_debug_log


def records(path):
    return [
        json.loads(line.partition(" INFO ")[2])
        for line in path.read_text(encoding="utf-8").splitlines()
        if " INFO " in line
    ]


@pytest.mark.asyncio
async def test_opt_in_writer_logs_summaries_without_user_or_model_content(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DEBUG_LOG_ENABLED", "true")
    path = tmp_path / "chat-stream.log"
    token = SimpleNamespace(
        type="AIMessageChunk",
        name="assistant",
        id="message-1",
        content="SECRET TOKEN CONTENT",
        tool_call_chunks=[{
            "name": "order_create", "id": "call-1", "index": 0,
            "args": '{"secret":"SECRET TOOL ARGUMENT"}',
        }],
    )

    async with chat_debug_logging(path):
        write_debug_log("thread-1", "TOKEN", {
            "message": "SECRET USER PROMPT",
            "source": "main",
            "tool_result": {"text": "SECRET TOOL RESULT"},
        }, raw_token=token)

    (record,) = records(path)
    assert record["threadId"] == "thread-1"
    assert record["event"] == "TOKEN"
    assert record["data"]["message"] == {"chars": len("SECRET USER PROMPT")}
    assert record["data"]["tool_result"] == {"fields": 1}
    assert record["token"]["content"] == {"chars": len("SECRET TOKEN CONTENT")}
    assert record["token"]["toolCallChunks"][0]["args"] == {"chars": len('{"secret":"SECRET TOOL ARGUMENT"}')}
    raw = path.read_text(encoding="utf-8")
    for secret in ("SECRET USER PROMPT", "SECRET TOOL RESULT", "SECRET TOKEN CONTENT", "SECRET TOOL ARGUMENT"):
        assert secret not in raw


@pytest.mark.asyncio
async def test_writer_is_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_DEBUG_LOG_ENABLED", raising=False)
    path = tmp_path / "chat-stream.log"

    async with chat_debug_logging(path):
        write_debug_log("thread-1", "TOKEN", {"content": "not written"})

    assert not path.exists()


@pytest.mark.asyncio
async def test_writer_rotates_instead_of_growing_one_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DEBUG_LOG_ENABLED", "true")
    path = tmp_path / "chat-stream.log"

    async with chat_debug_logging(path, max_bytes=500, backup_count=1):
        for index in range(12):
            write_debug_log(f"thread-{index}", "MARKER", {
                "source": "main", "marker": "x" * 150, "count": index,
            })

    assert path.exists()
    assert path.with_name(path.name + ".1").exists()


@pytest.mark.asyncio
async def test_unwritable_path_degrades_without_stopping_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DEBUG_LOG_ENABLED", "true")
    file_path = tmp_path / "not-a-directory"
    file_path.write_text("occupied", encoding="utf-8")

    async with chat_debug_logging(file_path / "chat-stream.log"):
        write_debug_log("thread-1", "TOKEN", {"content": "not written"})

    assert file_path.is_file()


@pytest.mark.asyncio
async def test_dropped_records_are_reported_in_the_log(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DEBUG_LOG_ENABLED", "true")
    path = tmp_path / "chat-stream.log"

    async with chat_debug_logging(path):
        writer = chat_debug_log._active_writer
        monkeypatch.setattr(writer, "write", lambda *args: (_ for _ in ()).throw(RuntimeError("write failed")))
        write_debug_log("thread-1", "TOKEN", {"source": "main"})

    assert '"event":"DEBUG_LOG_DROPPED","dropped":1' in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_nested_context_does_not_stop_the_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DEBUG_LOG_ENABLED", "true")
    path = tmp_path / "chat-stream.log"

    async with chat_debug_logging(path):
        async with chat_debug_logging(path):
            write_debug_log("thread-inner", "INNER", {"source": "main"})
        write_debug_log("thread-owner", "OWNER", {"source": "main"})

    raw = path.read_text(encoding="utf-8")
    assert '"event":"INNER"' in raw
    assert '"event":"OWNER"' in raw
