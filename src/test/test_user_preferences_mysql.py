import asyncio
from dataclasses import replace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from agent.middlewares.preferences import UserPreferencesMiddleware
from agent.mysql_storage import MySQLStorage
from agent.schema import ProcurementContext
from agent.user_preferences import UserPreferencesRepository, create_preferences_tools
from test_prompt_execution import Model
from test_prompt_repository_mysql import prompt_db


@pytest.mark.asyncio
async def test_preferences_survive_reconnect_and_stay_with_the_account(prompt_db):
    async with prompt_db.cursor() as cur:
        await cur.execute("INSERT INTO app_users VALUES ('alice_a', 'test', UTC_TIMESTAMP(6))")
        await cur.execute("INSERT INTO app_users VALUES ('aliceXa', 'test', UTC_TIMESTAMP(6))")
        await cur.execute("SELECT DATABASE() AS db")
        database = (await cur.fetchone())["db"]

    alice = UserPreferencesRepository(prompt_db, "alice_a")
    other = UserPreferencesRepository(prompt_db, "aliceXa")
    assert await alice.get() == {}
    assert await alice.update({"preferred_output": "table", "preferred_currency": "CNY"}) == {
        "preferred_output": "table", "preferred_currency": "CNY",
    }
    await other.update({"preferred_output": "text"})

    restarted = MySQLStorage(replace(prompt_db.settings, database=database, auto_create_database=False))
    try:
        await restarted.initialize()
        assert await UserPreferencesRepository(restarted, "alice_a").get() == {
            "preferred_output": "table", "preferred_currency": "CNY",
        }
        assert await UserPreferencesRepository(restarted, "aliceXa").get() == {"preferred_output": "text"}
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_concurrent_partial_preference_writes_and_reset(prompt_db):
    preferences = UserPreferencesRepository(prompt_db, "alice")
    await asyncio.gather(
        preferences.update({"preferred_output": "table"}),
        preferences.update({"preferred_currency": "USD"}),
    )
    assert await preferences.get() == {"preferred_output": "table", "preferred_currency": "USD"}
    with pytest.raises(ValueError, match="偏好字段或取值"):
        await preferences.update({"preferred_currency": "EUR", "unexpected_field": "invalid-value"})
    assert await preferences.update({"preferred_output": None}) == {"preferred_currency": "USD"}


@pytest.mark.asyncio
async def test_preference_tool_requires_long_term_intent_and_next_turn_reloads(prompt_db):
    repository = UserPreferencesRepository(prompt_db, "alice")
    def save(call_id):
        return AIMessage(content="", tool_calls=[{
            "name": "set_user_preferences", "id": call_id,
            "args": {"changes": {"preferred_output": "table"}},
        }])

    model = Model(responses=[
        save("temporary-format"),
        AIMessage(content="本轮使用表格"),
        save("question-format"),
        AIMessage(content="可以使用表格"),
        save("long-term-format"),
        AIMessage(content="以后使用表格"),
        AIMessage(content="已整理"),
        AIMessage(content="已整理"),
    ])
    graph = create_agent(
        model, tools=list(create_preferences_tools(repository)),
        middleware=[UserPreferencesMiddleware(prompt_db)], context_schema=ProcurementContext,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "pref-existing-thread"}}
    context = ProcurementContext(user_id="alice", username="alice")

    await graph.ainvoke({"messages": [("user", "这次用表格，其他时候照旧")]}, config, context=context)
    assert await repository.get() == {}
    await graph.ainvoke({"messages": [("user", "以后用表格吗？")]}, config, context=context)
    assert await repository.get() == {}
    updated = await graph.ainvoke({"messages": [("user", "以后就用表格")]}, config, context=context)
    assert await repository.get() == {"preferred_output": "table"}, [
        message.content for message in updated["messages"] if message.type == "tool"
    ]

    for thread_id in ("pref-existing-thread", "pref-new-thread"):
        model.seen.clear()
        await graph.ainvoke({"messages": [("user", "请整理查询结果")]},
                            {"configurable": {"thread_id": thread_id}}, context=context)
        assert any(message.type == "system" and "preferred_output: table" in message.text
                   for message in model.seen)
