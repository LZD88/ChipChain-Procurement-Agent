"""Recover interrupted chat runs without blocking the HTTP lifespan."""

import asyncio
import logging
import uuid
from contextlib import aclosing
from typing import AsyncGenerator

from fastapi import FastAPI

from agent.chat_runs import ChatRunOutcome, ChatRunRepository, RecoveryClaim
from agent.decision_repository import DecisionRepository
from agent.diagnostics import CURRENT_DIAGNOSTIC, RequestDiagnostic
from agent.mysql_storage import MySQLStorage
from agent.prompt_releases.repository import PromptRepository
from agent.prompt_releases.usage import CURRENT_USAGE
from api_view.chat_approval import approval_action_identity, record_hitl_approval_requests
from api_view.chat_erp_recovery import recover_erp_outcome
from api_view.chat_execution import ChatExecution
from api_view.chat_run_state import _ActiveChatRun

logger = logging.getLogger(__name__)


class ChatRecovery:
    def __init__(self, storage: MySQLStorage, loader, prepare_send, prepare_resume, start_chat_job, track_preflight):
        self.storage = storage
        self.loader = loader
        self.prepare_send = prepare_send
        self.prepare_resume = prepare_resume
        self.start_chat_job = start_chat_job
        self.track_preflight = track_preflight

    async def _recover_started_chat(self, claim: RecoveryClaim, run: _ActiveChatRun) -> ChatRunOutcome:
        if claim.result_status is not None and not (claim.run.kind == "resume" and claim.result_status == "failure"):
            return claim.result_status
        thread_id = claim.run.thread_id
        if not thread_id or not claim.diagnostic_id or claim.execution_phase != "started":
            return "needs_review"
        if not await self.storage.thread_belongs_to(thread_id, run.user_id):
            return "needs_review"

        interrupts = await self.loader.get_pending_interrupts(thread_id, request_id=str(run.request_id))
        if interrupts and all(isinstance(item.value, dict) for item in interrupts):
            for item in interrupts:
                actions = item.value.get("action_requests")
                if actions:
                    if not isinstance(actions, list) or not all(
                        isinstance(action, dict) and approval_action_identity(action, thread_id, index)
                        for index, action in enumerate(actions)
                    ):
                        return "needs_review"
                    await record_hitl_approval_requests(
                        DecisionRepository(self.storage), thread_id=thread_id, user_id=run.user_id,
                        action_requests=[dict(a) for a in actions], interrupt_id=getattr(item, "id", None),
                    )
                elif item.value.get("type") != "order_info_request":
                    return "needs_review"
            return "interrupted"

        if claim.run.kind == "resume":
            order = await recover_erp_outcome(
                self.storage, user_id=run.user_id, thread_id=thread_id, diagnostic_id=claim.diagnostic_id,
            )
            if order and order.status == "success":
                messages = list(await self.storage.get_display_messages(thread_id) or [])
                messages.append({
                    "id": f"recovered-{run.request_id}", "role": "assistant", "source": "system",
                    "requestId": run.diagnostic_id,
                    "content": f"服务恢复后已核对原采购单 {order.order_number}（订单 ID {order.order_id}）。",
                })
                if await run.store_result(thread_id, messages, "success"):
                    diagnostic = CURRENT_DIAGNOSTIC.get()
                    if diagnostic:
                        diagnostic.link("decisionId", order.decision_id)
                        diagnostic.link("orderId", order.order_id)
                    return "success"
        return "needs_review"

    async def _recovered_chat_stream(self, claim: RecoveryClaim, run: _ActiveChatRun) -> AsyncGenerator[str, None]:
        prompt = PromptRepository(self.storage)
        admission = {"requestId": claim.prompt_request_id} if claim.prompt_request_id else None
        async with self.track_preflight(run, detached=True):
            if claim.execution_phase != "preflight" or claim.payload is None:
                try:
                    outcome = await self._recover_started_chat(claim, run)
                except Exception:
                    logger.exception("Unable to verify a previously started chat job")
                    outcome = "needs_review"
                if admission:
                    sample_outcome = outcome if outcome in {"success", "interrupted"} else "failure"
                    await prompt.finalize(admission, sample_outcome,
                                          {"reason": "chat_process_restart", "recoveredOutcome": outcome})
                run.outcome = outcome
                return

            if admission:
                await prompt.finalize(admission, "interrupted" if claim.run.kind == "resume" else "cancelled",
                                      {"reason": "chat_preflight_restart"})
            thread_id = claim.run.thread_id
            if ((claim.original_thread_id and claim.original_thread_id != thread_id)
                    or (claim.diagnostic_id and thread_id is None)):
                run.outcome = "needs_review"
                return
            if claim.run.kind == "resume":
                if not thread_id or not claim.checkpoint_id:
                    run.outcome = "needs_review"
                    return
                stream, _ = await self.prepare_resume(thread_id, claim.payload, run.user_id, run)
            else:
                stream, _ = await self.prepare_send(
                    claim.payload["message"], thread_id, claim.payload.get("project_id"), run.user_id, run,
                )
            async with aclosing(stream):
                async for event in stream:
                    yield event

    async def _recover_chat_batch(self, execution: ChatExecution, app: FastAPI | None = None) -> int:
        repo = ChatRunRepository(self.storage)
        lease_token = uuid.uuid4()
        capacity = execution.recovery_capacity()
        if not capacity:
            return 0
        claims = await repo.take_expired(lease_token=lease_token, limit=capacity)
        for claim in claims:
            diagnostic = RequestDiagnostic()
            diagnostic.request_id = claim.diagnostic_id or diagnostic.request_id
            diagnostic.owner = claim.user_id
            diagnostic.thread_id = claim.run.thread_id
            run = _ActiveChatRun(claim.user_id, claim.run.request_id, repo, lease_token,
                                 diagnostic.request_id, claim.checkpoint_id)
            writer = getattr(app.state, "diagnostic_store", None) if app else None

            async def finish_recovered_diagnostic(current=diagnostic, sink=writer):
                if sink:
                    pending = sink.submit(current.finish())
                    if pending is not None:
                        await asyncio.shield(pending)

            diagnostic_token = CURRENT_DIAGNOSTIC.set(diagnostic)
            usage_token = CURRENT_USAGE.set(diagnostic.usage)
            try:
                events = self.start_chat_job(
                    execution, self._recovered_chat_stream(claim, run), run, finish_diagnostic=finish_recovered_diagnostic,
                    recovering=True,
                )
                events.disconnect()
            except RuntimeError:
                logger.exception("Unable to start a recovered chat job")
            finally:
                CURRENT_USAGE.reset(usage_token)
                CURRENT_DIAGNOSTIC.reset(diagnostic_token)
        return len(claims)

    async def run_forever(self, app: FastAPI, execution: ChatExecution) -> None:
        while True:
            try:
                await self._recover_chat_batch(execution, app)
            except Exception:
                logger.exception("Unable to recover interrupted chat jobs")
            await asyncio.sleep(5)
