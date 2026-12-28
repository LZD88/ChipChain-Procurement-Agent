import os
import re
import secrets
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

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
from isolated_erp import isolated_erp


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("CHIP_QUOTE_ERP_JAR"), reason="requires the paired ERP jar and isolated MySQL")
async def test_standard_quote_uses_one_candidate_request_and_replays_its_decision(prompt_db, monkeypatch):
    jar = Path(os.environ["CHIP_QUOTE_ERP_JAR"]).resolve(strict=True)
    await prompt_db.register_thread("quote-erp", "alice")
    async with isolated_erp(jar, prompt_db.settings) as instance:
        requests = []

        async def record_business_request(request):
            if request.method == "GET":
                requests.append(request.url.path)

        async with AuthenticatedERPClient(
            base_url=instance.url, trust_env=False, timeout=10,
            username="procurement_agent", password=instance.password,
            event_hooks={"request": [record_business_request]},
        ) as erp:
            async with instance.db.cursor() as cursor:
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
