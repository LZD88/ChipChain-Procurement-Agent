"""Add table-specific permissions to the configured evaluation worker account."""
import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent.evaluation.grants import provision
from agent.evaluation.storage import check_target, pool, settings_for
from agent.mysql_storage import MySQLStorage


async def main():
    async with pool(MySQLStorage(), settings_for("admin"), 1) as db:
        await check_target(db)
        await provision(db, "worker")
    print("Worker permissions configured on the evaluation instance.")


if __name__ == "__main__":
    asyncio.run(main())
