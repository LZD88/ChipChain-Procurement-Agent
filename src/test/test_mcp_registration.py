import pytest

from mcp_server.server_main import mcp


EXPECTED_TOOLS = {
    "inventory_query",
    "inventory_replenishment",
    "inventory_warning",
    "order_create",
    "order_search_details",
    "order_update",
    "part_by_supplier",
    "part_query",
    "part_search",
    "procurement_compare",
    "supplier_get",
    "supplier_query",
}


@pytest.mark.asyncio
async def test_mcp_server_registers_expected_tools():
    tools = await mcp.list_tools()

    assert {tool.name for tool in tools} == EXPECTED_TOOLS