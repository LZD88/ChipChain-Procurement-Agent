"""Fixed procurement acceptance using signed MCP tools, real approvals and isolated MySQL + ERP."""
import importlib
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import Response
from fastmcp import Client, FastMCP
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_mcp_adapters.tools import load_mcp_tools
from langgraph.types import Command

from agent.business_value import business_value
from agent.decision_replay import replay_policy
from agent.decision_repository import DecisionRepository
from agent.invocation_context import NonceReplayGuard
from agent.middlewares.business_result import BusinessResultMiddleware, parse_business_result
from agent.mysql_storage import MySQLSettings, MySQLStorage
from agent.policies.registry import get_replay_policy
from agent.request_routing import route_request
from agent.standard_quote import execute_standard_quote
from agent.tools.scoped_mcp import wrap_signed_mcp_tool
from api_view import chat_erp_recovery
from api_view.api import history
from api_view.chat_approval import record_hitl_approval_requests, record_hitl_resume_events
from isolated_erp import database, isolated_erp
from mcp_server.http_base import AuthenticatedERPClient
from mcp_server.tools.order_tools import register_order_tools
from mcp_server.tools.procurement_tools import register_procurement_tools
from test_prompt_execution import Model

pytestmark = [
    pytest.mark.asyncio(loop_scope="module"),
    pytest.mark.skipif(not os.getenv("CHIP_QUOTE_ERP_JAR"), reason="requires paired ERP jar and loopback MySQL"),
]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def platform():
    settings = MySQLSettings.from_env()
    jar = Path(os.environ["CHIP_QUOTE_ERP_JAR"]).resolve(strict=True)
    async with database(settings) as db, isolated_erp(jar, settings) as erp:
        storage = MySQLStorage(db.settings)
        await storage.initialize()
        try:
            async with storage.cursor() as cur:
                await cur.execute("INSERT INTO app_users VALUES ('alice','test',UTC_TIMESTAMP(6))")
            async with erp.db.cursor(transaction=True) as cur:
                await cur.execute("""
                    INSERT INTO supplier(id,supplier_code,name,credit_rating,status) VALUES
                    (1,'S1','一厂','A',1),(2,'S2','二厂','A',1),(3,'S3','停供厂','A',2)
                """)
                await cur.execute("""
                    INSERT INTO part(id,part_code,name,model,package_type,purchase_price,supplier_id,lead_time_days)
                    VALUES (1,'P-1','传感器','AX100','QFN',10,1,10),(2,'P-2','传感器','AX100','QFN',15,2,8),
                           (3,'P-3','传感器','AX100','QFN',1,3,9),(4,'P-4','传感器','AX1000','SOP',1,2,1)
                """)
                await cur.execute("UPDATE part SET specification='3.3 V',temperature_grade='工业级' WHERE id>0")
                await cur.execute("INSERT INTO inventory(part_id,current_quantity) SELECT id,0 FROM part")
            options = dict(base_url=erp.url, password=erp.password, trust_env=False, timeout=12)
            async with (AuthenticatedERPClient(username="ops_user_1", **options) as ops,
                        AuthenticatedERPClient(username="procurement_agent", **options) as agent):
                with pytest.MonkeyPatch.context() as settings_patch:
                    settings_patch.setattr(chat_erp_recovery, "JAVA_API_BASE_URL", erp.url)
                    settings_patch.setattr(chat_erp_recovery, "JAVA_API_USERNAME", "procurement_agent")
                    settings_patch.setattr(chat_erp_recovery, "JAVA_API_PASSWORD", erp.password)
                    settings_patch.setenv("NO_PROXY", "localhost,127.0.0.1")
                    yield storage, erp.db, ops, agent
        finally:
            await storage.close()


@pytest_asyncio.fixture(loop_scope="module")
async def scenario(platform, monkeypatch):
    storage, db, ops, agent = platform
    thread = "accept-" + secrets.token_hex(6)
    await storage.register_thread(thread, "alice")
    monkeypatch.setenv("MCP_INVOCATION_SIGNING_SECRET", secrets.token_hex(32))
    config = {"configurable": {"thread_id": thread, "user_id": "alice"}}

    @asynccontextmanager
    async def lifespan(_server):
        yield {"http_client": agent, "decision_storage": storage, "invocation_replay_guard": NonceReplayGuard()}

    server = FastMCP("procurement-acceptance", lifespan=lifespan)
    register_procurement_tools(server)
    register_order_tools(server)
    async with Client(server) as client:
        tools = {t.name: wrap_signed_mcp_tool(t) for t in await load_mcp_tools(client.session)
                 if t.name in {"procurement_compare", "order_create", "order_update"}}
        yield storage, db, ops, config, tools


async def compare(scenario, term="AX100", *, unit="片", quantity=100, budget=1600):
    storage, _, _, config, tools = scenario
    route = route_request(f"标准比价：{quantity}{unit}{term}，预算{budget}元，10天内交付")
    assert route.mode == "standard_quote"
    answer = await execute_standard_quote(tools["procurement_compare"], route.quote, config)
    decision = re.search(r"`(DEC-[A-Za-z0-9_-]+)`", answer).group(1)
    saved = await DecisionRepository(storage).get_for_owner(decision, "alice")
    replay = replay_policy(get_replay_policy(saved["policy_version"]).evaluator, saved)
    assert saved["result"]["candidates"] == replay["candidates"]
    return saved, answer


async def update_part(ops, **changes):
    original = dict(partCode="P-1", name="传感器", model="AX100", packageType="QFN", category="传感芯片",
                    purchasePrice=10, supplierId=1, minOrderQuantity=1, leadTimeDays=10,
                    specification="3.3 V", temperatureGrade="工业级", unit="片")
    response = await ops.put("/parts/update/1", json={**original, **changes})
    assert response.status_code == 200 and response.json()["code"] == 200


async def test_only_exact_unambiguous_eligible_offers_can_win(scenario):
    _, _, ops, _, _ = scenario
    saved, answer = await compare(scenario)
    result = saved["result"]
    assert result["recommendedPartId"] == 1 and result["candidates"][0]["totalAmount"] == 1000
    assert [(c["partId"], c["eligible"]) for c in result["candidates"]] == [(1, True), (2, True), (3, False)]
    assert "AX100" in answer and "AX1000" not in answer and "P-1" in answer
    near, _ = await compare(scenario, "AX10")
    assert near["result"]["recommendedPartId"] is None and near["result"]["hardConstraints"]["requiresPartConfirmation"]
    try:
        await update_part(ops, packageType="BGA")
        ambiguous, options = await compare(scenario)
        assert ambiguous["result"]["recommendedPartId"] is None
        assert all(value in options for value in ("P-1", "P-2", "BGA", "QFN"))
        for term in ("AX100 BGA", "P-1"):
            distinct, _ = await compare(scenario, term)
            assert distinct["result"]["recommendedPartId"] == 1
        await update_part(ops, temperatureGrade="商业级")
        different_grades, options = await compare(scenario, "AX100 QFN")
        assert different_grades["result"]["recommendedPartId"] is None
        assert "工业级" in options and "商业级" in options
    finally:
        await update_part(ops)


async def test_requested_pieces_cannot_be_silently_replaced_with_sets(scenario):
    _, _, ops, _, _ = scenario
    try:
        await update_part(ops, unit="套")
        saved, answer = await compare(scenario, "P-1")
        assert saved["request"]["unit"] == "片"
        assert saved["result"]["recommendedPartId"] is None
        assert saved["result"]["hardConstraints"]["requiresPartConfirmation"]
        assert "片" in answer and "套" in answer
        confirmed, _ = await compare(scenario, "P-1", unit="套")
        assert confirmed["result"]["recommendedPartId"] == 1
    finally:
        await update_part(ops)


async def order_counts(db):
    async with db.cursor() as cur:
        await cur.execute("""
            SELECT (SELECT COUNT(*) FROM purchase_order) AS orders,
                   (SELECT COUNT(*) FROM order_detail) AS details,
                   (SELECT COUNT(*) FROM api_idempotency) AS reservations,
                   (SELECT COUNT(*) FROM business_event) AS events
        """)
        return await cur.fetchone()


def quoted_details(evidence):
    result = evidence["result"]
    candidate = result["candidates"][0]
    assert result["recommendedPartId"] == candidate["partId"] and candidate["eligible"]
    return {"decision_id": evidence["decision_id"], "policy_version": result["policyVersion"],
            "order_detail": [{key: candidate[key] for key in ("partId", "quantity", "unitPrice")}]}


async def submit(scenario, evidence, *, decision="approve", after_approval=None):
    args = quoted_details(evidence)
    summary, result, answer = await approve_action(scenario, "order_create", args, decision, after_approval)
    assert summary["decisionId"] == evidence["decision_id"]
    assert summary["unit"] == evidence["result"]["candidates"][0]["unit"]
    return args, result, answer


async def approve_action(scenario, name, args, decision="approve", after_approval=None, *, before_decision=None):
    storage, db, _, config, tools = scenario
    repo = DecisionRepository(storage)
    call = {"name": name, "args": args, "id": secrets.token_hex(8)}
    # Only the model's choice of tool is scripted. The graph, interrupt, approval and write are real.
    graph = create_agent(
        Model(responses=[AIMessage(content="", tool_calls=[call]), AIMessage(content="")]),
        tools=[tools[name]], checkpointer=storage.checkpointer,
        middleware=[HumanInTheLoopMiddleware(interrupt_on={name: {"allowed_decisions": ["approve", "reject"]}}),
                    BusinessResultMiddleware("procurement-order")],
    )
    before = await order_counts(db)
    question = "按比价结果创建采购订单" if name == "order_create" else "请修改原采购订单"
    pending = await graph.ainvoke({"messages": [("user", question)]}, config)
    interrupt = pending["__interrupt__"][0]
    actions = [dict(action) for action in interrupt.value["action_requests"]]
    assert len(actions) == 1 and actions[0]["name"] == name
    assert await record_hitl_approval_requests(
        repo, **config["configurable"], action_requests=actions, interrupt_id=interrupt.id,
    ) == 1
    if name == "order_create":
        assert await repo.get_claim(args["decision_id"], "alice") is None
    assert await order_counts(db) == before
    if before_decision:
        await before_decision()
    decisions = [{"type": decision}]
    await record_hitl_resume_events(repo, **config["configurable"], decisions=decisions)
    if after_approval:
        await after_approval()
    finished = await graph.ainvoke(Command(resume={"decisions": decisions}), config)
    message = next(m for m in reversed(finished["messages"]) if isinstance(m, ToolMessage))
    assert message.tool_call_id == call["id"]
    return actions[0]["orderSummary"], parse_business_result(message.content), finished["messages"][-1].content


async def patch(ops, path):
    response = await ops.patch(path)
    assert response.status_code == 200 and response.json()["code"] == 200


@pytest.mark.parametrize("change", ["rise", "fall", "suspended", "credit", "supplierId", "minOrderQuantity",
                                    "leadTimeDays", "packageType", "model", "unit", "temperatureGrade", "specification"])
async def test_changed_terms_require_reapproval_without_creating_an_order(scenario, change):
    storage, db, ops, config, tools = scenario
    patches = {"rise": "/parts/update-price/1?purchasePrice=19",
               "fall": "/parts/update-price/1?purchasePrice=9.99",
               "suspended": "/suppliers/update-status/1?status=2",
               "credit": "/suppliers/update-credit-rating/1?creditRating=B"}
    replacements = {"supplierId": 2, "minOrderQuantity": 2, "leadTimeDays": 9, "packageType": "BGA",
                    "model": "AX1000", "unit": "套", "temperatureGrade": "商业级", "specification": "5 V"}

    async def change_terms():
        if change in patches:
            await patch(ops, patches[change])
        else:
            await update_part(ops, **{change: replacements[change]})

    saved, _ = await compare(scenario)
    before = await order_counts(db)
    try:
        args, result, answer = await submit(scenario, saved, after_approval=change_terms)
        assert result["errorCode"] == "QUOTE_CHANGED" and result["requiresRequote"]
        assert "重新比价" in answer
        repo = DecisionRepository(storage)
        claim = await repo.get_claim(saved["decision_id"], "alice")
        assert claim["claim_state"] == "REJECTED" and claim["order_id"] is None
        events = await repo.events_for_owner(saved["decision_id"], "alice")
        assert any(e["event_type"] == "REJECTED" and e["payload"]["httpStatus"] == 409 for e in events)
        assert await order_counts(db) == before
    finally:
        if change == "suspended":
            await patch(ops, "/suppliers/update-status/1?status=1")
        elif change == "credit":
            await patch(ops, "/suppliers/update-credit-rating/1?creditRating=A")
        else:
            await update_part(ops)
    retry = parse_business_result(await tools["order_create"].ainvoke(args, config=config))
    assert retry["requiresRequote"] and await order_counts(db) == before


@pytest.mark.parametrize(("changed", "restored"), [
    ("/parts/update-price/1?purchasePrice=19", "/parts/update-price/1?purchasePrice=10"),
    ("/suppliers/update-status/1?status=2", "/suppliers/update-status/1?status=1"),
], ids=["price", "supply"])
async def test_reversal_before_first_dispatch_still_invalidates_the_approved_quote(scenario, changed, restored):
    _, db, ops, _, _ = scenario
    before = await order_counts(db)
    original, _ = await compare(scenario)

    async def change_and_restore():
        try:
            await patch(ops, changed)
        finally:
            await patch(ops, restored)

    _, result, _ = await submit(scenario, original, after_approval=change_and_restore)
    assert result["errorCode"] == "QUOTE_CHANGED" and result["requiresRequote"]
    assert await order_counts(db) == before
    renewed, _ = await compare(scenario)
    _, created, _ = await submit(scenario, renewed)
    assert created["totalAmount"] == 1000 and created["status"] == 1


async def test_requote_requires_approval_and_retries_return_the_same_pending_order(scenario):
    storage, db, ops, config, tools = scenario
    before = await order_counts(db)
    original, _ = await compare(scenario)
    try:
        _, conflict, _ = await submit(
            scenario, original, after_approval=lambda: patch(ops, "/parts/update-price/1?purchasePrice=9.99"),
        )
        assert conflict["requiresRequote"] and await order_counts(db) == before
        renewed, _ = await compare(scenario)
        assert renewed["decision_id"] != original["decision_id"]
        assert renewed["result"]["candidates"][0]["totalAmount"] == 999
        args, created, _ = await submit(scenario, renewed)
        assert created["status"] == 1 and created["totalAmount"] == 999
        await patch(ops, "/parts/update-price/1?purchasePrice=19")
        retry = parse_business_result(await tools["order_create"].ainvoke(args, config=config))
        assert retry["replayed"] and retry["id"] == created["id"] and retry["orderNumber"] == created["orderNumber"]
        changed = parse_business_result(await tools["order_create"].ainvoke({**args, "remark": "变更申请"}, config=config))
        assert changed["error"] and "id" not in changed
        assert await order_counts(db) == {key: value + 1 for key, value in before.items()}
        async with db.cursor() as cur:
            await cur.execute("SELECT part_id,quantity,unit_price FROM order_detail WHERE order_id=%s", (created["id"],))
            assert list(await cur.fetchall()) == [{"part_id": 1, "quantity": 100, "unit_price": Decimal("9.99")}]
        events = await DecisionRepository(storage).events_for_owner(renewed["decision_id"], "alice")
        for action in ("APPROVED", "ERP_DISPATCHED", "SUCCEEDED"):
            assert sum(event["event_type"] == action for event in events) == 1
    finally:
        await update_part(ops)


async def test_declining_an_order_leaves_no_order_or_reservation(scenario):
    storage, db, _, _, _ = scenario
    before = await order_counts(db)
    saved, _ = await compare(scenario)
    await submit(scenario, saved, decision="reject")
    assert await order_counts(db) == before
    repo = DecisionRepository(storage)
    assert await repo.get_claim(saved["decision_id"], "alice") is None
    events = await repo.events_for_owner(saved["decision_id"], "alice")
    assert any(event["event_type"] == "REJECTED" for event in events)
    assert not any(event["event_type"] == "ERP_DISPATCHED" for event in events)


async def test_approved_quantity_change_cannot_raise_the_creation_budget(scenario):
    storage, db, _, config, tools = scenario
    original, _ = await compare(scenario)
    _, order, _ = await submit(scenario, original)
    before = await order_counts(db)
    counted = await business_value(storage, "alice", 1)

    # Even an approval sent outside the UI cannot make the larger quote's budget authoritative.
    expensive, _ = await compare(scenario, quantity=200, budget=3000)
    change = {"order_id": order["id"], **quoted_details(expensive)}
    card, denied, _ = await approve_action(scenario, "order_update", change)
    assert card["budget"] == 1600 and card["blockedReason"] and denied["requiresRequote"]
    assert await DecisionRepository(storage).get_claim(expensive["decision_id"], "alice") is None
    assert await order_counts(db) == before
    async with db.cursor() as cur:
        await cur.execute("SELECT total_amount FROM purchase_order WHERE id=%s", (order["id"],))
        assert (await cur.fetchone())["total_amount"] == 1000

    exact, _ = await compare(scenario, quantity=160)
    change = {"order_id": order["id"], **quoted_details(exact)}
    card, updated, _ = await approve_action(scenario, "order_update", change)
    assert card["orderNumber"] == order["orderNumber"] and not card["blockedReason"]
    assert updated["id"] == order["id"] and updated["status"] == 1 and updated["totalAmount"] == 1600
    replay = parse_business_result(await tools["order_update"].ainvoke(change, config=config))
    assert replay["replayed"] and replay["id"] == order["id"]
    assert await order_counts(db) == {**before, "events": before["events"] + 1,
                                      "reservations": before["reservations"] + 1}
    async with db.cursor() as cur:
        await cur.execute("SELECT quantity FROM order_detail WHERE order_id=%s", (order["id"],))
        assert list(await cur.fetchall()) == [{"quantity": 160}]
    assert (await business_value(storage, "alice", 1))["orders"] == counted["orders"]


async def test_amendment_needs_its_own_quote_and_an_approval_for_the_same_order(scenario):
    storage, db, _, config, tools = scenario
    original, _ = await compare(scenario)
    _, order, _ = await submit(scenario, original)
    earlier, _ = await compare(scenario, quantity=120)
    other, _ = await compare(scenario)
    _, second, _ = await submit(scenario, other)
    before = await order_counts(db)
    change = {"order_id": order["id"], **quoted_details(earlier)}
    for request in ({"order_id": order["id"], "order_detail": change["order_detail"]}, change):
        result = parse_business_result(await tools["order_update"].ainvoke(request, config=config))
        assert result["error"]
    # The quote predates the second order and cannot be reused for that order.
    card, denied, _ = await approve_action(scenario, "order_update", {**change, "order_id": second["id"]})
    assert card["blockedReason"] and denied["requiresRequote"]
    mismatched = parse_business_result(await tools["order_update"].ainvoke(change, config=config))
    assert mismatched["error"]
    await approve_action(scenario, "order_update", change, decision="reject")
    declined = parse_business_result(await tools["order_update"].ainvoke(change, config=config))
    assert declined["error"] and await order_counts(db) == before
    assert await DecisionRepository(storage).get_claim(earlier["decision_id"], "alice") is None


async def test_delayed_amendment_cannot_overwrite_a_later_approval(scenario):
    storage, db, _, _, tools = scenario
    original, _ = await compare(scenario)
    _, order, _ = await submit(scenario, original)
    earlier, _ = await compare(scenario, quantity=120)
    before = await order_counts(db)

    async def approve_later():
        thread = "later-" + secrets.token_hex(6)
        await storage.register_thread(thread, "alice")
        other = (*scenario[:3], {"configurable": {"thread_id": thread, "user_id": "alice"}}, tools)
        newer, _ = await compare(other, quantity=140)
        _, success, _ = await approve_action(other, "order_update", {"order_id": order["id"], **quoted_details(newer)})
        assert success["totalAmount"] == 1400

    _, denied, _ = await approve_action(scenario, "order_update", {"order_id": order["id"], **quoted_details(earlier)},
                                       after_approval=approve_later)
    assert denied["errorCode"] == "ORDER_REVISION_CONFLICT" and denied["requiresReapproval"]
    assert await order_counts(db) == {**before, "events": before["events"] + 1,
                                      "reservations": before["reservations"] + 1}
    async with db.cursor() as cur:
        await cur.execute("SELECT quantity FROM order_detail WHERE order_id=%s", (order["id"],))
        assert list(await cur.fetchall()) == [{"quantity": 140}]


async def test_renumbered_order_uses_current_number_for_approval_receipt_and_retry(scenario):
    storage, db, ops, config, tools = scenario
    original, _ = await compare(scenario)
    _, order, _ = await submit(scenario, original)
    number = "ERP-" + secrets.token_hex(8)
    response = await ops.put(f"/orders/update/{order['id']}", json={"orderNumber": number})
    assert response.json()["code"] == 200
    newer, _ = await compare(scenario, quantity=120)
    change = {"order_id": order["id"], **quoted_details(newer)}
    card, result, _ = await approve_action(scenario, "order_update", change)
    assert card["orderNumber"] == result["orderNumber"] == number
    assert result["id"] == order["id"] and result["totalAmount"] == 1200
    claim = await DecisionRepository(storage).get_claim(newer["decision_id"], "alice")
    assert claim["claim_state"] == "SUCCEEDED" and claim["order_number"] == number
    counts = await order_counts(db)
    replay = parse_business_result(await tools["order_update"].ainvoke(change, config=config))
    assert replay["replayed"] and replay["orderNumber"] == number and await order_counts(db) == counts


async def test_terms_changing_during_amendment_leave_the_existing_order_intact(scenario):
    _, db, ops, _, _ = scenario
    original, _ = await compare(scenario)
    _, order, _ = await submit(scenario, original)
    newer, _ = await compare(scenario, quantity=120)
    change = {"order_id": order["id"], **quoted_details(newer)}
    before = await order_counts(db)
    try:
        _, denied, _ = await approve_action(
            scenario, "order_update", change, after_approval=lambda: patch(ops, "/parts/update-price/1?purchasePrice=12"),
        )
        assert denied["errorCode"] == "QUOTE_CHANGED" and await order_counts(db) == before
        async with db.cursor() as cur:
            await cur.execute("SELECT quantity,unit_price FROM order_detail WHERE order_id=%s", (order["id"],))
            assert list(await cur.fetchall()) == [{"quantity": 100, "unit_price": Decimal("10.00")}]
    finally:
        await update_part(ops)


async def test_missing_amendment_record_keeps_original_order_and_never_resends(scenario, platform):
    storage, db, ops, config, tools = scenario
    original, _ = await compare(scenario)
    _, order, _ = await submit(scenario, original)
    revised, _ = await compare(scenario, quantity=120)
    change = {"order_id": order["id"], **quoted_details(revised)}
    before = await order_counts(db)
    client = platform[3]

    async def disconnect(request):
        if request.method == "PUT":
            raise httpx.ConnectError("ERP did not receive this change", request=request)

    client.event_hooks["request"].append(disconnect)
    try:
        _, result, answer = await approve_action(scenario, "order_update", change)
    finally:
        client.event_hooks["request"].remove(disconnect)
    assert result["errorCode"] == "AMENDMENT_RECORD_NOT_FOUND" and answer == result["error"]
    assert result["reconciliationRequired"] and not result["retryAllowed"]
    checked = parse_business_result(await tools["order_update"].ainvoke(change, config=config))
    assert checked["errorCode"] == result["errorCode"] and await order_counts(db) == before
    current = (await ops.get(f"/orders/get/{order['id']}")).json()["data"]
    assert current["orderDetail"][0]["quantity"] == 100 and current["totalAmount"] == 1000
    claim = await DecisionRepository(storage).get_claim(revised["decision_id"], "alice")
    assert claim["claim_state"] == "RECONCILIATION_REQUIRED"


async def test_lost_amendment_response_is_reconciled_as_an_update_not_a_new_order(scenario, platform):
    _, db, _, _, _ = scenario
    original, _ = await compare(scenario)
    _, order, _ = await submit(scenario, original)
    revised, _ = await compare(scenario, quantity=120)
    change = {"order_id": order["id"], **quoted_details(revised)}
    before = await order_counts(db)
    client = platform[3]

    async def drop_receipt(response):
        if response.request.method == "PUT" and response.is_success:
            # The ERP transaction has already committed. Only lose its HTTP response.
            raise httpx.RemoteProtocolError("lost amendment receipt", request=response.request)

    client.event_hooks["response"].append(drop_receipt)
    try:
        _, result, _ = await approve_action(scenario, "order_update", change)
    finally:
        client.event_hooks["response"].remove(drop_receipt)
    assert result["reconciled"] and not result["createdDuringReconciliation"]
    assert result["id"] == order["id"] and result["totalAmount"] == 1200
    assert await order_counts(db) == {**before, "events": before["events"] + 1,
                                      "reservations": before["reservations"] + 1}


async def test_only_date_and_remark_use_normal_approval_without_replacing_details(scenario):
    storage, db, _, config, tools = scenario
    original, _ = await compare(scenario)
    _, order, _ = await submit(scenario, original)
    before = await order_counts(db)
    thread = "edit-" + secrets.token_hex(6)
    await storage.register_thread(thread, "alice")
    new_config = {"configurable": {**config["configurable"], "thread_id": thread}}
    new_session = (*scenario[:3], new_config, tools)
    due = date.today() + timedelta(days=14)
    change = {"order_id": order["id"], "expected_delivery_date": due.isoformat(), "remark": "请分箱"}
    await approve_action(new_session, "order_update", change, decision="reject")
    assert await order_counts(db) == before
    card, result, _ = await approve_action(new_session, "order_update", change)
    assert card["decisionId"] == original["decision_id"] and card["orderNumber"] == order["orderNumber"]
    assert result["id"] == order["id"] and result["totalAmount"] == 1000
    repeated = parse_business_result(await tools["order_update"].ainvoke(change, config=new_config))
    assert repeated["error"] and await order_counts(db) == {**before, "events": before["events"] + 1}
    async with db.cursor() as cur:
        await cur.execute("""
            SELECT p.expected_delivery_date,p.remark,p.total_amount,d.quantity,d.id AS detail_id
            FROM purchase_order p JOIN order_detail d ON p.id=d.order_id WHERE p.id=%s
        """, (order["id"],))
        assert list(await cur.fetchall()) == [{"expected_delivery_date": due, "remark": "请分箱",
            "total_amount": Decimal("1000.00"), "quantity": 100, "detail_id": order["orderDetail"][0]["id"]}]
    events = await DecisionRepository(storage).events_for_owner(original["decision_id"], "alice")
    assert [e["event_type"] for e in events if e["payload"].get("threadId") == thread] == [
        "APPROVAL_REQUESTED", "REJECTED", "APPROVAL_REQUESTED", "APPROVED",
    ]


async def test_refresh_restores_the_pending_amendment_only_in_the_requesting_thread(scenario, monkeypatch):
    storage, _, _, config, tools = scenario
    monkeypatch.setattr(importlib.import_module("api_view.agent_loader"), "mysql_storage", storage)
    monkeypatch.setattr(history, "mysql_storage", storage)
    monkeypatch.setenv("AGENT_PROMPT_RELEASES_ENABLED", "false")
    original, _ = await compare(scenario)
    _, order, _ = await submit(scenario, original)
    thread = "refresh-" + secrets.token_hex(6)
    await storage.register_thread(thread, "alice")
    editing = (*scenario[:3], {"configurable": {"thread_id": thread, "user_id": "alice"}}, tools)
    change = {"order_id": order["id"], "remark": "请分箱标记批次"}

    async def refresh():
        page = await history.get_session_messages(thread, Response(), "alice")
        action, = page.interrupt_data["action_requests"]
        assert action["args"] == change
        assert action["orderSummary"]["orderNumber"] == order["orderNumber"]
        assert action["orderSummary"]["budget"] == 1600
        previous = await history.get_session_messages(config["configurable"]["thread_id"], Response(), "alice")
        assert previous.interrupt_data is None

    await approve_action(editing, "order_update", change, decision="reject", before_decision=refresh)
    assert (await history.get_session_messages(thread, Response(), "alice")).interrupt_data is None
