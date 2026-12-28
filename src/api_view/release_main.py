"""Prompt management API. Online rollbacks never need a healthy evaluation server."""
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
import asyncio
import os

import aiomysql
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse

from agent.evaluation.storage import check_target, pool, settings_for
from agent.mysql_storage import MySQLSettings, MySQLStorage, mysql_storage
from agent.platform.runtime import runtime_configuration, pin_configuration, reset_configuration
from api_view.api import prompt_releases


class ReleaseEvidence:
    """Open one small shared evidence pool lazily and validate it before exposing a cursor."""

    def __init__(self, source: MySQLStorage, lifetime: AsyncExitStack):
        self.source = source
        self.lifetime = lifetime
        self.lock = asyncio.Lock()
        self.db = None

    @asynccontextmanager
    async def cursor(self, *, transaction=False):
        if self.db is None:
            async with self.lock:
                if self.db is None:
                    async with AsyncExitStack() as setup:
                        try:
                            config = settings_for("release")
                        except ValueError as exc:
                            raise RuntimeError("未配置评测库") from exc
                        db = await setup.enter_async_context(pool(MySQLStorage(), config, 2))
                        await check_target(db, self.source)
                        self.lifetime.push_async_callback(setup.pop_all().aclose)
                        self.db = db
        async with self.db.cursor(transaction=transaction) as cur:
            yield cur


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = replace(MySQLSettings.from_env(), user=os.environ["RELEASE_SOURCE_USER"],
                     password=os.environ["RELEASE_SOURCE_PASSWORD"], auto_create_database=False)
    if not config.user or not config.password:
        raise ValueError("发布服务需要单独的在线账号")
    async with pool(mysql_storage, config, 4), AsyncExitStack() as lifetime:
        async with mysql_storage.cursor() as cur:
            await cur.execute("SELECT revision FROM prompt_release_state LIMIT 0")
            await cur.execute("SELECT capability FROM app_capability_grants LIMIT 0")
        runtime_configuration.load_cache()
        mysql_storage.evaluation = ReleaseEvidence(mysql_storage, lifetime)
        try:
            yield
        finally:
            del mysql_storage.evaluation
            await runtime_configuration.close()


app = FastAPI(title="提示词发布管理", lifespan=lifespan)
app.include_router(prompt_releases.router, prefix="/api")


@app.middleware("http")
async def release_request(request, call_next):
    runtime_configuration.load_cache()
    token = pin_configuration()
    try:
        return await call_next(request)
    except (aiomysql.Error, OSError, TimeoutError):
        return JSONResponse({"detail": "发布数据暂不可用"}, 503, headers={"Cache-Control": "no-store"})
    finally:
        reset_configuration(token)


@app.get("/health", include_in_schema=False)
async def health(response: Response):
    response.headers["Cache-Control"] = "no-store"
    if launch := os.getenv("DEEPAGENT_LAUNCH_ID"):
        response.headers["X-DeepAgent-Launch-Id"] = launch
    try:
        async with asyncio.timeout(2), mysql_storage.cursor() as cur:
            await cur.execute("SELECT revision FROM prompt_release_state LIMIT 1")
    except (aiomysql.Error, TimeoutError, OSError):
        response.status_code = 503
        return {"status": "unavailable"}
    return {"status": "healthy", "service": "prompt-releases"}
