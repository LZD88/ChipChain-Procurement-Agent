"""Read-only procurement outcomes and independently scoped online model use."""
from datetime import datetime, timedelta, timezone

from agent.usage_budgets import usage_gap
from agent.procurement_timings import paired_timings


# Claim and dispatch joins are unique per owner and decision. A human may answer
# more than one approval, and an ERP rejection is also called REJECTED.
_DECISIONS = """
    WITH cohort AS (
        SELECT d.created_at, c.resolved_at,
            CASE WHEN JSON_TYPE(d.result_json->'$.recommendedPartId') = 'INTEGER'
                       AND d.result_json->'$.recommendedPartId' > 0
                 THEN d.result_json->'$.recommendedPartId' END AS recommended,
            CASE WHEN s.payload_json->>'$.orderNumber' = c.order_number
                       AND JSON_LENGTH(s.payload_json->'$.orderRequest.orderDetail') = 1
                       AND JSON_TYPE(s.payload_json->'$.orderRequest.orderDetail[0].partId') = 'INTEGER'
                 THEN s.payload_json->'$.orderRequest.orderDetail[0].partId' END AS ordered,
            EXISTS (
                SELECT 1 FROM procurement_decision_events h
                WHERE h.decision_id = d.decision_id AND h.owner_user_id = d.owner_user_id
                  AND h.created_at >= d.created_at AND h.created_at < %s
                  AND h.event_type IN ('APPROVED', 'REJECTED')
                  AND h.event_key LIKE 'approval-resolution:%%' AND h.actor_user_id IS NOT NULL
            ) AS handled
        FROM procurement_decisions d
        LEFT JOIN procurement_decision_claims c
          ON c.decision_id = d.decision_id AND c.owner_user_id = d.owner_user_id
         AND c.claim_state = 'SUCCEEDED' AND c.order_id > 0
         AND c.idempotency_key NOT LIKE 'agent-update:%%'
         AND c.resolved_at >= d.created_at AND c.resolved_at < %s
        LEFT JOIN procurement_decision_events s
          ON s.decision_id = d.decision_id AND s.owner_user_id = d.owner_user_id
         AND s.event_key = CONCAT('dispatch:', c.claim_token) AND s.event_type = 'ERP_DISPATCHED'
         AND s.created_at BETWEEN d.created_at AND c.resolved_at
        WHERE d.created_at >= %s AND d.created_at < %s AND d.purged_at IS NULL {owner}
    )
    SELECT COUNT(*) AS decisions, COUNT(resolved_at) AS orders,
           AVG(TIMESTAMPDIFF(MICROSECOND, created_at, resolved_at)) AS mean_us,
           COUNT(recommended) AS recommendations,
           COUNT(CASE WHEN recommended = ordered THEN 1 END) AS adopted,
           COUNT(CASE WHEN recommended IS NOT NULL AND resolved_at IS NOT NULL AND ordered IS NULL
                      THEN 1 END) AS unverifiable,
           COUNT(CASE WHEN handled THEN 1 END) AS interventions
    FROM cohort
"""

# Keep known subtotals even on partially priced requests. Only count a receipt
# on its first currency (or its empty LEFT JOIN row), never once per currency.
_COSTS = """
    SELECT k.currency,
           SUM(CAST(JSON_UNQUOTE(JSON_EXTRACT(c.costs, CONCAT('$.knownCosts.', JSON_QUOTE(k.currency))))
                    AS DECIMAL(38, 16))) AS amount,
           COUNT(CASE WHEN COALESCE(k.pos, 1) = 1 THEN 1 END) AS completed,
           COUNT(CASE WHEN COALESCE(k.pos, 1) = 1 AND c.costs->>'$.usageState' = 'not-applicable'
                      AND c.costs->'$.modelCalls' = 0 THEN 1 END) AS no_calls,
           COUNT(CASE WHEN k.pos = 1 AND c.costs->>'$.costState' = 'complete' THEN 1 END) AS priced,
           COUNT(CASE WHEN c.request_id IS NULL THEN 1 END) AS missing
    FROM agent_diagnostic_receipts r
    LEFT JOIN agent_cost_facts c ON c.request_id = r.request_id
    LEFT JOIN JSON_TABLE(JSON_KEYS(c.costs, '$.knownCosts'), '$[*]'
        COLUMNS(pos FOR ORDINALITY, currency VARCHAR(3) PATH '$')) AS k ON TRUE
    WHERE r.created_at >= %s AND r.created_at < %s AND r.completed {owner}
    GROUP BY k.currency ORDER BY k.currency
"""


def _cost_summary(rows, gap: bool) -> dict:
    complete, no_calls, priced, missing = (sum(row[key] for row in rows)
                                           for key in ("completed", "no_calls", "priced", "missing"))
    if gap or priced + no_calls < complete:
        state = "incomplete"
    elif not complete:
        state = "no_requests"
    elif complete == no_calls:
        state = "no_calls"
    else:
        state = "complete"
    return {
        "state": state, "completedRequests": complete, "withoutModel": no_calls,
        "fullyPriced": priced, "missingRecords": missing, "pendingUsage": gap,
        "knownCosts": {row["currency"]: float(row["amount"]) for row in rows
                       if row["currency"] and row["amount"] is not None},
    }


async def business_value(storage, actor: str, hours: int, *, all_users: bool = False,
                         now: datetime | None = None) -> dict:
    """Measure decisions created in [since, until) and requests completed in the same interval."""
    end = now or datetime.now(timezone.utc)
    if not 1 <= hours <= 72 or end.tzinfo is None:
        raise ValueError("Expected 1–72 hours and a timezone-aware end time")
    end = end.astimezone(timezone.utc)
    start = end - timedelta(hours=hours)
    since, until = start.replace(tzinfo=None), end.replace(tzinfo=None)
    owner = [] if all_users else [actor]
    gap = await usage_gap(storage, None if all_users else actor, start, end)
    async with storage.cursor(transaction=True) as cursor:
        await cursor.execute(_DECISIONS.format(owner="" if all_users else "AND d.owner_user_id = %s"),
                             [until, until, since, until, *owner])
        counts = await cursor.fetchone()
        await cursor.execute(_COSTS.format(owner="" if all_users else "AND r.owner_user_id = %s"),
                             [since, until, *owner])
        costs = _cost_summary(await cursor.fetchall(), gap)
        timings = await paired_timings(cursor, since, until, None if all_users else actor)
    elapsed = counts.pop("mean_us")
    decisions, recommendations = counts["decisions"], counts["recommendations"]
    return {
        "hours": hours, "since": start, "until": end, "allUsers": all_users,
        **counts,
        "orderRate": counts["orders"] / decisions if decisions else None,
        "meanOrderSeconds": float(elapsed) / 1_000_000 if elapsed is not None else None,
        "adoptionRate": counts["adopted"] / recommendations if recommendations else None,
        "interventionRate": counts["interventions"] / decisions if decisions else None,
        "modelCosts": costs, "timingComparison": timings,
    }
