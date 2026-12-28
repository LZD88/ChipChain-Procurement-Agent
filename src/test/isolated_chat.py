"""Real HTTP Agent, signed MCP and ERP with an offline boundary for guard inference only."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import sys
import tempfile

from fastapi import FastAPI, HTTPException, Request
from fastmcp import FastMCP
import httpx
import uvicorn

from agent.mysql_storage import MySQLSettings
from isolated_erp import child, database, isolated_erp, loopback_port, process_env

SRC = Path(__file__).resolve().parents[1]
QUESTION = "标准比价：10片测试传感器，预算30元，7天内交付"


@asynccontextmanager
async def guard_boundary():
    """Answer only this fixture's exact guard prompt. Never serve model generation."""
    key = secrets.token_hex(24)
    counts = {"checks": 0, "unexpected": 0}

    # Production startup discovers a chart catalog even for quotes. Never call a remote chart service.
    catalog = FastMCP("unused-chart-catalog")

    @catalog.tool
    async def generate_bar_chart(data: list[dict]) -> str:
        """Chart metadata only. Any attempt to generate a chart fails the benchmark."""
        counts["unexpected"] += 1
        raise RuntimeError("Charts are outside the standard quote path")

    charts = catalog.http_app(path="/mcp", stateless_http=True, json_response=True)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=charts.lifespan)
    app.mount("/charts", charts)

    @app.post("/v1/chat/completions")
    async def guard(request: Request):
        body = await request.json()
        messages = body.get("messages") or []
        if (request.headers.get("Authorization") != f"Bearer {key}" or body.get("stream")
                or not messages or messages[-1].get("role") != "user"
                or messages[-1].get("content", "").strip() != QUESTION):
            counts["unexpected"] += 1
            raise HTTPException(400, "Only the benchmark input guard is supported")
        counts["checks"] += 1
        return {"id": "local-guard", "object": "chat.completion", "created": 0,
                "model": "offline-guard", "choices": [{
                    "index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ALLOW"},
                }]}

    port = loopback_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Guard boundary did not start")
                await asyncio.sleep(.05)
        yield f"http://127.0.0.1:{port}/v1", key, counts
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)


async def ready(process, url, expected):
    async with httpx.AsyncClient(trust_env=False, timeout=2) as client, asyncio.timeout(65):
        while True:
            if process.returncode is not None:
                raise RuntimeError("Isolated service exited during startup")
            try:
                response = await client.get(url)
                if response.status_code in expected:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(.25)


async def seed_erp(db):
    async with db.cursor(transaction=True) as cursor:
        await cursor.execute("INSERT INTO supplier(id,supplier_code,name,credit_rating,status) "
                             "VALUES(1,'S-1','Test supplier','A',1)")
        await cursor.execute("""
            INSERT INTO part(id,part_code,name,purchase_price,supplier_id,lead_time_days,min_order_quantity)
            VALUES (1,'P-1','测试传感器',1,1,3,1),(2,'P-2','测试传感器',2,1,4,1)
        """)
        await cursor.execute("INSERT INTO inventory(part_id,current_quantity,safety_stock) VALUES(1,120,200)")


def agent_env(settings):
    if not settings.password or settings.host != "127.0.0.1" or not settings.database.startswith("chip_isolated_"):
        raise ValueError("An isolated loopback schema with a MySQL password is required")
    return dict(process_env(), PYTHONPATH=str(SRC), MYSQL_HOST=settings.host, MYSQL_PORT=str(settings.port),
                MYSQL_USER=settings.user, MYSQL_PASSWORD=settings.password, MYSQL_DATABASE=settings.database,
                MYSQL_AUTO_CREATE_DATABASE="false", SANDBOX_PREWARM_TARGET="0", SANDBOX_PREWARM_REPLENISH="false",
                AGENT_BACKGROUND_PREPARE_ENABLED="false", AGENT_REQUEST_ROUTING_ENABLED="true",
                AGENT_REQUEST_ROUTER_LLM_ENABLED="false", AGENT_PROMPT_RELEASES_ENABLED="false",
                SANDBOX_DOMAIN="http://127.0.0.1:1", NEMO_GUARDRAILS_NO_USAGE_STATS="1",
                LLM_GATEWAY_ENABLED="false", LANGFUSE_ENABLED="false", NACOS_ENABLED="false",
                MCP_GATEWAY_ENABLED="false", OTEL_SDK_DISABLED="true")


@asynccontextmanager
async def isolated_chat(jar: Path):
    settings = MySQLSettings.from_env()
    async with database(settings) as db, isolated_erp(jar, settings) as erp, guard_boundary() as guard:
        await seed_erp(erp.db)
        guard_url, key, counts = guard
        opts = agent_env(db.settings)
        mcp_port = loopback_port()
        signer = secrets.token_hex(32)
        mcp_env = dict(opts, JAVA_API_BASE_URL=erp.url, JAVA_API_USERNAME="procurement_agent",
                       JAVA_API_PASSWORD=erp.password, MCP_PORT=str(mcp_port), MCP_INVOCATION_SIGNING_SECRET=signer,
                       DECISION_DB_USER=settings.user, DECISION_DB_PASSWORD=settings.password)
        async with child([sys.executable, "-m", "mcp_server.server_main"], mcp_env, name="MCP") as mcp:
            await ready(mcp, f"http://127.0.0.1:{mcp_port}/mcp", {400, 405, 406})
            port = loopback_port()
            url = f"http://127.0.0.1:{port}"
            with tempfile.TemporaryDirectory(prefix="chip-usage-") as outbox:
                web_env = dict(opts, DEEPSEEK_API_KEY=key, DEEPSEEK_BASE_URL=guard_url,
                               ERP_MCP_URL=f"http://127.0.0.1:{mcp_port}/mcp",
                               ANALYSIS_MCP_URL=guard_url.removesuffix("/v1") + "/charts/mcp",
                               MCP_INVOCATION_SIGNING_SECRET=signer, AGENT_USAGE_OUTBOX_DIR=outbox)
                command = [sys.executable, "-m", "uvicorn", "api_view.web_main:app",
                           "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"]
                async with child(command, web_env, name="Agent") as web:
                    await ready(web, url + "/health", {200})
                    yield url, db, erp, counts
