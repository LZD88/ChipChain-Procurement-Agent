"""Cut only test-owned connections after ERP commit, before the caller records the result."""
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from agent.decision_repository import DecisionRepository
from api_view import chat_erp_recovery as recovery
from api_view.chat_approval import record_hitl_approval_requests, record_hitl_resume_events
from isolated_chat import QUESTION, agent_env, isolated_chat
from mcp_server.http_base import AuthenticatedERPClient
from mcp_server.tools.order_tools import _deterministic_order_number

pytestmark = [
    pytest.mark.asyncio(loop_scope="module"),
    pytest.mark.skipif(not os.getenv("CHIP_QUOTE_ERP_JAR"), reason="requires isolated MySQL and ERP jar"),
]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def services():
    async with isolated_chat(Path(os.environ["CHIP_QUOTE_ERP_JAR"])) as stack:
        yield stack


async def approved_quote(url, repository, owner):
    async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=35,
                                headers={"X-Requested-With": "DeepAgent"}) as client:
        response = await client.post("/api/auth/register", json={
            "username": owner, "password": secrets.token_urlsafe(24),
        })
        response.raise_for_status()
        reply = await client.post("/api/chat/stream", json={"message": QUESTION, "request_id": str(uuid4())})
        reply.raise_for_status()
        events = [json.loads(line[5:]) for line in reply.text.splitlines() if line.startswith("data:")]
        assert events[-1]["type"] == "done" and not events[-1].get("partial")
        thread = events[-1]["thread_id"]
        decision = re.search(r"\bDEC-[A-Za-z0-9_-]+", events[-1]["content"]).group()
    await record_hitl_approval_requests(repository, thread_id=thread, user_id=owner,
                                        action_requests=[{"name": "order_create", "args": {"decision_id": decision}}])
    await record_hitl_resume_events(repository, thread_id=thread, user_id=owner, decisions=[{"type": "approve"}])
    return thread, decision


@asynccontextmanager
async def database_link(port):
    """Disposable TCP relay for one worker. Never stop the MySQL service or other clients."""
    writers = set()
    tasks = set()

    async def copy(reader, writer):
        while block := await reader.read(65536):
            writer.write(block)
            await writer.drain()

    async def relay(reader, writer):
        tasks.add(asyncio.current_task())
        writers.add(writer)
        try:
            upstream, backend = await asyncio.open_connection("127.0.0.1", port)
            writers.add(backend)
            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(copy(reader, backend))
                    group.create_task(copy(upstream, writer))
            except* (ConnectionError, OSError):
                pass
        finally:
            writer.close()
            tasks.discard(asyncio.current_task())

    server = await asyncio.start_server(relay, "127.0.0.1", 0)

    def disconnect():
        server.close()
        for writer in writers:
            writer.close()

    try:
        yield server.sockets[0].getsockname()[1], disconnect
    finally:
        disconnect()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.wait_closed()


@asynccontextmanager
async def delayed_response(erp, order_number, trace, *, drop):
    """Forward one authenticated order. Hold the real response until the test injects a fault."""
    committed = asyncio.get_running_loop().create_future()
    deliver = asyncio.Event()
    done = asyncio.Event()
    token = secrets.token_hex(24)

    async def accept(reader, writer):
        try:
            async with asyncio.timeout(20):
                head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
                headers = {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in head[1:] if line)}
                if (head[0] != "POST /orders/create HTTP/1.1" or headers.get("x-drill") != token
                        or headers.get("x-trace-id") != trace or committed.done()):
                    return
                server.close()
                payload = json.loads(await reader.readexactly(int(headers["content-length"])))
                assert payload["orderNumber"] == order_number
                key = headers["idempotency-key"]
                async with AuthenticatedERPClient(base_url=erp.url, username="procurement_agent",
                                                  password=erp.password, trust_env=False, timeout=8) as client:
                    response = await client.post("/orders/create", json=payload, headers={
                        "Idempotency-Key": key, "X-Trace-Id": trace, "X-Request-Id": headers["x-request-id"],
                    })
                    assert response.status_code == 200 and response.json()["code"] == 200
                    assert response.json()["data"]["orderNumber"] == order_number
                    committed.set_result((response.json()["data"]["id"], key))
                    if drop:
                        return
                    await deliver.wait()
                    body = response.content
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                                 + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
                    await writer.drain()
        except Exception as exc:
            if not committed.done():
                committed.set_exception(exc)
        finally:
            writer.close()
            done.set()

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], token, committed, deliver
    finally:
        server.close()
        if committed.done() and not committed.cancelled():
            deliver.set()
            await asyncio.wait_for(done.wait(), 4)
        await server.wait_closed()


async def inject(fault, db, erp, owner, decision, trace):
    number = _deterministic_order_number(decision)
    async with database_link(db.settings.port) as (port, cut), delayed_response(
        erp, number, trace, drop=fault == "lost_response",
    ) as pending:
        http_port, token, committed, deliver = pending
        env = dict(agent_env(db.settings), MYSQL_PORT=str(port), CHIP_DRILL_TOKEN=token)
        worker = await asyncio.create_subprocess_exec(
            sys.executable, str(Path(__file__).with_name("isolated_dispatch.py")),
            owner, decision, trace, str(http_port), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            order_id, key = await asyncio.wait_for(asyncio.shield(committed), 25)
            if fault == "process_exit":
                worker.kill()
                assert await asyncio.wait_for(worker.wait(), 8) != 0
            elif fault == "database_disconnect":
                cut()
                deliver.set()
                assert await asyncio.wait_for(worker.wait(), 10) == 30
            else:
                # End the relay's HTTP connection with no response bytes after the ERP commit.
                assert await asyncio.wait_for(worker.wait(), 12) == 31
        finally:
            if worker.returncode is None:
                with suppress(ProcessLookupError):
                    worker.kill()
                await worker.wait()
    return order_id, key


@pytest.mark.parametrize("fault", ["lost_response", "database_disconnect", "process_exit"])
async def test_commit_survives_lost_acknowledgement(services, monkeypatch, fault):
    url, db, erp, counts = services
    owner = "drill_" + uuid4().hex[:8]
    trace = str(uuid4())
    repo = DecisionRepository(db)
    thread, decision = await approved_quote(url, repo, owner)
    order_id, key = await inject(fault, db, erp, owner, decision, trace)
    claim = await repo.get_claim(decision, owner)
    expected = "RECONCILIATION_REQUIRED" if fault == "lost_response" else "CLAIMED"
    assert claim["claim_state"] == expected and claim["idempotency_key"] == key

    monkeypatch.setattr(recovery, "JAVA_API_BASE_URL", erp.url)
    monkeypatch.setattr(recovery, "JAVA_API_USERNAME", "procurement_agent")
    monkeypatch.setattr(recovery, "JAVA_API_PASSWORD", erp.password)
    for _ in range(2):
        result = await recovery.recover_erp_outcome(db, user_id=owner, thread_id=thread, diagnostic_id=trace)
        assert result.status == "success" and result.order_id == order_id and result.decision_id == decision
    events = await repo.events_for_owner(decision, owner)
    for kind in ("APPROVED", "ERP_DISPATCHED", "SUCCEEDED"):
        assert sum(row["event_type"] == kind for row in events) == 1
    resolved = await repo.get_claim(decision, owner)
    assert resolved["claim_state"] == "SUCCEEDED" and resolved["order_id"] == order_id
    assert not any(row["event_type"] == "RECONCILIATION_RETRY_DISPATCHED" for row in events)
    async with erp.db.cursor() as cursor:
        await cursor.execute("SELECT id,status FROM purchase_order WHERE order_number=%s", (result.order_number,))
        assert list(await cursor.fetchall()) == [{"id": order_id, "status": 1}]
        await cursor.execute("SELECT status,resource_id FROM api_idempotency WHERE idempotency_key=%s", (key,))
        assert list(await cursor.fetchall()) == [{"status": "COMPLETED", "resource_id": order_id}]
        await cursor.execute("SELECT part_id,quantity FROM order_detail WHERE order_id=%s", (order_id,))
        assert list(await cursor.fetchall()) == [{"part_id": 1, "quantity": 10}]
        await cursor.execute("""
            SELECT COUNT(*) AS events, COUNT(o.event_id) AS outbox
            FROM business_event e LEFT JOIN outbox_event o ON e.event_id=o.event_id
            WHERE e.order_id=%s AND e.event_type='PURCHASE_ORDER_CREATED'
        """, (order_id,))
        assert await cursor.fetchone() == {"events": 1, "outbox": 1}
        await cursor.execute("SELECT current_quantity FROM inventory WHERE part_id=1")
        assert (await cursor.fetchone())["current_quantity"] == 120
    assert counts["unexpected"] == 0
