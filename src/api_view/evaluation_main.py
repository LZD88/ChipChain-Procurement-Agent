"""Isolated evaluation HTTP process. Does not initialize chat, MCP, sandbox or a worker."""
import asyncio
from contextlib import asynccontextmanager
import os

import aiomysql
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from agent.data_domains import evaluation
from agent.platform.runtime import runtime_configuration, pin_configuration, reset_configuration
from agent.evaluation.storage import bind_evaluation, pool, settings_for, source_settings
from api_view.queue_metrics import QueueMetrics
from agent.mysql_storage import MySQLSettings, mysql_storage
from api_view.api import evaluations, quality_loop


def api_settings() -> MySQLSettings:
    return settings_for("api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = source_settings()
    limit = int(os.getenv("EVALUATION_API_POOL_SIZE", "3"))
    if not 1 <= limit <= 8:
        raise ValueError("EVALUATION_API_POOL_SIZE must be between 1 and 8")
    # Session/role checks and opt-in traffic reads use a small, separate source pool.
    async with pool(mysql_storage, config, min(2, limit)):
        async with mysql_storage.cursor() as cursor:
            await cursor.execute("SELECT username FROM auth_sessions LIMIT 0")
            await cursor.execute("SELECT capability FROM app_capability_grants LIMIT 0")
        async with bind_evaluation(mysql_storage, api_settings(), limit) as db:
            app.state.capacity = asyncio.Semaphore(limit)
            metrics = QueueMetrics(db)
            metrics.start()
            try:
                yield
            finally:
                await metrics.close()


app = FastAPI(title="采购评测服务", version="1.0", lifespan=lifespan)
app.include_router(evaluations.router, prefix="/api")
app.include_router(quality_loop.evaluation_router, prefix="/api")


@app.middleware("http")
async def bound_concurrency(request, call_next):
    if not request.url.path.startswith("/api/"):
        return await call_next(request)
    # Bound waiting requests independently from the online Agent. Never retry mutations here.
    slots = request.app.state.capacity
    try:
        await asyncio.wait_for(slots.acquire(), timeout=1)
    except TimeoutError:
        return JSONResponse({"detail": "评测服务繁忙，请稍后再试"}, 503,
                            headers={"Retry-After": "2", "Cache-Control": "no-store"})
    try:
        runtime_configuration.load_cache()
        token = pin_configuration()
        try:
            return await call_next(request)
        finally:
            reset_configuration(token)
    except (aiomysql.Error, OSError, TimeoutError):
        return JSONResponse({"detail": "评测数据暂不可用"}, 503,
                            headers={"Retry-After": "2", "Cache-Control": "no-store"})
    finally:
        slots.release()


@app.get("/metrics", include_in_schema=False)
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/health", include_in_schema=False)
async def health(response: Response):
    response.headers["Cache-Control"] = "no-store"
    if launch := os.getenv("DEEPAGENT_LAUNCH_ID"):
        response.headers["X-DeepAgent-Launch-Id"] = launch
    try:
        async with asyncio.timeout(2), evaluation(mysql_storage).cursor() as cursor:
            await cursor.execute("SELECT 1 FROM evaluation_runs LIMIT 1")
    except (TimeoutError, aiomysql.Error, OSError, RuntimeError):
        response.status_code = 503
        return {"status": "unavailable", "service": "evaluation-api"}
    return {"status": "healthy", "service": "evaluation-api"}
