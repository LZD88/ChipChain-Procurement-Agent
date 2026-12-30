from decimal import Decimal

from agent.decision_replay import replay_policy
from agent.policies.procurement import compare_candidates
from agent.policies.registry import get_replay_policy
from mcp_server.tools.procurement_tools import build_durable_evidence


def test_ineligible_supplier_cannot_move_either_ranking_benchmark():
    parts = [
        {"id": i, "supplierId": i, "name": "传感器", "model": "AX100", "packageType": "QFN",
         "manufacturerPartNumber": "AX100-Q", "purchasePrice": price, "minOrderQuantity": 1, "leadTimeDays": days}
        for i, price, days in [(1, 10, 10), (2, 15, 8), (3, 1, 9), (4, 17, 1)]
    ]
    suppliers = {i: {"name": str(i), "creditRating": "A", "status": 2 if i == 3 else 1} for i in range(1, 5)}
    inventories = {i: {"currentQuantity": 0, "safetyStock": 50} for i in suppliers}
    request = dict(part_name="AX100", quantity=100, budget=Decimal("1600"), max_lead_time_days=10)
    source = dict(parts=parts, suppliers=suppliers, inventories=inventories)

    before = compare_candidates(**request, **{**source, "parts": parts[:2]})
    after = compare_candidates(**request, **source)
    assert after["recommendedPartId"] == before["recommendedPartId"] == 1
    assert [row for row in after["candidates"] if row["eligible"]] == before["candidates"]
    assert {row["partId"] for row in after["candidates"] if not row["eligible"]} == {3, 4}

    # Reproduce the historical recommendation from the same three offers.
    original = {**source, "parts": parts[:3]}
    for version, winner in [("supplier-score-v1", 2), ("supplier-score-v2", 1)]:
        policy = get_replay_policy(version)
        result = policy.evaluator(**request, **original)
        stored, _ = build_durable_evidence(
            identity={"sub": "tester", "thread": "comparison", "trace": "one"},
            request=result["request"], source=original, result=result,
        )
        replay = replay_policy(policy.evaluator, {"request": stored.request, "source": stored.source})
        assert replay["recommendedPartId"] == winner
        assert replay["candidates"] == stored.result["candidates"]
