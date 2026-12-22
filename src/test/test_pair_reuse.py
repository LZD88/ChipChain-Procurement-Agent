import asyncio

import pytest

from agent.prompt_releases.bundles import builtin_bundle
from agent.prompt_releases.service import PromptReleaseService
from test_prompt_repository_mysql import prompt_db


@pytest.mark.asyncio
async def test_concurrent_pair_reuses_only_active_matching_runs(prompt_db, monkeypatch):
    service = PromptReleaseService(prompt_db)
    await service.initialize("alice")
    version = await service.create_version({**builtin_bundle().roles, "main": "测试同一候选版本"}, "alice", "并发测试")

    async def create():
        return await PromptReleaseService(prompt_db).pair(version.version, "alice")

    first, second = await asyncio.gather(create(), create())
    assert first == second
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("SELECT COUNT(*) AS n FROM evaluation_runs")
        assert (await cur.fetchone())["n"] == 2
        await cur.execute("UPDATE evaluation_runs SET status='COMPLETED' WHERE run_id=%s", (first["stableRunId"],))
        await cur.execute("UPDATE evaluation_runs SET status='RUNNING' WHERE run_id=%s", (first["candidateRunId"],))
    assert await create() == first
    with monkeypatch.context() as settings:
        settings.setenv("MCP_GATEWAY_ENABLED", "true")
        settings.setenv("MCP_GATEWAY_BASE_URL", "https://test.invalid/another-deployment")
        different = await create()
        assert set(different.values()).isdisjoint(first.values())
    assert await create() == first
    async with prompt_db.cursor(transaction=True) as cur:
        await cur.execute("UPDATE evaluation_runs SET status='COMPLETED' WHERE run_id=%s", (first["candidateRunId"],))
    assert set((await create()).values()).isdisjoint(first.values())
