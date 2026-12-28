"""Initialize an empty evaluation instance, or copy a quiescent legacy database once."""
import argparse
import asyncio
import json
from contextlib import AsyncExitStack

import aiomysql
from agent.evaluation.grants import provision

from agent.evaluation.execution_schema import ensure_execution_generations
from agent.evaluation.storage import pool, server_id, settings_for
from agent.mysql_storage import APPLICATION_DDL, MySQLSettings, MySQLStorage, _create_table_if_missing
from agent.prompt_releases.ddl import ensure_immutable_versions

TABLES = {name: ddl for name, ddl in APPLICATION_DDL.items()
          if name.startswith("evaluation_") or name in {"prompt_bundle_versions", "prompt_management_audit"}}
SCHEMA = """CREATE TABLE IF NOT EXISTS evaluation_schema (
    version INT PRIMARY KEY, origin VARCHAR(128) NULL, counts JSON NOT NULL,
    initialized_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB"""


async def copy_table(reader, writer, name: str) -> int:
    # Names come only from the local schema. Never replicate sessions, grants or payment data.
    await writer.execute(f"SELECT 1 FROM `{name}` LIMIT 1")
    if await writer.fetchone():
        raise RuntimeError(f"Target {name} is not empty")
    await writer.execute(f"SHOW COLUMNS FROM `{name}`")
    fields = [row["Field"] for row in await writer.fetchall()]
    columns = ",".join(f"`{field}`" for field in fields)
    where = " WHERE action='PAIR_CREATE'" if name == "prompt_management_audit" else ""
    await reader.execute(f"SELECT {columns} FROM `{name}`{where}")
    sql = f"INSERT INTO `{name}` ({columns}) VALUES (" + ",".join(["%s"] * len(fields)) + ")"
    copied = 0
    while rows := await reader.fetchmany(128):
        await writer.executemany(sql, rows)
        copied += len(rows)
    await writer.execute(f"SELECT COUNT(*) AS n FROM `{name}`")
    if (await writer.fetchone())["n"] != copied:
        raise RuntimeError(f"Row count mismatch for {name}")
    return copied


async def migrate(source, dest) -> dict:
    async with source.pool.acquire() as conn:
        async with conn.cursor(aiomysql.SSCursor) as reader:
            await reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            await reader.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            try:
                await reader.execute("SELECT 1 FROM evaluation_runs WHERE status='RUNNING' LIMIT 1")
                if await reader.fetchall():
                    raise RuntimeError("Drain active evaluation workers before copying")
                return {name: await copy_table(reader, dest, name) for name in TABLES
                        if name != "evaluation_workers"}
            finally:
                await conn.rollback()


async def initialize(db: MySQLStorage, *, source: MySQLStorage | None = None) -> dict:
    origin = None
    if source is not None:
        origin = await server_id(source)
        if origin == await server_id(db):
            raise ValueError("The source and destination must be different MySQL servers")
        origin += "/" + source.settings.database
    async with db.cursor() as cur:
        await cur.execute("SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() "
                          "AND table_name IN ('app_users','chat_threads','auth_sessions') LIMIT 1")
        if await cur.fetchone():
            raise RuntimeError("Refusing to initialize an online database")
        await _create_table_if_missing(cur, "evaluation_schema", SCHEMA)
        for name, ddl in TABLES.items():
            await _create_table_if_missing(cur, name, ddl)
        await ensure_execution_generations(cur)
        await ensure_immutable_versions(cur)
    async with db.cursor(transaction=True) as dest:
        await dest.execute("SELECT origin,counts FROM evaluation_schema WHERE version=1 FOR UPDATE")
        existing = await dest.fetchone()
        if existing:
            if origin and existing["origin"] != origin:
                raise RuntimeError("Use a fresh target to migrate, never overwrite active reports")
            return json.loads(existing["counts"])
        counts = await migrate(source, dest) if source else {}
        await dest.execute("INSERT INTO evaluation_schema(version,origin,counts) VALUES(1,%s,%s)",
                           (origin, json.dumps(counts)))
        return counts


async def main(copy_legacy: bool, grants: bool):
    async with AsyncExitStack() as stack:
        source = None
        if copy_legacy:
            source = await stack.enter_async_context(pool(MySQLStorage(), MySQLSettings.from_env(), 1))
        db = await stack.enter_async_context(pool(MySQLStorage(), settings_for("admin"), 1))
        print(json.dumps(await initialize(db, source=source), sort_keys=True))
        if grants:
            await provision(db, "worker", "api", "release")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--copy-legacy", action="store_true")
    parser.add_argument("--grants", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.copy_legacy, args.grants))
