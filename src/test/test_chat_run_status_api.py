import asyncio
import importlib
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from starlette.requests import ClientDisconnect

from agent.chat_runs import ChatRunRepository
from agent.decision_repository import DecisionRepository
from agent.input_guard import InputSafetyError
from agent.mysql_storage import CompatibleAIOMySQLSaver
from agent.prompt_releases.repository import PromptRepository
from api_view import auth, chat_execution as chat_execution_module
from api_view.api import chat
from api_view.chat_execution import ChatExecution, MAX_BUFFERED_EVENTS, chat_execution_lifespan
from api_view.chat_recovery import ChatRecovery
from api_view.request_diagnostics import RequestDiagnosticsMiddleware
from test_decision_repository import make_evidence
from test_prompt_execution import Model
from test_prompt_repository_mysql import prompt_db


class DiagnosticProbe:
    def __init__(self):
        self.summaries = {}
        self.completed = {}

    def submit(self, summary):
        request_id = summary["requestId"]
        self.summaries.setdefault(request_id, []).append(summary)
        self.completed.setdefault(request_id, asyncio.Event()).set()

    async def wait_for(self, request_id):
        await asyncio.wait_for(self.completed.setdefault(request_id, asyncio.Event()).wait(), 5)
        (summary,) = self.summaries[request_id]
        return summary


async def disconnect_after_first_event(app, headers, path, payload, *, spec_version="2.4"):
    body = json.dumps(payload).encode()
    response_headers = {}
    sent_body = False
    first_event = asyncio.Event()

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body}
        await first_event.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            response_headers.update(message["headers"])
        if message["type"] == "http.response.body" and message.get("body", b"").startswith(b"data:"):
            if spec_version == "2.4":
                raise OSError("client disconnected")
            first_event.set()

    scope = {
        "type": "http", "asgi": {"spec_version": spec_version}, "method": "POST", "path": path,
        "headers": [(key.lower().encode(), value.encode()) for key, value in {
            **headers, "Content-Type": "application/json",
        }.items()],
        "query_string": b"",
    }
    if spec_version == "2.4":
        with pytest.raises(ClientDisconnect):
            await asyncio.wait_for(app(scope, receive, send), 5)
    else:
        await asyncio.wait_for(app(scope, receive, send), 5)
    return response_headers[b"x-request-id"].decode()


@pytest.mark.asyncio
async def test_chat_run_status_requires_a_session_and_hides_other_accounts(prompt_db, monkeypatch):
    monkeypatch.setattr(auth, "mysql_storage", prompt_db)
    monkeypatch.setattr(chat, "mysql_storage", prompt_db)
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("INSERT INTO app_users VALUES ('bob','test',UTC_TIMESTAMP(6))")

    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)
    headers_by_user = {}
    for user_id in ("alice", "bob"):
        token = str(uuid4())
        await prompt_db.create_auth_session(auth.token_hash(token), user_id, expires_at)
        headers_by_user[user_id] = {"Cookie": f"{auth.COOKIE_NAME}={token}"}

    await prompt_db.register_thread("status-thread", "alice")
    request_id = uuid4()
    await ChatRunRepository(prompt_db).claim(
        "alice", request_id, "resume", {"supplement": "仅用于测试的补充信息"},
        thread_id="status-thread", lease_token=uuid4(),
    )

    app = FastAPI()
    app.include_router(chat.router, prefix="/api")
    path = f"/api/chat-runs/{request_id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(path)).status_code == 401

        owned = await client.get(path, headers=headers_by_user["alice"])
        assert owned.status_code == 200
        assert owned.headers["Cache-Control"] == "no-store"
        metadata = owned.json()
        assert set(metadata) == {"request_id", "kind", "thread_id", "status", "created_at", "updated_at"}
        assert metadata["request_id"] == str(request_id)
        assert metadata["kind"] == "resume"
        assert metadata["thread_id"] == "status-thread"
        assert metadata["status"] == "claimed"
        for field in ("created_at", "updated_at"):
            assert datetime.fromisoformat(metadata[field]).utcoffset() == timedelta(0)

        hidden = await client.get(path, headers=headers_by_user["bob"])
        missing = await client.get(f"/api/chat-runs/{uuid4()}", headers=headers_by_user["bob"])
        assert hidden.status_code == missing.status_code == 404
        assert hidden.json() == missing.json()
        assert hidden.headers["Cache-Control"] == missing.headers["Cache-Control"] == "no-store"


@pytest_asyncio.fixture
async def chat_app(prompt_db, monkeypatch):
    loader_module = importlib.import_module("api_view.agent_loader")
    checkpointer = CompatibleAIOMySQLSaver(prompt_db.pool)
    await checkpointer.setup()
    monkeypatch.setattr(prompt_db, "_checkpointer", checkpointer)
    monkeypatch.setattr(loader_module, "mysql_storage", prompt_db)
    monkeypatch.setattr(auth, "mysql_storage", prompt_db)
    monkeypatch.setattr(chat, "mysql_storage", prompt_db)
    monkeypatch.setattr(chat, "write_debug_log", lambda *_, **__: None)
    monkeypatch.setenv("AGENT_PROMPT_RELEASES_ENABLED", "false")
    monkeypatch.setenv("AGENT_REQUEST_ROUTING_ENABLED", "false")
    token = str(uuid4())
    expires = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)
    await prompt_db.create_auth_session(auth.token_hash(token), "alice", expires)
    app = FastAPI()
    app.state.diagnostic_store = DiagnosticProbe()
    app.add_middleware(RequestDiagnosticsMiddleware)
    app.include_router(chat.router, prefix="/api")
    headers = {"Cookie": f"{auth.COOKIE_NAME}={token}", "X-Requested-With": "DeepAgent"}
    async with app.router.lifespan_context(app):
        yield app, headers


@pytest.mark.asyncio
async def test_chat_retry_while_preparing_then_recovers_saved_reply(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    guard_entered = asyncio.Event()
    release_guard = asyncio.Event()

    async def check_text(*args, **kwargs):
        guard_entered.set()
        await release_guard.wait()
        return "你好，有什么可以帮你？"

    guard = AsyncMock(side_effect=check_text)
    monkeypatch.setattr(chat, "get_input_guard", lambda: SimpleNamespace(check_text=guard))
    request_id = str(uuid4())
    payload = {"message": "你好", "request_id": request_id}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(client.post("/api/chat/stream", json=payload))
            try:
                await asyncio.wait_for(guard_entered.wait(), 3)
                duplicate = await asyncio.wait_for(client.post("/api/chat/stream", json=payload), 3)
                assert duplicate.status_code == 200
                assert duplicate.json()["status"] == "claimed"
                assert duplicate.headers["Location"] == f"/api/chat-runs/{request_id}"
            finally:
                release_guard.set()
        assert "event-stream" in first.result().headers["Content-Type"]
        state = (await client.get(duplicate.headers["Location"])).json()
        assert state["status"] == "success"
        history = await prompt_db.get_display_messages(state["thread_id"])
        assert [message["role"] for message in history] == ["user", "assistant"]
        assert history[-1]["content"] == "你好，有什么可以帮你？"
        assert (await client.post("/api/chat/stream", json={**payload, "message": "库存"})).status_code == 409
    guard.assert_awaited_once()


@pytest.mark.asyncio
async def test_disconnected_approval_only_executes_once(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    decision = make_evidence()
    await prompt_db.register_thread(decision.thread_id, "alice")
    repository = DecisionRepository(prompt_db)
    await repository.insert(decision)
    executed = []
    tool_started = asyncio.Event()
    release_tool = asyncio.Event()

    @tool
    async def order_create(decision_id: str) -> str:
        """Record the approved call at the external ERP boundary."""
        executed.append(decision_id)
        tool_started.set()
        await release_tool.wait()
        return "采购单已创建"

    model = Model(responses=[AIMessage(content="", tool_calls=[{
        "name": "order_create", "args": {"decision_id": decision.decision_id}, "id": "order-test",
    }]), AIMessage(content="已完成。")])
    graph = create_agent(
        model, tools=[order_create], checkpointer=prompt_db.checkpointer,
        middleware=[HumanInTheLoopMiddleware(interrupt_on={"order_create": True})],
    )
    monkeypatch.setattr(chat.agent_loader, "get_agent_for_user", AsyncMock(return_value=graph))
    guard = SimpleNamespace(check_text=AsyncMock(return_value=None), check_resume=AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "get_input_guard", lambda: guard)

    send_id, resume_id = str(uuid4()), str(uuid4())
    path = f"/api/chat/{decision.thread_id}/resume"
    payload = {"request_id": resume_id, "resume": {"decisions": [{"type": "approve"}]}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        initial = await client.post("/api/chat/stream", json={
            "message": "创建采购单", "thread_id": decision.thread_id, "request_id": send_id,
        })
        assert any(json.loads(line[6:])["type"] == "interrupt" for line in initial.text.splitlines() if line.startswith("data: "))
        assert (await client.get(f"/api/chat-runs/{send_id}")).json()["status"] == "interrupted"
        assert executed == []

        try:
            diagnostic_id = await disconnect_after_first_event(app, headers, path, payload, spec_version="2.3")
            await asyncio.wait_for(tool_started.wait(), 5)
            assert diagnostic_id not in app.state.diagnostic_store.summaries
            duplicate = await client.post(path, json=payload)
            assert duplicate.status_code == 200
            assert duplicate.json()["status"] == "running"
            assert duplicate.headers["Location"] == f"/api/chat-runs/{resume_id}"
            cancel = await client.post(f"{duplicate.headers['Location']}/cancel")
            assert cancel.status_code == 409
            assert cancel.json()["detail"]["code"] == "chat_resume_in_progress"
        finally:
            release_tool.set()

        diagnostic = await app.state.diagnostic_store.wait_for(diagnostic_id)
        assert diagnostic["outcome"] == "success"
        completed = await client.get(duplicate.headers["Location"])
        assert completed.json()["status"] == "success"
        assert executed == [decision.decision_id]
        events = await repository.events_for_owner(decision.decision_id, "alice")
        assert [event["event_type"] for event in events].count("APPROVED") == 1

        await prompt_db.delete_session(decision.thread_id)
        after_deletion = await client.post(path, json=payload)
        assert after_deletion.json()["thread_id"] is None
        assert after_deletion.json()["status"] == "success"
    guard.check_resume.assert_awaited_once()


@pytest.mark.asyncio
async def test_preflight_rejection_records_failure_without_creating_session(chat_app, monkeypatch):
    app, headers = chat_app
    guard = AsyncMock(side_effect=InputSafetyError("input_blocked", "拒绝", 403))
    monkeypatch.setattr(chat, "get_input_guard", lambda: SimpleNamespace(check_text=guard))
    request_id = str(uuid4())
    payload = {"message": "测试护栏", "request_id": request_id}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        blocked = await client.post("/api/chat/stream", json=payload)
        assert blocked.status_code == 403
        duplicate = await client.post("/api/chat/stream", json=payload)
        assert duplicate.json()["status"] == "failure"
        assert duplicate.json()["thread_id"] is None
    guard.assert_awaited_once()


@pytest.mark.asyncio
async def test_disconnected_chat_saves_reply_and_finalizes_diagnostic(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    guard = AsyncMock(return_value=None)
    monkeypatch.setattr(chat, "get_input_guard", lambda: SimpleNamespace(check_text=guard))
    preparation_started = asyncio.Event()
    release_preparation = asyncio.Event()
    graph = create_agent(Model(responses=[AIMessage(content="断线后完成的回复")]), checkpointer=prompt_db.checkpointer)

    async def prepare(*args, **kwargs):
        preparation_started.set()
        await release_preparation.wait()
        return graph

    monkeypatch.setattr(chat.agent_loader, "get_agent_for_user", prepare)
    request_id = str(uuid4())
    path = f"/api/chat-runs/{request_id}"
    payload = {"message": "查询库存", "request_id": request_id}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        try:
            diagnostic_id = await disconnect_after_first_event(app, headers, "/api/chat/stream", payload)
            await asyncio.wait_for(preparation_started.wait(), 5)
            assert (await client.get(path)).json()["status"] == "running"
            assert diagnostic_id not in app.state.diagnostic_store.summaries
        finally:
            release_preparation.set()
        diagnostic = await app.state.diagnostic_store.wait_for(diagnostic_id)
        assert diagnostic["outcome"] == "success"
        assert diagnostic["firstAnswerSeconds"] is not None
        result = (await client.get(path)).json()

    assert result["status"] == "success"
    assert diagnostic["threadId"] == result["thread_id"]
    history = await prompt_db.get_display_messages(result["thread_id"])
    assert [message["role"] for message in history] == ["user", "assistant"]
    assert history[-1]["content"] == "断线后完成的回复"
    guard.assert_awaited_once()


@pytest.mark.asyncio
async def test_owner_can_explicitly_stop_a_live_chat_after_disconnect(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    monkeypatch.setenv("AGENT_PROMPT_RELEASES_ENABLED", "true")
    await PromptRepository(prompt_db).initialize("alice")
    guard = SimpleNamespace(check_text=AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "get_input_guard", lambda: guard)
    generating = asyncio.Event()
    cancelled = asyncio.Event()

    async def model_stream(**kwargs):
        yield {"type": "messages", "data": (AIMessage(content="已生成的内容"), {})}
        generating.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(chat.agent_loader, "get_agent_for_user", AsyncMock(
        return_value=SimpleNamespace(astream=model_stream),
    ))
    async with prompt_db.cursor() as cur:
        await cur.execute("INSERT INTO app_users VALUES ('bob','test',UTC_TIMESTAMP(6))")
    bob_token = str(uuid4())
    expires = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)
    await prompt_db.create_auth_session(auth.token_hash(bob_token), "bob", expires)

    request_id = str(uuid4())
    status_path = f"/api/chat-runs/{request_id}"
    payload = {"message": "查询库存", "request_id": request_id}
    diagnostic_id = await disconnect_after_first_event(app, headers, "/api/chat/stream", payload)
    await asyncio.wait_for(generating.wait(), 5)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        foreign = await client.post(f"{status_path}/cancel", headers={"Cookie": f"{auth.COOKIE_NAME}={bob_token}"})
        assert foreign.status_code == 404
        assert (await client.get(status_path)).json()["status"] == "running"
        assert not cancelled.is_set()

        stop = await client.post(f"{status_path}/cancel")
        assert stop.status_code == 202
        assert stop.headers["Location"] == status_path
        assert (await app.state.diagnostic_store.wait_for(diagnostic_id))["outcome"] == "cancelled"
        assert cancelled.is_set()
        state = (await client.get(status_path)).json()
        assert state["status"] == "cancelled"
        history = await prompt_db.get_display_messages(state["thread_id"])
        assert history[-1]["content"] == "已生成的内容"
        # A stopped generation must release the same session for a subsequent request.
        await PromptRepository(prompt_db).admit(state["thread_id"], "alice", "sandbox")
        assert (await client.post(f"{status_path}/cancel")).json() == state


@pytest.mark.asyncio
async def test_partial_reply_that_cannot_be_saved_reports_failure(chat_app, prompt_db, monkeypatch):
    app, headers = chat_app
    await prompt_db.register_thread("partial-thread", "alice")

    async def model_stream(**kwargs):
        yield {"type": "messages", "data": (AIMessage(content="部分结果"), {})}
        raise chat.AgentIdleTimeout("response stalled")

    guard = SimpleNamespace(check_text=AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "get_input_guard", lambda: guard)
    monkeypatch.setattr(chat.agent_loader, "get_agent_for_user", AsyncMock(
        return_value=SimpleNamespace(astream=model_stream),
    ))
    monkeypatch.setattr(prompt_db, "save_display_messages", AsyncMock(side_effect=OSError("storage unavailable")))

    request_id = str(uuid4())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        streamed = await client.post("/api/chat/stream", json={
            "message": "查询库存", "thread_id": "partial-thread", "request_id": request_id,
        })
        events = [json.loads(line[6:]) for line in streamed.text.splitlines() if line.startswith("data: ")]
        assert events[-1]["type"] == "error"
        state = (await client.get(f"/api/chat-runs/{request_id}")).json()
        assert state["status"] == "failure"


@pytest.mark.asyncio
async def test_recovery_service_honors_a_persisted_terminal_status():
    recovery = ChatRecovery(None, None, None, None, None, None)
    claim = SimpleNamespace(result_status="success", run=SimpleNamespace(kind="chat"))

    assert await recovery._recover_started_chat(claim, SimpleNamespace()) == "success"

@pytest.mark.asyncio
async def test_recovery_shutdown_is_bounded_when_task_ignores_first_cancel(monkeypatch):
    monkeypatch.setattr(chat_execution_module, "RECOVERY_STOP_TIMEOUT_SECONDS", 0.05)
    entered, cancelled, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def recover(app, execution):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await asyncio.sleep(0.5)
            finished.set()

    started = time.monotonic()
    async with chat_execution_lifespan(FastAPI(), recover):
        await asyncio.wait_for(entered.wait(), 1)
    assert time.monotonic() - started < 0.3
    assert cancelled.is_set()
    await asyncio.wait_for(finished.wait(), 1)


@pytest.mark.asyncio
async def test_slow_subscriber_gets_error_while_background_completes():
    async def burst():
        for _ in range(MAX_BUFFERED_EVENTS + 1):
            yield 'data: {"type":"token"}\n\n'

    finished = asyncio.Event()

    async def finalize(cancelled):
        assert not cancelled
        finished.set()

    execution = ChatExecution()
    events = execution.start("alice", uuid4(), burst(), finalize=finalize)
    try:
        await asyncio.wait_for(finished.wait(), 2)
        (error,) = [json.loads(event[6:]) async for event in events]
        assert error["type"] == "error"
        assert error["code"] == "chat_stream_overflow"
    finally:
        await execution.close()


@pytest.mark.asyncio
async def test_background_failure_is_delivered_even_if_finalization_raises():
    async def failing_stream():
        yield 'data: {"type":"progress"}\n\n'
        raise RuntimeError("execution failed")

    async def finalize(cancelled):
        raise RuntimeError("finalization failed")

    execution = ChatExecution()
    events = execution.start("alice", uuid4(), failing_stream(), finalize=finalize)
    try:
        async with asyncio.timeout(2):
            types = [json.loads(event[6:])["type"] async for event in events]
        assert types == ["progress", "error"]
    finally:
        await execution.close()
