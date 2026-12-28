"""Disposable loopback databases and native ERP. No changes to a running service."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
from uuid import uuid4

import aiomysql
import httpx

from agent.mysql_storage import MySQLSettings, MySQLStorage


def loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def process_env() -> dict[str, str]:
    allowed = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "JAVA_HOME",
               "TEMP", "TMP", "TMPDIR", "USERNAME", "USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "LANG"}
    return {**{k: v for k, v in os.environ.items() if k.upper() in allowed},
            "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHON_DOTENV_DISABLED": "1",
            "NO_PROXY": "localhost,127.0.0.1"}


@asynccontextmanager
async def database(settings: MySQLSettings):
    if settings.host not in {"127.0.0.1", "localhost"}:
        raise ValueError("Only a local MySQL server may be used for acceptance")
    name = "chip_isolated_" + uuid4().hex[:16]
    local = replace(settings, host="127.0.0.1", database=name, auto_create_database=False)
    options = local.connection_options()
    storage = MySQLStorage(local)
    async with aiomysql.connect(**options) as admin:
        async with admin.cursor() as cursor:
            await cursor.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
            try:
                storage.pool = await aiomysql.create_pool(**options, db=name, minsize=1, maxsize=4)
                yield storage
            finally:
                try:
                    await storage.close()
                finally:
                    await cursor.execute(f"DROP DATABASE `{name}`")


@asynccontextmanager
async def child(command, env, *, name):
    """Keep credentials in process memory. Always reap only this invocation's child."""
    with tempfile.TemporaryDirectory(prefix="chip-accept-") as cwd:
        process = await asyncio.create_subprocess_exec(
            *command, env=env, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        errors = []

        async def drain():
            async for line in process.stderr:
                # Only show exception class names, never a request, URL, stack or raw provider message.
                prefix = line.split(b":", 1)[0].strip()
                if prefix.endswith((b"Error", b"Exception")) and prefix.replace(b".", b"").isalnum():
                    errors[:] = [prefix[:80].decode("ascii", "replace")]

        reader = asyncio.create_task(drain())
        try:
            yield process
            if process.returncode not in (None, 0):
                raise RuntimeError(f"{name} exited ({process.returncode})")
        except Exception as error:
            if process.returncode not in (None, 0):
                raise RuntimeError(f"{name} exited ({process.returncode}): {errors}") from error
            raise
        finally:
            if process.returncode is None:
                try:
                    process.terminate()
                    await asyncio.wait_for(process.wait(), 8)
                except TimeoutError:
                    process.kill()
                    await process.wait()
                except ProcessLookupError:
                    await process.wait()
            await reader


@dataclass(frozen=True)
class IsolatedERP:
    db: MySQLStorage
    url: str
    password: str = field(repr=False)


@asynccontextmanager
async def isolated_erp(jar: Path, settings: MySQLSettings):
    jar = jar.resolve(strict=True)
    async with database(settings) as db:
        async with erp_instance(jar, db, secrets.token_urlsafe(24), secrets.token_hex(32)) as instance:
            yield instance


@asynccontextmanager
async def erp_instance(jar: Path, db: MySQLStorage, password: str, jwt_secret: str, *, broker=None):
    settings = db.settings
    if settings.host != "127.0.0.1" or not settings.database.startswith("chip_isolated_"):
        raise ValueError("Disposable loopback schema required")
    jar = jar.resolve(strict=True)
    port = loopback_port()
    url = f"http://127.0.0.1:{port}/api"
    env = dict(process_env(),
               CHIP_DB_URL=(f"jdbc:mysql://127.0.0.1:{settings.port}/{db.settings.database}"
                            "?useSSL=false&allowPublicKeyRetrieval=true&serverTimezone=UTC"),
               CHIP_DB_USER=settings.user, CHIP_DB_PASSWORD=settings.password,
               CHIP_SEED_DATA="false", CHIP_BOOTSTRAP_PASSWORD=password, CHIP_AGENT_PASSWORD=password,
               CHIP_JWT_SECRET=jwt_secret, SERVER_ADDRESS="127.0.0.1", SERVER_PORT=str(port),
               CHIP_REDIS_HOST="127.0.0.1", CHIP_REDIS_PORT="1", CHIP_RABBITMQ_HOST="127.0.0.1",
               CHIP_RABBITMQ_PORT="1", MANAGEMENT_TRACING_ENABLED="false")
    command = [os.getenv("JAVA_BIN", "java"), "-jar", str(jar),
               "--management.health.redis.enabled=false", "--management.health.rabbit.enabled=false"]
    if broker:
        env.update(CHIP_RABBITMQ_PORT=str(broker.amqp), CHIP_RABBITMQ_USER=broker.user,
                   CHIP_RABBITMQ_PASSWORD=broker.password, CHIP_RABBITMQ_VHOST="/",
                   CHIP_EVENT_CONSUMER="delivery-test", CHIP_OUTBOX_DELAY_MS="500")
        command.append("--chipsupply.events.dispatch-initial-delay-ms=500")
    async with child(command, env, name="ERP") as process:
        async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=3) as probe, asyncio.timeout(70):
            while True:
                if process.returncode is not None:
                    raise RuntimeError("Isolated ERP failed during startup")
                try:
                    if (await probe.get("/auth/me")).status_code == 401:
                        login = await probe.post("/auth/login", json={
                            "username": "procurement_agent", "password": password,
                        })
                        if login.is_success and (login.json().get("data") or {}).get("token"):
                            break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.35)
        yield IsolatedERP(db, url, password)
