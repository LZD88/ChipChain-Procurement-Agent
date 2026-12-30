"""Opt-in crash recovery against an isolated native ERP and MySQL instance."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agent.chat_runs import ChatRunRepository
from agent.decision_repository import DecisionRepository
from agent.mysql_storage import mysql_storage
from agent.policies.procurement import compare_candidates
from api_view import auth
from api_view.api import chat, history
from api_view.request_diagnostics import RequestDiagnosticsMiddleware
from mcp_server.http_base import AuthenticatedERPClient
from mcp_server.tools.order_tools import (
    _deterministic_order_number,
    authorize_order_from_evidence,
    dispatch_claimed_order,
)
from mcp_server.tools.procurement_tools import build_durable_evidence
from test_procurement_compare import INVENTORIES, PARTS, SUPPLIERS
from test_prompt_execution import Model
from test_prompt_repository_mysql import prompt_db


PROJECT = Path(__file__).resolve().parents[2]
ERP_PROJECT = PROJECT.parent / "ChipSupply-Teaching-Platform"
THREAD_ID = "restart-approval"
USER_ID = "alice"


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@asynccontextmanager
async def isolated_process(command, env, cwd):
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            command, env=env, cwd=cwd, stdout=log, stderr=log,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            await asyncio.to_thread(process.wait, 10)


async def wait_for_http(client, process, path, expected, *, timeout):
    async with asyncio.timeout(timeout):
        while process.poll() is None:
            try:
                if (await client.get(path)).status_code == expected:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
    raise AssertionError(f"Isolated process exited before serving {path}")


@asynccontextmanager
async def isolated_erp(storage):
    assert not (PROJECT / ".env").exists(), "Run crash acceptance in an isolated checkout"
    assert storage.settings.host == "127.0.0.1"
    jar = ERP_PROJECT / "target/ChipSupplyProcurementPlatform-1.0.0.jar"
    assert jar.is_file(), "Build the isolated ERP jar first"
    schema = (ERP_PROJECT / "src/main/resources/db/schema.sql").read_text(encoding="utf-8")
    async with storage.cursor() as cur:
        await cur.execute("SELECT DATABASE() AS name")
        database = (await cur.fetchone())["name"]
        assert re.fullmatch(r"prompt_test_[a-f0-9]{12}", database)
        for ddl in re.findall(r"CREATE TABLE IF NOT EXISTS .*?;", schema, re.S):
            await cur.execute(ddl)
        await cur.executemany(
            "INSERT INTO supplier(id,supplier_code,name,credit_rating,status) VALUES (%s,%s,%s,%s,1)",
            [(row["id"], f"QA-S-{row['id']}", row["name"], row["creditRating"]) for row in SUPPLIERS.values()],
        )
        await cur.executemany(
            "INSERT INTO part(id,part_code,name,purchase_price,supplier_id,min_order_quantity,lead_time_days) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            [tuple(row[key] for key in ("id", "partCode", "name", "purchasePrice", "supplierId",
                                       "minOrderQuantity", "leadTimeDays")) for row in PARTS],
        )
        await cur.executemany(
            "INSERT INTO inventory(part_id,current_quantity,safety_stock) VALUES (%s,%s,%s)",
            [(row["partId"], row["currentQuantity"], row["safetyStock"]) for row in INVENTORIES.values()],
        )

    port = free_port()
    settings = storage.settings
    password = secrets.token_urlsafe(24)
    # Child processes get only the settings needed by their disposable services.
    process_env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}
    }
    erp_env = dict(
        process_env,
        CHIP_DB_URL=f"jdbc:mysql://127.0.0.1:{settings.port}/{database}?useSSL=false&allowPublicKeyRetrieval=true",
        CHIP_DB_USER=settings.user, CHIP_DB_PASSWORD=settings.password, CHIP_SEED_DATA="false",
        SERVER_ADDRESS="127.0.0.1", SERVER_PORT=str(port),
        CHIP_REDIS_HOST="127.0.0.1", CHIP_REDIS_PORT="1",
        CHIP_RABBITMQ_HOST="127.0.0.1", CHIP_RABBITMQ_PORT="1",
        CHIP_BOOTSTRAP_PASSWORD=password, CHIP_AGENT_PASSWORD=password, CHIP_JWT_SECRET=secrets.token_hex(32),
    )
    agent_env = dict(
        process_env,
        PYTHONPATH=str(PROJECT / "src"), PYTHONIOENCODING="utf-8", USER="qa-restart",
        MYSQL_HOST="127.0.0.1", MYSQL_PORT=str(settings.port), MYSQL_USER=settings.user,
        MYSQL_PASSWORD=settings.password, MYSQL_DATABASE=database, MYSQL_AUTO_CREATE_DATABASE="false",
        JAVA_API_BASE_URL=f"http://127.0.0.1:{port}/api", JAVA_API_USERNAME="procurement_agent", JAVA_API_PASSWORD=password,
        DEEPSEEK_API_KEY="isolated-test", DEEPSEEK_BASE_URL="http://127.0.0.1:1/v1",
        AGENT_PROMPT_RELEASES_ENABLED="false", AGENT_REQUEST_ROUTING_ENABLED="false",
    )
    java = os.getenv("JAVA_BIN", "D:/codex/jdks/jdk-21.0.13.0.2+1/bin/java.exe")
    command = [java, "-jar", str(jar), "--management.health.redis.enabled=false",
               "--management.health.rabbit.enabled=false"]
    async with isolated_process(command, erp_env, ERP_PROJECT) as process:
        async with httpx.AsyncClient(base_url=agent_env["JAVA_API_BASE_URL"], timeout=3, trust_env=False) as client:
            await wait_for_http(client, process, "/auth/me", 401, timeout=75)
        yield agent_env


class PausedAfterCreate(AuthenticatedERPClient):
    async def post(self, url, **kwargs):
        response = await super().post(url, **kwargs)
        if url == "/orders/create" and response.is_success and response.json().get("code") == 200:
            # ERP committed. Kill this process before the tool receives the response.
            await asyncio.Event().wait()
        return response


def serve_agent(port, *, restarting):
    import uvicorn

    @asynccontextmanager
    async def lifespan(app):
        await mysql_storage.initialize()
        async with PausedAfterCreate(
            base_url=os.environ["JAVA_API_BASE_URL"], username=os.environ["JAVA_API_USERNAME"],
            password=os.environ["JAVA_API_PASSWORD"], timeout=10, trust_env=False,
        ) as erp:
            try:
                install_fixture_graph(erp, restarting=restarting)
                yield
            finally:
                await mysql_storage.close()

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(RequestDiagnosticsMiddleware)
    app.include_router(chat.router, prefix="/api")
    app.include_router(history.router, prefix="/api")

    @app.get("/ready")
    async def ready():
        return {"ready": True}

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


def install_fixture_graph(erp, *, restarting):
    async def check_text(message, *, user_id):
        if restarting and message == "恢复开机前的只读请求":
            return "已继续处理原请求"

    async def check_resume(*args, **kwargs):
        assert not restarting, "Restart must not replay approval"

    chat.get_input_guard = lambda: SimpleNamespace(check_text=check_text, check_resume=check_resume)

    @tool
    async def order_create(decision_id: str, config: RunnableConfig) -> dict:
        """Create one approved ERP order, then pause at the committed boundary."""
        assert not restarting, "Restart must not dispatch another ERP write"
        trace_id = config["configurable"]["trace_id"]
        repository = DecisionRepository(mysql_storage)
        evidence = await repository.get_for_owner(decision_id, USER_ID)
        result = evidence["result"]
        candidate = next(row for row in result["candidates"] if row["partId"] == result["recommendedPartId"])
        detail = [{key: candidate[key] for key in ("partId", "quantity", "unitPrice")}]
        authorization = await authorize_order_from_evidence(
            repository, owner_user_id=USER_ID, decision_id=decision_id,
            policy_version=result["policyVersion"], order_detail=detail,
        )
        return await dispatch_claimed_order(
            repository, erp, owner_user_id=USER_ID, decision_id=decision_id, authorization=authorization,
            request_data={"orderNumber": _deterministic_order_number(decision_id), "orderDetail": detail}, trace_id=trace_id,
        )

    async def prepare(*args, **kwargs):
        assert not restarting, "Restart must use stored evidence for a started approval"
        evidence = await DecisionRepository(mysql_storage).list_for_owner(USER_ID, size=1)
        return create_agent(
            Model(responses=[AIMessage(content="", tool_calls=[{
                "name": "order_create", "args": {"decision_id": evidence[0]["decision_id"]}, "id": "qa-restart-order",
            }])]),
            tools=[order_create], middleware=[HumanInTheLoopMiddleware(interrupt_on={"order_create": True})],
            checkpointer=mysql_storage.checkpointer,
        )

    chat.agent_loader.get_agent_for_user = prepare


async def seed_approval(storage):
    await storage.register_thread(THREAD_ID, USER_ID)
    source = {"parts": PARTS, "suppliers": SUPPLIERS, "inventories": INVENTORIES}
    result = compare_candidates(
        part_name="六轴惯性传感器", quantity=500, budget=Decimal("9000"), max_lead_time_days=14, **source,
    )
    evidence, _ = build_durable_evidence(
        identity={"sub": USER_ID, "thread": THREAD_ID, "trace": str(uuid4())},
        request=result["request"], source=source, result=result, now=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    await DecisionRepository(storage).insert(evidence)
    return evidence.decision_id


async def find_orders(storage):
    async with storage.cursor() as cur:
        await cur.execute("SELECT id, order_number FROM purchase_order")
        return await cur.fetchall()


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("CHIP_PLATFORM_ACCEPTANCE") != "true" or (PROJECT / ".env").exists(),
                    reason="opt-in acceptance from an isolated checkout without .env")
async def test_restart_recovers_committed_erp_order_without_resending(prompt_db):
    async with isolated_erp(prompt_db) as env:
        decision_id = await seed_approval(prompt_db)
        token = str(uuid4())
        expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)
        await prompt_db.create_auth_session(auth.token_hash(token), USER_ID, expires_at)
        headers = {"Cookie": f"{auth.COOKIE_NAME}={token}", "X-Requested-With": "DeepAgent"}
        port = free_port()
        base_url = f"http://127.0.0.1:{port}"
        script = [sys.executable, str(Path(__file__).resolve()), str(port)]
        approval_id = str(uuid4())
        approval_path = f"/api/chat/{THREAD_ID}/resume"
        approval_request = {"request_id": approval_id, "resume": {"decisions": [{"type": "approve"}]}}

        async with isolated_process([*script, "initial"], env, PROJECT) as process:
            async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=15, trust_env=False) as browser:
                await wait_for_http(browser, process, "/ready", 200, timeout=30)
                initial = await browser.post("/api/chat/stream", json={
                    "thread_id": THREAD_ID, "request_id": str(uuid4()), "message": "核对供应商后申请采购",
                })
                assert initial.status_code == 200
                initial_events = [json.loads(line[6:]) for line in initial.text.splitlines() if line.startswith("data: ")]
                assert any(event.get("interrupt_type") == "hitl_approval" for event in initial_events), initial_events
                async with browser.stream("POST", approval_path, json=approval_request) as approval:
                    assert approval.status_code == 200
                    async with asyncio.timeout(15):
                        while not (orders := await find_orders(prompt_db)):
                            await asyncio.sleep(0.1)
                    assert len(orders) == 1
                    claim = await DecisionRepository(prompt_db).get_claim(decision_id, USER_ID)
                    assert claim["claim_state"] == "CLAIMED"
                    process.kill()
                    await asyncio.to_thread(process.wait, 10)

        repo = ChatRunRepository(prompt_db)
        preflight_id, active_id = uuid4(), uuid4()
        safe_payload = {"message": "恢复开机前的只读请求", "project_id": None}
        await repo.claim(USER_ID, preflight_id, "chat", safe_payload, lease_token=uuid4())
        await repo.claim(USER_ID, active_id, "chat", safe_payload, lease_token=uuid4())
        async with prompt_db.cursor() as cur:
            await cur.execute(
                "UPDATE chat_runs SET lease_expires_at = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND "
                "WHERE request_id IN (%s, %s)", (approval_id, str(preflight_id)),
            )

        async with isolated_process([*script, "restart"], env, PROJECT) as process:
            async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=10, trust_env=False) as browser:
                await wait_for_http(browser, process, "/ready", 200, timeout=30)
                state_path = f"/api/chat-runs/{approval_id}"
                preflight_path = f"/api/chat-runs/{preflight_id}"
                async with asyncio.timeout(25):
                    while True:
                        state = (await browser.get(state_path)).json()
                        preflight = (await browser.get(preflight_path)).json()
                        if state["status"] not in {"claimed", "running"} and preflight["status"] == "success":
                            break
                        await asyncio.sleep(0.1)
                duplicate = await browser.post(approval_path, json=approval_request)
                assert duplicate.status_code == 200 and duplicate.json() == state
                assert state["status"] in {"success", "partial"}
                messages = (await browser.get(f"/api/history/{THREAD_ID}/messages")).json()
                assert messages["interrupt_data"] is None
                assert any(orders[0]["order_number"] in message.get("content", "") for message in messages["messages"])
                resumed = (await browser.get(f"/api/history/{preflight['thread_id']}/messages")).json()
                assert resumed["messages"][-1]["content"] == "已继续处理原请求"
                assert (await browser.get(f"/api/chat-runs/{active_id}")).json()["status"] == "claimed"

        assert await find_orders(prompt_db) == orders
        repository = DecisionRepository(prompt_db)
        claim = await repository.get_claim(decision_id, USER_ID)
        assert claim["claim_state"] == "SUCCEEDED" and claim["order_id"] == orders[0]["id"]
        events = await repository.events_for_owner(decision_id, USER_ID)
        assert sum(event["event_type"] == "APPROVED" for event in events) == 1
        assert sum(event["event_type"] == "ERP_DISPATCHED" for event in events) == 1


if __name__ == "__main__":
    serve_agent(int(sys.argv[1]), restarting=sys.argv[2] == "restart")
