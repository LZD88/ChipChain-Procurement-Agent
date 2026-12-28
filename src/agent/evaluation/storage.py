"""Dedicated evaluation MySQL pools. Never redirect offline work to the chat pool."""
import os
from contextlib import asynccontextmanager
from dataclasses import replace

import aiomysql

from agent.mysql_storage import MySQLSettings, MySQLStorage
from agent.evaluation.execution_schema import require_execution_schema


def settings_for(role: str) -> MySQLSettings:
    prefix = {"api": "EVALUATION_API_DB", "worker": "EVALUATION_DB",
              "admin": "EVALUATION_ADMIN_DB", "release": "EVALUATION_RELEASE_DB"}[role]
    user = os.getenv(prefix + "_USER")
    password = os.getenv(prefix + "_PASSWORD")
    host = os.getenv("EVALUATION_DB_HOST")
    if not host or not user or not password:
        raise ValueError(f"Set EVALUATION_DB_HOST, {prefix}_USER and {prefix}_PASSWORD")
    return MySQLSettings(host=host, port=int(os.getenv("EVALUATION_DB_PORT", "3306")),
                         user=user, password=password, database=os.getenv("EVALUATION_DB_NAME", "evaluation_db"),
                         connect_timeout=3, auto_create_database=False)


def source_settings() -> MySQLSettings:
    base = MySQLSettings.from_env()
    user = os.getenv("EVALUATION_SOURCE_USER")
    password = os.getenv("EVALUATION_SOURCE_PASSWORD")
    if not user or not password:
        raise ValueError("Set EVALUATION_SOURCE_USER and EVALUATION_SOURCE_PASSWORD")
    return replace(base, user=user, password=password, auto_create_database=False, connect_timeout=3)


async def server_id(db: MySQLStorage) -> str:
    async with db.cursor() as cur:
        await cur.execute("SELECT @@server_uuid AS id")
        return (await cur.fetchone())["id"]


async def check_target(db: MySQLStorage, source: MySQLStorage | None = None) -> None:
    async with db.cursor() as cur:
        await require_execution_schema(cur)
        await cur.execute("SELECT 1 FROM evaluation_schema WHERE version=1")
        if not await cur.fetchone():
            raise RuntimeError("请先初始化独立评测库")
    if source is not None and await server_id(db) == await server_id(source):
        raise RuntimeError("评测与在线服务必须使用独立 MySQL 实例")


@asynccontextmanager
async def pool(db: MySQLStorage, config: MySQLSettings, limit: int):
    if db.pool is not None:
        raise RuntimeError("database pool already started")
    db.settings = config
    db.pool = await aiomysql.create_pool(**config.connection_options(), db=config.database,
                                         minsize=1, maxsize=limit, pool_recycle=900)
    try:
        yield db
    finally:
        await db.close()


@asynccontextmanager
async def bind_evaluation(source: MySQLStorage, config: MySQLSettings, limit: int):
    if hasattr(source, "evaluation"):
        raise RuntimeError("evaluation pool already attached")
    async with pool(MySQLStorage(), config, limit) as db:
        await check_target(db, source)
        db.source = source
        source.evaluation = db
        try:
            yield db
        finally:
            del source.evaluation
            del db.source


async def freeze_prompt(db: MySQLStorage, bundle) -> None:
    """Workers read only immutable prompt snapshots, never online credentials."""
    if not hasattr(db, "source"):
        return
    from agent.prompt_releases.bundles import canonical
    from agent.prompt_releases.repository import PromptRepository

    async with db.cursor(transaction=True) as cur:
        try:
            await cur.execute(
                "INSERT INTO prompt_bundle_versions(version,fingerprint,roles_json,author,change_note) "
                "VALUES(%s,%s,%s,'evaluation','offline snapshot')",
                (bundle.version, bundle.fingerprint, canonical(bundle.roles)))
        except aiomysql.IntegrityError as exc:
            if exc.args[0] != 1062:
                raise
        saved = await PromptRepository(db).get_version(bundle.version, cur=cur)
        if saved.fingerprint != bundle.fingerprint:
            raise ValueError("评测库中的提示词版本与在线指纹不一致")
