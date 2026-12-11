"""Run numbered chat requests independently of their HTTP connections."""

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from uuid import UUID

from fastapi import FastAPI


logger = logging.getLogger(__name__)
MAX_BUFFERED_EVENTS = 256
RECOVERY_STOP_TIMEOUT_SECONDS = 5.0


def _consume_task_result(task: asyncio.Task) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Chat recovery task failed during shutdown")


class ChatEvents:
    """Bounded live delivery. A slow subscriber can recover from saved state."""

    def __init__(self) -> None:
        self._buffer: deque[str] = deque()
        self._available = asyncio.Event()
        self._closed = False

    def publish(self, event: str) -> None:
        if self._closed:
            return
        if len(self._buffer) >= MAX_BUFFERED_EVENTS:
            logger.warning("Chat subscriber exceeded the live event buffer")
            self._buffer.clear()
            self._buffer.append(
                'data: {"type":"error","code":"chat_stream_overflow",'
                '"message":"响应传输已中断，请查看会话状态。"}\n\n'
            )
            self.finish()
            return
        self._buffer.append(event)
        self._available.set()

    def finish(self) -> None:
        self._closed = True
        self._available.set()

    def disconnect(self) -> None:
        self._buffer.clear()
        self.finish()

    async def __aiter__(self) -> AsyncGenerator[str, None]:
        while True:
            if self._buffer:
                yield self._buffer.popleft()
            elif self._closed:
                return
            else:
                self._available.clear()
                await self._available.wait()


@dataclass
class _ChatJob:
    task: asyncio.Task[None] = field(init=False)
    on_suspend: Callable[[], None] | None = None
    recovering: bool = False
    entered: bool = False
    finishing: bool = False
    cancel_requested: bool = False

    def cancel(self, *, stopping: bool = False) -> bool:
        if self.cancel_requested:
            return True
        if self.finishing:
            return False
        self.cancel_requested = True
        if stopping and self.on_suspend is not None:
            self.on_suspend()
        # A task cancelled before its first instruction never runs its finalizer.
        if self.entered:
            self.task.cancel()
        return True


class ChatExecution:
    def __init__(self) -> None:
        self._jobs: dict[tuple[str, UUID], _ChatJob] = {}
        self._closing = False

    def start(
        self,
        user_id: str,
        request_id: UUID,
        stream: AsyncGenerator[str, None],
        *,
        finalize: Callable[[bool], Awaitable[bool | None]],
        renew: Callable[[], Awaitable[bool]] | None = None,
        on_suspend: Callable[[], None] | None = None,
        is_terminal: Callable[[], bool] | None = None,
        is_suspended: Callable[[], bool] | None = None,
        recovering: bool = False,
    ) -> ChatEvents:
        if self._closing:
            raise RuntimeError("Chat execution is shutting down")
        events = ChatEvents()
        key = (user_id, request_id)
        if key in self._jobs:
            raise RuntimeError("Chat execution is already active")
        job = _ChatJob(on_suspend=on_suspend, recovering=recovering)
        job.task = asyncio.create_task(self._produce(job, stream, events, finalize, renew, is_terminal, is_suspended))
        self._jobs[key] = job
        job.task.add_done_callback(lambda _: self._jobs.pop(key, None))
        return events

    def cancel(self, user_id: str, request_id: UUID) -> bool:
        job = self._jobs.get((user_id, request_id))
        return job.cancel() if job else False

    def recovery_capacity(self) -> int:
        return max(0, 4 - sum(job.recovering for job in self._jobs.values()))

    async def _heartbeat(self, job: _ChatJob, renew: Callable[[], Awaitable[bool]]) -> None:
        while True:
            await asyncio.sleep(15)
            # Keep both attempts well within one 60-second lease.
            for attempt in range(2):
                try:
                    renewed = await asyncio.wait_for(renew(), timeout=5)
                except Exception:
                    if attempt == 0:
                        await asyncio.sleep(2)
                        continue
                    logger.warning("Cannot renew chat lease", exc_info=True)
                    renewed = False
                break
            if not renewed:
                job.cancel(stopping=True)
                return

    async def _produce(
        self,
        job: _ChatJob,
        stream: AsyncGenerator[str, None],
        events: ChatEvents,
        finalize: Callable[[bool], Awaitable[bool | None]],
        renew: Callable[[], Awaitable[bool]] | None,
        is_terminal: Callable[[], bool] | None,
        is_suspended: Callable[[], bool] | None,
    ) -> None:
        cancelled = False
        failed = False
        terminal_events = []
        job.entered = True
        heartbeat = asyncio.create_task(self._heartbeat(job, renew)) if renew else None
        try:
            async with aclosing(stream):
                if job.cancel_requested:
                    raise asyncio.CancelledError
                async for event in stream:
                    if is_terminal and is_terminal():
                        terminal_events.append(event)
                    else:
                        events.publish(event)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            failed = True
            logger.exception("Background chat execution failed")
        finally:
            job.finishing = True
            try:
                if await finalize(cancelled):
                    events.publish('data: {"type":"done","aborted":true}\n\n')
                elif not cancelled and not failed and (is_suspended is None or not is_suspended()):
                    for event in terminal_events:
                        events.publish(event)
            except Exception:
                logger.exception("Background chat finalization failed")
            finally:
                if heartbeat:
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)
                if failed:
                    events.publish('data: {"type":"error","message":"请求处理失败，请查看会话状态。"}\n\n')
                events.finish()

    async def close(self) -> None:
        self._closing = True
        jobs = tuple(self._jobs.values())
        if not jobs:
            return
        _, pending = await asyncio.wait({job.task for job in jobs}, timeout=5)
        for job in jobs:
            if job.task in pending:
                job.cancel(stopping=True)
        await asyncio.gather(*pending, return_exceptions=True)


@asynccontextmanager
async def chat_execution_lifespan(app: FastAPI, recover=None):
    execution = ChatExecution()
    app.state.chat_execution = execution
    recovery = asyncio.create_task(recover(app, execution)) if recover is not None else None
    try:
        yield
    finally:
        if recovery:
            recovery.cancel()
            done, pending = await asyncio.wait(
                {recovery}, timeout=RECOVERY_STOP_TIMEOUT_SECONDS,
            )
            if pending:
                logger.warning(
                    "Chat recovery task did not stop within %.1f seconds",
                    RECOVERY_STOP_TIMEOUT_SECONDS,
                )
            for task in done:
                _consume_task_result(task)
            for task in pending:
                task.add_done_callback(_consume_task_result)
        await execution.close()
