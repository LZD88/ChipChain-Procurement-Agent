from datetime import datetime, timedelta, timezone
from typing import TypedDict
from uuid import uuid4

import httpx
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from agent.decision_repository import DecisionRepository
from api_view import auth
from api_view.api import chat, history
from test_chat_run_status_api import chat_app, prompt_db
from test_decision_repository import make_evidence
from test_prompt_execution import Model


@pytest.mark.asyncio
async def test_history_restores_only_the_current_unresolved_approval(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    app.include_router(history.router, prefix="/api")
    monkeypatch.setattr(history, "mysql_storage", prompt_db)
    evidence = make_evidence()
    await prompt_db.register_thread(evidence.thread_id, "alice")
    repository = DecisionRepository(prompt_db)
    await repository.insert(evidence)

    @tool
    async def order_create(decision_id: str) -> str:
        """Create one draft order linked to a procurement decision."""
        return decision_id

    graph = create_agent(
        Model(responses=[AIMessage(content="", tool_calls=[{
            "name": "order_create", "args": {"decision_id": evidence.decision_id}, "id": "approval-test",
        }])]),
        tools=[order_create], checkpointer=prompt_db.checkpointer,
        middleware=[HumanInTheLoopMiddleware(interrupt_on={"order_create": True})],
    )
    config = chat.agent_loader.create_config(evidence.thread_id, user_id="alice")
    result = await graph.ainvoke({"messages": [{"role": "user", "content": "创建采购单"}]}, config)
    actions = result["__interrupt__"][0].value["action_requests"]
    path = f"/api/history/{evidence.thread_id}/messages"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(path, headers=headers)).json()["interrupt_data"] is None
        await chat.record_hitl_approval_requests(
            repository, thread_id=evidence.thread_id, user_id="alice", action_requests=actions,
        )
        response = await client.get(path, headers=headers)
        assert response.headers["Cache-Control"] == "no-store"
        restored = response.json()["interrupt_data"]
        assert restored["interrupt_type"] == "hitl_approval"
        assert restored["action_requests"][0]["args"]["decision_id"] == evidence.decision_id

        async with prompt_db.cursor() as cur:
            await cur.execute("INSERT INTO app_users VALUES ('bob', 'test', UTC_TIMESTAMP(6))")
        token = str(uuid4())
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=5)).replace(tzinfo=None)
        await prompt_db.create_auth_session(auth.token_hash(token), "bob", expiry)
        assert (await client.get(path, headers={"Cookie": f"{auth.COOKIE_NAME}={token}"})).status_code == 404

        # Approval is already consumed, even if the graph has not resumed yet.
        await chat.record_hitl_resume_events(
            repository, thread_id=evidence.thread_id, user_id="alice", decisions=[{"type": "approve"}],
        )
        assert (await client.get(path, headers=headers)).json()["interrupt_data"] is None


class SupplementState(TypedDict):
    question: str


@pytest.mark.asyncio
async def test_history_recovers_nested_supplement_and_clears_it_after_resume(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    app.include_router(history.router, prefix="/api")
    monkeypatch.setattr(history, "mysql_storage", prompt_db)
    thread_id = "supplement-history"
    await prompt_db.register_thread(thread_id, "alice")

    def collect(state: SupplementState) -> SupplementState:
        answer = interrupt({
            "type": "order_info_request", "missing_fields": "到货日期", "collected_data": state["question"],
        })
        return {"question": answer["supplement"]}

    inner = StateGraph(SupplementState).add_node(collect).add_edge(START, "collect").add_edge("collect", END)
    outer = StateGraph(SupplementState).add_node("order_agent", inner.compile())
    graph = outer.add_edge(START, "order_agent").add_edge("order_agent", END).compile(
        checkpointer=prompt_db.checkpointer,
    )
    config = chat.agent_loader.create_config(thread_id, user_id="alice")
    await graph.ainvoke({"question": "数量 100"}, config)

    path = f"/api/history/{thread_id}/messages"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(path, headers=headers)
        restored = response.json()["interrupt_data"]
        assert restored["interrupt_type"] == "order_info_supplement"
        assert restored["missing_fields"] == "到货日期"
        assert restored["collected_data"] == "数量 100"

        await graph.ainvoke(Command(resume={"supplement": "明天"}), config)
        assert (await client.get(path, headers=headers)).json()["interrupt_data"] is None
