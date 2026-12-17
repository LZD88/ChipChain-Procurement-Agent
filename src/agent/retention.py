"""Background retention maintenance for terminal requests and decision evidence."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
import logging
import os

from prometheus_client import Counter

from agent.chat_runs import ChatRunRepository
from agent.evaluation.online_failures import purge_expired_drafts
from agent.decision_repository import DecisionRepository


logger = logging.getLogger(__name__)
RUNS = Counter("agent_retention_maintenance_runs_total", "Retention maintenance outcomes", ("kind", "outcome"))
DELETED = Counter("agent_retention_deleted_total", "Records removed or purged by retention maintenance", ("kind",))


def _positive_env(name: str, default: int, *, maximum: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")
    return value


@dataclass(frozen=True)
class RetentionSettings:
    interval_seconds: int
    batch_size: int
    max_batches: int
    decision_days: int
    chat_run_days: int

    @classmethod
    def from_env(cls) -> RetentionSettings:
        return cls(
            interval_seconds=_positive_env("RETENTION_MAINTENANCE_INTERVAL_SECONDS", 300, maximum=86400),
            batch_size=_positive_env("RETENTION_MAINTENANCE_BATCH_SIZE", 100, maximum=1000),
            max_batches=_positive_env("RETENTION_MAINTENANCE_MAX_BATCHES", 10, maximum=100),
            decision_days=_positive_env("DECISION_EVIDENCE_RETENTION_DAYS", 90, maximum=3650),
            chat_run_days=_positive_env("CHAT_RUN_RETENTION_DAYS", 30, maximum=3650),
        )


class RetentionMaintenance:
    def __init__(self, storage, *, settings: RetentionSettings | None = None,
                 decisions=None, chat_runs=None):
        self.storage = storage
        self.settings = settings or RetentionSettings.from_env()
        self.decisions = decisions or DecisionRepository(storage)
        self.chat_runs = chat_runs or ChatRunRepository(storage)
        self.task: asyncio.Task | None = None

    async def run_once(self) -> dict[str, int]:
        decisions = await self._drain("decisions", self.decisions.purge_expired, self.settings.decision_days)
        chat_runs = await self._drain("chat_runs", self.chat_runs.purge_terminal, self.settings.chat_run_days)
        drafts = await self._drain("online_drafts", partial(purge_expired_drafts, self.storage), 30)
        return {"decisions": decisions, "chat_runs": chat_runs, "online_drafts": drafts}

    async def _drain(self, kind: str, action, retention_days: int) -> int:
        total = 0
        try:
            for _ in range(self.settings.max_batches):
                count = await action(
                    retention_days=retention_days, limit=self.settings.batch_size,
                )
                if kind == "decisions":
                    count = len(count)
                total += count
                DELETED.labels(kind).inc(count)
                if count < self.settings.batch_size:
                    break
            RUNS.labels(kind, "success").inc()
        except asyncio.CancelledError:
            raise
        except Exception:
            RUNS.labels(kind, "failure").inc()
            logger.exception("保留策略清理失败 kind=%s", kind)
        return total

    async def run(self) -> None:
        while True:
            await self.run_once()
            await asyncio.sleep(self.settings.interval_seconds)

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run(), name="retention-maintenance")

    async def close(self) -> None:
        if self.task is None:
            return
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.task = None
