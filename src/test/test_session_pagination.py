from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint

from api_view.api import history
from test_chat_run_status_api import chat_app, prompt_db


@pytest.mark.asyncio
async def test_sidebar_pages_ordered_metadata_without_loading_display_bodies(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    app.include_router(history.router, prefix="/api")
    monkeypatch.setattr(history, "mysql_storage", prompt_db)
    read_bodies = AsyncMock(side_effect=AssertionError("Sidebar must not fetch message bodies"))
    monkeypatch.setattr(history.agent_loader, "get_display_messages", read_bodies)

    async with prompt_db.cursor() as cur:
        await cur.execute("INSERT INTO app_users VALUES ('bob','test',UTC_TIMESTAMP(6))")
    await prompt_db.create_project("demo-project", "alice", "演示项目")
    await prompt_db.register_thread("pinned", "alice", "demo-project")
    await prompt_db.update_thread_metadata("pinned", "alice", title="自定义标题", pinned=True)
    for thread_id in ("recent-a", "recent-b", "empty"):
        await prompt_db.register_thread(thread_id, "alice")
    await prompt_db.register_thread("other-account", "bob")

    long_title = "采购会话" * 15
    for thread_id in ("pinned", "recent-a", "recent-b", "other-account"):
        await prompt_db.save_display_messages(thread_id, [
            {"id": "intro", "role": "assistant", "content": "您好"},
            {"id": "question", "role": "user", "content": long_title},
        ])
    async with prompt_db.cursor() as cur:
        await cur.execute(
            "UPDATE session_display_messages SET updated_at = "
            "CASE WHEN thread_id = 'pinned' THEN '2026-01-01' ELSE '2026-02-01' END"
        )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        first = (await client.get("/api/history?page=1&limit=2")).json()
        assert first["total"] == 3
        assert [row["thread_id"] for row in first["sessions"]] == ["pinned", "recent-b"]
        assert first["sessions"][0]["title"] == "自定义标题"
        assert first["sessions"][0]["pinned"] is True
        assert first["sessions"][0]["project_id"] == "demo-project"
        assert first["sessions"][1]["title"] == long_title[:50] + "..."
        assert first["sessions"][1]["message_count"] == 2

        second = (await client.get("/api/history?page=2&limit=2")).json()
        assert [row["thread_id"] for row in second["sessions"]] == ["recent-a"]
        finished = (await client.get("/api/history?page=3&limit=2")).json()
        assert finished["total"] == 3
        assert finished["sessions"] == []
    read_bodies.assert_not_called()


@pytest.mark.asyncio
async def test_sidebar_keeps_checkpoint_only_sessions_and_reuses_summary(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    app.include_router(history.router, prefix="/api")
    monkeypatch.setattr(history, "mysql_storage", prompt_db)
    await prompt_db.register_thread("legacy", "alice")

    async def save_checkpoint(messages):
        checkpoint = empty_checkpoint()
        version = checkpoint["id"]
        checkpoint["channel_values"] = {"messages": messages}
        checkpoint["channel_versions"] = {"messages": version}
        await prompt_db.checkpointer.aput(
            {"configurable": {"thread_id": "legacy", "checkpoint_ns": ""}},
            checkpoint, {"source": "loop", "step": 1}, checkpoint["channel_versions"],
        )

    first_turn = [HumanMessage(content="旧采购询价"), AIMessage(content="收到")]
    await save_checkpoint(first_turn)
    assert len(await history.agent_loader.get_current_messages("legacy")) == 2

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        initial = (await client.get("/api/history")).json()
        summary, = initial["sessions"]
        assert summary["thread_id"] == "legacy"
        assert summary["title"] == "旧采购询价"
        assert summary["message_count"] == 2

        checkpoint_reads = AsyncMock(wraps=prompt_db.checkpointer.aget_tuple)
        monkeypatch.setattr(prompt_db.checkpointer, "aget_tuple", checkpoint_reads)
        assert (await client.get("/api/history")).json() == initial
        checkpoint_reads.assert_not_called()

        await save_checkpoint([*first_turn, HumanMessage(content="继续询价"), AIMessage(content="收到")])
        updated = (await client.get("/api/history")).json()["sessions"]
        assert updated[0]["title"] == "旧采购询价"
        assert updated[0]["message_count"] == 4
