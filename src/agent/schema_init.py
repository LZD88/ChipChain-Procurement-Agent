"""One-shot additive Agent schema initialization for deployment orchestration."""

from __future__ import annotations

import asyncio
import os

from agent.mysql_storage import mysql_storage


async def initialize_and_close() -> None:
    try:
        await mysql_storage.initialize()
        if os.environ.get("EVALUATION_PROVISION_SOURCE") == "1":
            from agent.evaluation.grants import provision
            roles = ["source"]
            if os.getenv("RELEASE_SOURCE_USER"):
                roles.append("release_source")
            await provision(mysql_storage, *roles)
    finally:
        await mysql_storage.close()


def main() -> None:
    asyncio.run(initialize_and_close())


if __name__ == "__main__":
    main()
