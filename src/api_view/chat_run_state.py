"""Persistent active-run state and the streaming HTTP response wrapper."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncGenerator

import anyio
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from agent.chat_runs import ChatRunOutcome, ChatRunRepository
from agent.diagnostics import DIAGNOSTIC_WRITES
from api_view.auth import require_thread
from api_view.chat_execution import ChatEvents


@dataclass
class _ActiveChatRun:
    user_id: str
    request_id: uuid.UUID
    repository: ChatRunRepository
    lease_token: uuid.UUID
    diagnostic_id: str
    checkpoint_id: str | None = None
    outcome: ChatRunOutcome | None = None
    persisted: bool = False
    suspended: bool = False

    def suspend(self) -> None:
        self.suspended = True

    async def renew(self) -> bool:
        return self.persisted or await self.repository.renew_lease(
            self.user_id, self.request_id, lease_token=self.lease_token,
        )

    async def prepare_thread(self, thread_id: str, *, create_thread=False, project_id=None) -> None:
        if not await self.repository.prepare_thread(
            self.user_id, self.request_id, thread_id, lease_token=self.lease_token,
            diagnostic_id=self.diagnostic_id, create=create_thread, project_id=project_id,
        ):
            raise HTTPException(409, "请求已失去执行权，请查看最新状态。")

    async def attach_prompt(self, cur, request_id: str) -> bool:
        return await self.repository.attach_prompt(
            self.user_id, self.request_id, lease_token=self.lease_token, prompt_request_id=request_id, cur=cur,
        )

    async def start(self, thread_id: str) -> None:
        if not await self.repository.start(self.user_id, self.request_id, thread_id, lease_token=self.lease_token):
            await require_thread(thread_id, self.user_id)
            raise HTTPException(409, "当前会话已有请求执行，或本次请求已失去执行权。")

    async def store_result(self, thread_id: str, messages: list, outcome: ChatRunOutcome) -> bool:
        if self.suspended:
            return False
        try:
            return await self.repository.store_result(
                self.user_id, self.request_id, thread_id, messages, outcome, lease_token=self.lease_token,
            )
        except Exception:
            DIAGNOSTIC_WRITES.labels("chat_run_result_failed").inc()
            return False

    async def finish(self, outcome: ChatRunOutcome) -> None:
        if self.persisted or self.suspended:
            return
        self.outcome = self.outcome or outcome
        try:
            with anyio.fail_after(3, shield=True):
                self.persisted = await self.repository.finish(
                    self.user_id, self.request_id, self.outcome, lease_token=self.lease_token,
                )
        except Exception:
            DIAGNOSTIC_WRITES.labels("chat_run_finalize_failed").inc()
        else:
            if not self.persisted:
                DIAGNOSTIC_WRITES.labels("chat_run_finalize_lost_lease").inc()


class _ChatStreamingResponse(StreamingResponse):
    def __init__(self, stream: AsyncGenerator[str, None] | ChatEvents):
        super().__init__(stream, media_type="text/event-stream", headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        })

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if isinstance(self.body_iterator, ChatEvents):
                self.body_iterator.disconnect()


@asynccontextmanager
async def _track_preflight(run: _ActiveChatRun | None, *, detached=False):
    try:
        yield
    except asyncio.CancelledError:
        if run and not detached:
            run.suspend()
        raise
    except Exception:
        if run:
            await run.finish("failure")
        raise
