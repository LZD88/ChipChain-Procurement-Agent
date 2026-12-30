import inspect

import pytest

from agent.invocation_context import InvocationContextError, verify_invocation
from fastmcp import Client, FastMCP
from langchain_mcp_adapters.tools import load_mcp_tools
from agent.tools.scoped_mcp import wrap_signed_mcp_tool
from mcp_server.decision_db import DecisionDBSettings
from mcp_server.tools import inventory_tools, order_tools, parts_tools, procurement_tools, suppliers_tools


def test_unsigned_action_context_is_rejected_but_read_modules_do_not_require_it():
    with pytest.raises(InvocationContextError, match="required"):
        verify_invocation(None, audience="procurement_compare", secret=b"x" * 32)

    for module in (suppliers_tools, parts_tools, inventory_tools):
        assert "verify_invocation" not in inspect.getsource(module)
    assert "verify_invocation" in inspect.getsource(procurement_tools)
    assert "verify_invocation" in inspect.getsource(order_tools)


@pytest.mark.asyncio
async def test_model_cannot_supply_an_identity_for_comparison_or_order_writes():
    server = FastMCP("business-actions")
    order_tools.register_order_tools(server)
    procurement_tools.register_procurement_tools(server)
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await load_mcp_tools(client.session)}
        for name in ("procurement_compare", "order_create", "order_update"):
            public = wrap_signed_mcp_tool(tools[name]).tool_call_schema.model_json_schema()
            assert "invocation_envelope" not in public["properties"]


def test_decision_database_defaults_to_dedicated_account(monkeypatch):
    for key in ("DECISION_DB_USER", "DECISION_DB_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    settings = DecisionDBSettings.from_env()
    assert settings.user == "chipchain_mcp"
    assert settings.user != "root"
