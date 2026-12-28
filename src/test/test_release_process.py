"""Real login, isolated release process and two MySQL servers without model calls."""
from contextlib import AsyncExitStack, asynccontextmanager
import os
from pathlib import Path
import secrets
import sys
from uuid import uuid4

import httpx
import pytest

from agent.evaluation.database_init import initialize
from agent.prompt_releases.repository import PromptRepository
from isolated_chat import agent_env, isolated_chat, ready
from isolated_erp import child, database, loopback_port
from test_independent_evaluation import limited, second_instance


@asynccontextmanager
async def release_server(env):
    port = loopback_port()
    origin = f"http://127.0.0.1:{port}"
    cmd = [sys.executable, "-m", "uvicorn", "api_view.release_main:app",
           "--host", "127.0.0.1", "--port", str(port)]
    async with child(cmd, env, name="release") as process:
        await ready(process, origin + "/health", {200})
        yield origin + "/api/prompt-releases"


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("CHIP_QUOTE_ERP_JAR"), reason="requires two loopback MySQL and the isolated ERP")
async def test_release_pair_and_offline_rollback():
    async with database(second_instance()) as offline, isolated_chat(
            Path(os.environ["CHIP_QUOTE_ERP_JAR"])) as (url, db, _, _counts), AsyncExitStack() as roles:
        await initialize(offline)
        user, pwd = await roles.enter_async_context(limited(db, "release_source"))
        evidence, key = await roles.enter_async_context(limited(offline, "release"))
        env = agent_env(db.settings)
        for k in ["MYSQL_PASSWORD", "MYSQL_USER", "DEEPSEEK_API_KEY"]:
            env.pop(k, None)
        env.update(RELEASE_SOURCE_USER=user, RELEASE_SOURCE_PASSWORD=pwd,
                   AGENT_PROMPT_RELEASES_ENABLED="true", EVALUATION_DB_HOST=offline.settings.host,
                   EVALUATION_DB_PORT=str(offline.settings.port), EVALUATION_DB_NAME=offline.settings.database,
                   EVALUATION_RELEASE_DB_USER=evidence, EVALUATION_RELEASE_DB_PASSWORD=key)
        async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=20,
                                     headers={"X-Requested-With": "DeepAgent"}) as client:
            response = await client.post("/api/auth/register", json={
                "username": "manager", "password": secrets.token_urlsafe(24),
            })
            response.raise_for_status()
            repo = PromptRepository(db)
            initial = await repo.initialize("manager")
            original = await repo.get_version(initial["stable"])
            new_roles = dict(original.roles)
            new_roles["main"] += "\n请核实供货周期。"
            assert (await client.get("/api/prompt-releases/state")).status_code == 404
            async with release_server(env) as root:
                assert (await client.get(root + "/state")).status_code == 403
                await db.grant_capability("manager", "prompt:maintain", granted_by="manager")
                version = await client.post(root + "/versions", json={"roles": new_roles, "note": "交期"})
                assert version.status_code == 201
                candidate = version.json()["version"]
                result = await client.post(root + "/pairs", json={"candidateVersion": candidate})
                assert result.status_code == 202, result.text
                pair = result.json()
                progress = await client.get(root + "/evaluations/" + pair["candidateRunId"])
                assert progress.status_code == 200 and progress.json()["completed"] == 0
                gate = await client.post(root + "/gates", json=pair)
                assert gate.status_code == 200 and gate.json()["passed"] is False
                rejected = await client.post(root + "/canary", json={
                    "expectedRevision": initial["revision"], "idempotencyKey": str(uuid4()),
                    "gateId": gate.json()["gateId"]})
                assert rejected.status_code == 409 and (await repo.state())["canary"] is None
            # Pre-existing active rollout is an input to recovery, never an approval decision.
            async with db.cursor() as cur:
                await cur.execute("""UPDATE prompt_release_state SET state_json=JSON_SET(state_json,
                    '$.canary',%s,'$.releaseId',%s,'$.status','CANARY') WHERE environment='local'""",
                                  (candidate, str(uuid4())))
            env["EVALUATION_DB_PORT"] = str(loopback_port())
            async with release_server(env) as root:
                state = await client.get(root + "/state")
                assert state.status_code == 200
                assert (await client.post(root + "/pairs", json={"candidateVersion": candidate})).status_code == 503
                response = await client.post(root + "/rollback", json={
                    "expectedRevision": state.json()["revision"], "idempotencyKey": str(uuid4())})
                assert response.status_code == 200 and response.json()["canary"] is None
                final = await repo.state()
                assert final["stable"] == original.version and candidate in final["revoked"]
