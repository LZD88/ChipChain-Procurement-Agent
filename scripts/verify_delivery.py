"""Exercise real order delivery on two disposable ERP services and an isolated VM RabbitMQ."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import sys
from time import monotonic
from uuid import uuid4

import httpx

if __name__ == "__main__":
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path[:0] = [str(SRC), str(SRC / "test")]

from isolated_chat import seed_erp
from isolated_erp import MySQLSettings, database, erp_instance
from isolated_rabbit import isolated_broker
from mcp_server.tools.order_tools import _approved_quote
from mcp_server.tools.procurement_tools import DECISION_TTL_SECONDS, _load_quote_candidates, compare_candidates


async def eventually(probe, *, seconds=60):
    async with asyncio.timeout(seconds):
        while True:
            value = await probe()
            if value:
                return value
            await asyncio.sleep(.75)


async def fixture_quote(client):
    source = await _load_quote_candidates(client, "P-1")
    result = compare_candidates(part_name="P-1", quantity=10, **source.model_dump())
    if result["recommendedPartId"] != 1 or result["candidates"][0]["unitPrice"] != 1:
        raise RuntimeError("Unexpected delivery fixture quote")
    expires = datetime.now(timezone.utc) + timedelta(seconds=DECISION_TTL_SECONDS)
    return _approved_quote(result["candidates"][0], expires)


async def order(client, key, *, quote=None, replay=False):
    if quote is None:
        quote = await fixture_quote(client)
    quote = {**quote, "decisionId": "DEC-" + key, "budget": 10}
    detail = {name: quote[name] for name in ("partId", "quantity", "unitPrice")}
    r = await client.post("/orders/create", headers={"Idempotency-Key": key, "X-Request-Id": str(uuid4())},
                          json={"orderNumber": "PO-" + key, "orderDetail": [detail], "quote": quote})
    r.raise_for_status()
    result = r.json()
    if (result.get("code") != 200 or r.headers.get("Idempotency-Replayed") != str(replay).lower()
            or result["data"]["orderNumber"] != "PO-" + key or result["data"]["status"] != 1):
        raise RuntimeError(f"Order creation or idempotency failed (code {result.get('code')})")
    return result["data"]["id"]


async def connect(stack, instance):
    client = await stack.enter_async_context(httpx.AsyncClient(
        base_url=instance.url, timeout=12, trust_env=False,
    ))
    response = await client.post("/auth/login", json={
        "username": "procurement_agent", "password": instance.password,
    })
    response.raise_for_status()
    client.headers["Authorization"] = "Bearer " + response.json()["data"]["token"]
    return client


async def snapshot(db):
    async with db.cursor() as cur:
        await cur.execute("""
            SELECT (SELECT COUNT(*) FROM purchase_order) AS orders,
                   (SELECT COUNT(*) FROM order_detail) AS details,
                   (SELECT COUNT(*) FROM api_idempotency) AS requests,
                   (SELECT COUNT(*) FROM business_event) AS events,
                   (SELECT COUNT(*) FROM outbox_event) AS outbox,
                   (SELECT COUNT(*) FROM event_consumption) AS consumed,
                   (SELECT COUNT(*) FROM outbox_event WHERE status='DEAD') AS failed,
                   (SELECT COUNT(*) FROM outbox_event WHERE status='PENDING' AND last_error IS NOT NULL) AS pending,
                   (SELECT COUNT(*) FROM outbox_event WHERE retry_count>1) AS retried,
                   (SELECT current_quantity FROM inventory WHERE part_id=1) AS inventory,
                   (SELECT COUNT(DISTINCT p.id) FROM purchase_order p
                    JOIN order_detail d ON d.order_id=p.id AND d.part_id=1 AND d.quantity=10
                    JOIN api_idempotency i ON i.resource_id=p.id AND i.status='COMPLETED'
                        AND CONCAT('PO-', i.idempotency_key)=p.order_number
                    JOIN business_event b ON b.order_id=p.id AND b.event_type='PURCHASE_ORDER_CREATED'
                    JOIN outbox_event o ON o.event_id=b.event_id AND o.status='PUBLISHED' AND o.lease_token IS NULL
                    JOIN event_consumption c ON c.event_id=o.event_id AND c.consumer_name='delivery-test'
                    WHERE p.status=1) AS verified
        """)
        return await cur.fetchone()


async def delivered(db, expected):
    state = await snapshot(db)
    if state["failed"] or state["orders"] != expected or state["inventory"] != 120:
        raise RuntimeError(f"Unexpected orders, inventory or exhausted deliveries: {state}")
    if all(state[field] == expected for field in ("details", "requests", "events", "outbox", "consumed", "verified")):
        return state


async def queue(broker, suffix=""):
    r = await broker.admin.get("/api/queues/%2F/chipsupply.platform.events" + suffix)
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    return r.json()


async def consumers(broker):
    status = await queue(broker)
    return status.get("consumers") == 2 and status.get("messages") == 0


async def publish(broker, event):
    r = await broker.admin.post("/api/exchanges/%2F/chipsupply.events/publish", json={
        "properties": {"content_type": "application/json", "delivery_mode": 2},
        "routing_key": "business.purchase.order.created", "payload": json.dumps(event), "payload_encoding": "string",
    })
    r.raise_for_status()
    if r.json().get("routed") is not True:
        raise RuntimeError("Unroutable test event")


async def counters(client):
    response = await client.get(str(client.base_url).split("/api/")[0] + "/actuator/prometheus")
    response.raise_for_status()
    return {metric: int(sum(float(value) for value in re.findall(
        rf"^chipsupply_{metric}_total(?:\{{[^\n]*?\}})?\s+([\d.e+E-]+)", response.text, re.M
    ))) for metric in ["events_duplicates", "events_consumed", "outbox_published"]}


async def replay_and_dead_letter(db, broker, clients):
    async with db.cursor() as cur:
        await cur.execute("SELECT event_id AS eventId,event_type AS eventType FROM business_event ORDER BY id LIMIT 1")
        event = await cur.fetchone()
    await publish(broker, event)
    await publish(broker, {"eventType": "ACCEPTANCE_INVALID"})

    async def checked():
        values = await asyncio.gather(*(counters(client) for client in clients))
        dlq = await queue(broker, ".dlq")
        return sum(row["events_duplicates"] for row in values) >= 1 and dlq.get("messages_ready") == 1

    await eventually(checked)
    response = await broker.admin.post("/api/queues/%2F/chipsupply.platform.events.dlq/get", json={
        "count": 1, "ackmode": "ack_requeue_true", "encoding": "auto", "truncate": 256,
    })
    response.raise_for_status()
    message, = response.json()
    if json.loads(message["payload"]) != {"eventType": "ACCEPTANCE_INVALID"}:
        raise RuntimeError("Unexpected dead letter")


async def exercise(db, broker, clients, seconds, interval):
    await eventually(lambda: consumers(broker))
    started = monotonic()
    report = {"startedAt": datetime.now(timezone.utc).isoformat(), "targetSeconds": seconds,
              "intervalSeconds": interval, "instances": len(clients), "ordersPerInstance": [0, 0]}
    print("Two ERP consumers ready. Starting delivery clock.", flush=True)
    keys = [uuid4().hex[:20] for _ in clients]
    quote = await fixture_quote(clients[0])
    ids = await asyncio.gather(*(order(client, key, quote=quote) for client, key in zip(clients, keys)))
    if len(set(ids)) != 2 or await order(clients[1], keys[0], quote=quote, replay=True) != ids[0]:
        raise RuntimeError("Cross-instance idempotency failed")
    report["ordersPerInstance"] = [1, 1]
    await eventually(lambda: delivered(db, 2))
    await replay_and_dead_letter(db, broker, clients)
    report.update(crossInstanceReplay=True, duplicateInjected=1, verifiedDeadLetters=1)
    print("Duplicate and dead letter verified. Stopping the isolated broker app.", flush=True)
    await broker.switch(False)
    try:
        await order(clients[0], uuid4().hex[:20])
        report["ordersPerInstance"][0] += 1

        async def pending():
            row = await snapshot(db)
            return row["pending"] == 1 and row["verified"] == 2 and row["orders"] == 3

        await eventually(pending, seconds=20)
    finally:
        await broker.switch(True)
    recovered = await eventually(lambda: delivered(db, 3))
    if recovered["retried"] < 1:
        raise RuntimeError("No real broker retry recorded")
    await eventually(lambda: consumers(broker))
    report["brokerRecoveryVerified"] = True
    print("Outage and recovery verified.", flush=True)
    next_log = 60
    while True:
        await asyncio.gather(*(order(client, uuid4().hex[:20]) for client in clients))
        report["ordersPerInstance"] = [n + 1 for n in report["ordersPerInstance"]]
        total = sum(report["ordersPerInstance"])
        state = await eventually(lambda: delivered(db, total), seconds=30)
        elapsed = monotonic() - started
        if elapsed >= next_log:
            print(f"{elapsed:.1f}s verified={total} dead={state['failed']}", flush=True)
            next_log += 60
        if elapsed >= seconds:
            break
        await asyncio.sleep(min(interval, seconds - elapsed))
    await eventually(lambda: consumers(broker))
    metrics = await asyncio.gather(*(counters(client) for client in clients))
    if any(not row["events_consumed"] for row in metrics) or sum(v["events_consumed"] for v in metrics) != total:
        raise RuntimeError(f"Consumption counters do not match the verified orders: {metrics}")
    if sum(v["outbox_published"] for v in metrics) != total:
        raise RuntimeError(f"Publisher counters do not match verified orders: {metrics}")
    report.update(elapsedSeconds=round(monotonic() - started, 2), evidence=state,
                  metrics=metrics, passed=True, completed30Minutes=elapsed >= 1800)
    return report


async def run(args):
    async with isolated_broker(args.ssh_target, args.ssh_key, args.ssh_port) as broker:
        async with database(MySQLSettings.from_env()) as db, AsyncExitStack() as stack:
            password, jwt_secret = secrets.token_urlsafe(24), secrets.token_hex(32)
            clients = []
            for i in range(2):
                service = await stack.enter_async_context(
                    erp_instance(args.erp_jar, db, password, jwt_secret, broker=broker))
                if not i:
                    await seed_erp(db)
                clients.append(await connect(stack, service))
            return await exercise(db, broker, clients, args.seconds, args.interval)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--erp-jar", required=True, type=Path)
    cli.add_argument("--ssh-target", required=True)
    cli.add_argument("--ssh-key", required=True, type=Path)
    cli.add_argument("--ssh-port", default=2223, type=int)
    cli.add_argument("--seconds", default=1800, type=int)
    cli.add_argument("--interval", default=10, type=int)
    cli.add_argument("--output", default=Path("runtime-logs/delivery.json"), type=Path)
    args = cli.parse_args()
    if not 10 <= args.seconds <= 86400 or not 1 <= args.interval <= 30:
        cli.error("Use 10–86400 seconds and 1–30 seconds per interval")
    if not all(os.getenv(name) for name in ("MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD")):
        cli.error("Specify a disposable MySQL instance in the process environment")
    report = asyncio.run(run(args))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
