import asyncio
import os
import re
import secrets
import socket
import subprocess
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastmcp import Client, FastMCP
from langchain_mcp_adapters.tools import load_mcp_tools

from agent.decision_replay import replay_policy
from agent.decision_repository import DecisionRepository
from agent.invocation_context import NonceReplayGuard
from agent.policies.registry import get_replay_policy
from agent.request_routing import StandardQuote
from agent.standard_quote import execute_standard_quote
from agent.tools.scoped_mcp import wrap_signed_mcp_tool
from mcp_server.http_base import AuthenticatedERPClient
from mcp_server.tools.procurement_tools import register_procurement_tools
from test_prompt_repository_mysql import prompt_db


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("CHIP_QUOTE_ERP_JAR"), reason="requires the paired ERP jar and isolated MySQL")
async def test_standard_quote_uses_one_candidate_request_and_replays_its_decision(prompt_db, monkeypatch, tmp_path):
    jar = Path(os.environ["CHIP_QUOTE_ERP_JAR"]).resolve(strict=True)
    settings = prompt_db.settings
    assert settings.host == "127.0.0.1"
    async with prompt_db.cursor() as cursor:
        await cursor.execute("SELECT DATABASE() AS name")
        database = (await cursor.fetchone())["name"]
    assert re.fullmatch("prompt_test_[a-f0-9]{12}", database)
    await prompt_db.register_thread("quote-erp", "alice")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    password = secrets.token_urlsafe(24)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CHIP_", "SPRING_", "SERVER_", "MANAGEMENT_", "OTEL_"))}
    env.update(
        CHIP_DB_URL=f"jdbc:mysql://127.0.0.1:{settings.port}/{database}?useSSL=false&allowPublicKeyRetrieval=true",
        CHIP_DB_USER=settings.user,
        CHIP_DB_PASSWORD=settings.password,
        CHIP_SEED_DATA="false",
        CHIP_BOOTSTRAP_PASSWORD=password,
        CHIP_AGENT_PASSWORD=password,
        CHIP_JWT_SECRET=secrets.token_hex(32),
        CHIP_REDIS_HOST="127.0.0.1",
        CHIP_REDIS_PORT="1",
        CHIP_RABBITMQ_HOST="127.0.0.1",
        CHIP_RABBITMQ_PORT="1",
        SERVER_ADDRESS="127.0.0.1",
        SERVER_PORT=str(port),
    )
    with (tmp_path / "erp.log").open("wb") as log:
        process = subprocess.Popen(
            [os.getenv("JAVA_BIN", "java"), "-jar", str(jar),
             "--management.health.redis.enabled=false", "--management.health.rabbit.enabled=false"],
            env=env, cwd=tmp_path, stdout=log, stderr=log,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            requests = []

            async def record_business_request(request):
                if request.method == "GET":
                    requests.append(request.url.path)

            async with AuthenticatedERPClient(
                base_url=f"http://127.0.0.1:{port}/api", trust_env=False, timeout=10,
                username="procurement_agent", password=password,
                event_hooks={"request": [record_business_request]},
            ) as erp:
                async with httpx.AsyncClient(base_url=erp.base_url, trust_env=False, timeout=2) as probe, asyncio.timeout(65):
                    while True:
                        assert process.poll() is None, "ERP exited during startup"
                        try:
                            login = await probe.post("/auth/login", json={"username": "procurement_agent", "password": password})
                            if login.is_success and (login.json().get("data") or {}).get("token"):
                                break
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(0.5)

                async with prompt_db.cursor() as cursor:
                    await cursor.execute("INSERT INTO supplier(id,supplier_code,name,credit_rating) VALUES(1,'S-1','Test supplier','A')")
                    await cursor.execute("""
                        INSERT INTO part(id,part_code,name,purchase_price,supplier_id,lead_time_days)
                        VALUES (1,'P-1','Test chip',1,1,3),(2,'P-2','Test chip',2,1,4)
                        """)
                    await cursor.execute("INSERT INTO inventory(part_id,current_quantity,create_time) VALUES(1,120,'2025-01-01')")
                    await cursor.execute("""
                        INSERT INTO part(part_code,name,purchase_price)
                        WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 1000)
                        SELECT CONCAT('BULK-',n),'Bulk fixture',1 FROM seq
                        """)
                    await cursor.execute("""
                        INSERT INTO inventory(part_id,current_quantity,create_time)
                        SELECT id,1,'2025-02-01' FROM part WHERE name='Bulk fixture'
                        """)

                old_page = (await erp.get("/inventory/page", params={"current": 1, "size": 1000})).json()["data"]
                assert len(old_page["records"]) == 1000
                assert all(record["partId"] != 1 for record in old_page["records"])
                requests.clear()
                monkeypatch.setenv("MCP_INVOCATION_SIGNING_SECRET", secrets.token_hex(32))

                @asynccontextmanager
                async def lifespan(_server):
                    yield {"http_client": erp, "decision_storage": prompt_db,
                           "invocation_replay_guard": NonceReplayGuard()}

                server = FastMCP("quote-test", lifespan=lifespan)
                register_procurement_tools(server)
                config = {"configurable": {"thread_id": "quote-erp", "user_id": "alice"}}
                async with Client(server) as client:
                    raw_tool, = await load_mcp_tools(client.session)
                    tool = wrap_signed_mcp_tool(raw_tool)
                    answer = await execute_standard_quote(tool, StandardQuote("Test chip", 10, Decimal("30"), 7), config)
                    assert requests == ["/api/procurement/quote-candidates"]
                    decision_number = re.search(r"`(DEC-[A-Za-z0-9_-]+)`", answer)
                    assert decision_number is not None
                    decision_id = decision_number.group(1)
                    evidence = await DecisionRepository(prompt_db).get_for_owner(decision_id, "alice")
                    assert evidence is not None
                    assert evidence["result"]["recommendedPartId"] == 1
                    assert evidence["source"]["inventories"]["1"]["currentQuantity"] == 120
                    assert not next(row for row in evidence["result"]["candidates"] if row["partId"] == 2)["eligible"]
                    replay = replay_policy(get_replay_policy(evidence["policy_version"]).evaluator, evidence)
                    assert replay["recommendedPartId"] == 1
                    assert replay["candidates"] == evidence["result"]["candidates"]

                    with pytest.raises(RuntimeError, match="更精确"):
                        await execute_standard_quote(tool, StandardQuote("Bulk fixture", 10, Decimal("30"), 7), config)
                    assert requests == ["/api/procurement/quote-candidates"] * 2
                async with prompt_db.cursor() as cursor:
                    await cursor.execute("SELECT COUNT(*) AS total FROM procurement_decisions")
                    assert (await cursor.fetchone())["total"] == 1
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)
