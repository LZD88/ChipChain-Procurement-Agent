"""Bounded server-side queue metrics without user/session identifiers."""
import asyncio
import logging
from prometheus_client import Gauge
from agent.evaluation.online_failures import drain_inbox, inbox_backlog, purge_expired_drafts
from agent.evaluation.operations import queue_status

WORKERS=Gauge('agent_evaluation_workers_online','Workers with a fresh persisted heartbeat')
OLDEST=Gauge('agent_evaluation_queue_oldest_seconds','Time since the oldest ready run became eligible, in seconds')
AVAILABLE=Gauge('agent_evaluation_queue_metrics_available','Whether the last queue read succeeded')
INBOX_PENDING = Gauge("agent_failure_inbox_pending", "Failure snapshots awaiting transfer")
INBOX_OLDEST = Gauge("agent_failure_inbox_oldest_seconds", "Age of the oldest pending failure snapshot")
INBOX_PENDING.set(float("nan"))
INBOX_OLDEST.set(float("nan"))
logger = logging.getLogger(__name__)


class QueueMetrics:
    def __init__(self,storage,interval=15):self.storage=storage;self.interval=interval;self.task=None

    async def sample(self):
        try:
            async with asyncio.timeout(5):status=await queue_status(self.storage)
            WORKERS.set(sum(w['online'] for w in status['workers']))
            OLDEST.set(max((m['oldestWaitingSeconds'] for m in status['modes'].values()),default=0))
            AVAILABLE.set(1)
        except asyncio.CancelledError:raise
        except Exception:
            # Missing metrics must not manufacture a worker recovery.
            WORKERS.set(float('nan'));OLDEST.set(float('nan'));AVAILABLE.set(0)

    async def sync_inbox(self):
        try:
            async with asyncio.timeout(5):
                await drain_inbox(self.storage)
                await purge_expired_drafts(self.storage, retention_days=30, limit=100)
        except Exception as exc:
            logger.warning("Failure inbox delivery unavailable: %s", type(exc).__name__)
        # Source backlog remains observable even when the destination is offline.
        try:
            async with asyncio.timeout(2):
                pending, oldest = await inbox_backlog(self.storage)
            INBOX_PENDING.set(pending)
            INBOX_OLDEST.set(oldest)
        except Exception as exc:
            INBOX_PENDING.set(float("nan"))
            INBOX_OLDEST.set(float("nan"))
            logger.warning("Failure inbox metrics unavailable: %s", type(exc).__name__)

    async def run(self):
        while True:
            await self.sample()
            if hasattr(self.storage, "source"):
                await self.sync_inbox()
            await asyncio.sleep(self.interval)

    def start(self):self.task=asyncio.create_task(self.run())

    async def close(self):
        if self.task:self.task.cancel();await asyncio.gather(self.task,return_exceptions=True)
