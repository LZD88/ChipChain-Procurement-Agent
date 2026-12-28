"""One disposable dispatch process for test_order_faults.py. Never a public endpoint."""
from __future__ import annotations

import asyncio
import os
import re
import sys

import aiomysql
import httpx

from agent.decision_repository import DecisionRepository
from agent.mysql_storage import MySQLSettings, MySQLStorage
from mcp_server.tools.order_tools import (
    _deterministic_order_number, authorize_order_from_evidence, dispatch_claimed_order,
)


async def main(owner, decision_id, trace, port):
    settings = MySQLSettings.from_env()
    if (os.getenv("PYTHON_DOTENV_DISABLED") != "1" or settings.host != "127.0.0.1"
            or not re.fullmatch(r"chip_isolated_[0-9a-f]{16}", settings.database)
            or not re.fullmatch(r"drill_[0-9a-f]{8}", owner)):
        raise RuntimeError("An isolated drill database and test owner are required")
    storage = MySQLStorage(settings)
    storage.pool = await aiomysql.create_pool(**settings.connection_options(), db=settings.database,
                                             minsize=1, maxsize=1)
    try:
        repo = DecisionRepository(storage)
        evidence = await repo.get_for_owner(decision_id, owner)
        events = await repo.events_for_owner(decision_id, owner)
        if not evidence or not any(event["event_type"] == "APPROVED" for event in events):
            raise ValueError("Missing test approval")
        result = evidence["result"]
        part = next(row for row in result["candidates"] if row["partId"] == result["recommendedPartId"])
        details = [{k: part[k] for k in ("partId", "quantity", "unitPrice")}]
        claim = await authorize_order_from_evidence(repo, owner_user_id=owner, decision_id=decision_id,
                                                    policy_version=evidence["policy_version"], order_detail=details)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{int(port)}", trust_env=False, timeout=15,
                                     headers={"X-Drill": os.environ["CHIP_DRILL_TOKEN"]}) as client:
            try:
                outcome = await dispatch_claimed_order(
                    repo, client, owner_user_id=owner, decision_id=decision_id, authorization=claim, trace_id=trace,
                    request_data={"orderNumber": _deterministic_order_number(decision_id), "orderDetail": details},
                )
            except (aiomysql.OperationalError, aiomysql.InterfaceError):
                return 30
            return 31 if outcome.get("reconciliationRequired") else 0
    finally:
        await storage.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(*sys.argv[1:])))
