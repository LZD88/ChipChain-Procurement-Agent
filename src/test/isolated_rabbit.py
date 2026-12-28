"""Temporary VM broker accessed through two loopback SSH forwards."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
import re
import secrets
import subprocess

import httpx

from isolated_erp import child, loopback_port, process_env


@dataclass(frozen=True)
class Broker:
    amqp: int
    user: str
    password: str = field(repr=False)
    admin: httpx.AsyncClient = field(repr=False)
    container: str
    ssh: tuple

    async def switch(self, running: bool):
        action = "start_app" if running else "stop_app"
        await remote(self.ssh, f"docker exec {self.container} rabbitmqctl {action}")
        if running:
            await ready(self.admin)


async def remote(ssh, command, data=b""):
    proc = await asyncio.create_subprocess_exec(
        *ssh, command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), 60)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise RuntimeError(f"VM command {command.split()[0:2]} failed ({proc.returncode})")
    return out.decode("ascii").strip()


async def ready(admin, tunnel=None):
    async with asyncio.timeout(165):
        while True:
            try:
                if tunnel and tunnel.returncode is not None:
                    raise RuntimeError("SSH forwarding failed before broker startup")
                r = await admin.get("/api/health/checks/protocol-listener/amqp")
                if r.status_code == 200 and r.json().get("status") == "ok":
                    return
                if r.status_code in (401, 403):
                    raise RuntimeError("Isolated broker credentials rejected")
            except httpx.TransportError:
                pass
            await asyncio.sleep(1)


@asynccontextmanager
async def isolated_broker(target: str, key: Path, port: int):
    if not re.fullmatch(r"[\w.]+[\w.-]*@(?:localhost|127\.0\.0\.1)", target) or not 1 <= port <= 65535:
        raise ValueError("Use a known VM forwarded to the loopback interface")
    ssh = ("ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
           "-o", "ServerAliveInterval=15", "-i", str(key.expanduser().resolve(strict=True)), "-p", str(port), target)
    user = "delivery"
    password = secrets.token_urlsafe(28)
    container = await remote(
        ssh, "docker run --pull=never -d --env-file /dev/stdin --name chip-delivery-" + secrets.token_hex(6)
        + " -p 127.0.0.1::5672 -p 127.0.0.1::15672 rabbitmq:3.13-management",
        f"RABBITMQ_DEFAULT_USER={user}\nRABBITMQ_DEFAULT_PASS={password}\n".encode(),
    )
    if not re.fullmatch("[a-f0-9]{64}", container):
        raise RuntimeError("Unexpected VM container identity")
    try:
        ports = await remote(ssh, "docker port " + container)
        assigned = {int(a): int(b) for a, b in re.findall(r"^(\d+)/tcp -> 127\.0\.0\.1:(\d+)$", ports, re.M)}
        amqp, management = loopback_port(), loopback_port()
        while amqp == management:
            management = loopback_port()
        tunnel = [*ssh[:-1], "-N", "-o", "ExitOnForwardFailure=yes",
                  "-L", f"127.0.0.1:{amqp}:127.0.0.1:{assigned[5672]}",
                  "-L", f"127.0.0.1:{management}:127.0.0.1:{assigned[15672]}", target]
        async with child(tunnel, process_env(), name="VM tunnel") as tunnel_process, httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{management}", auth=(user, password), trust_env=False, timeout=5,
        ) as admin:
            await ready(admin, tunnel_process)
            yield Broker(amqp, user, password, admin, container, ssh)
    finally:
        await remote(ssh, "docker rm -fv " + container)
