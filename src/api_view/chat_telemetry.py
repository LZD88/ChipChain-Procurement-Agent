"""One observation, model snapshot and usage recorder per chat turn."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import cached_property
from uuid import uuid4

import anyio

from agent.diagnostics import CURRENT_DIAGNOSTIC, DIAGNOSTIC_WRITES, RequestDiagnostic
from agent.platform.runtime import pin_configuration, reset_configuration, runtime_configuration
from agent.platform.telemetry import langfuse_integration
from agent.prompt_releases.repository import PromptRepository
from agent.prompt_releases.usage import CURRENT_USAGE, UsageRecorder
from agent.request_tasks import task_type
from api_view.chat_transcript import ChatTranscript
from api_view.observability import StreamObservation


@dataclass
class ChatTelemetry:
    observation: StreamObservation
    usage: UsageRecorder
    diagnostic: RequestDiagnostic | None

    @cached_property
    def summary(self) -> dict:
        return self.usage.result()

    def route(self, mode: str, message: str | None) -> None:
        self.observation.route = mode
        if self.diagnostic:
            resume = self.observation.endpoint == "resume"
            self.diagnostic.route = "resume" if resume else mode
            self.diagnostic.task_type = task_type(message, mode, resume=resume)


@asynccontextmanager
async def observe_chat(*, storage, config: dict, thread_id: str, user_id: str, endpoint: str,
                       message: str | None, route: str, admission: dict | None, run):
    """Pin configuration even across stream yields and finalize on an early disconnect."""
    state = ChatTelemetry(StreamObservation(endpoint, route=route).start(),
                          CURRENT_USAGE.get() or UsageRecorder(), CURRENT_DIAGNOSTIC.get())
    token = pin_configuration()
    try:
        snapshot = runtime_configuration.snapshot()
        prompt = (admission or {}).get("snapshot")
        diagnostic = state.diagnostic
        state.route(route, message)
        callbacks = config.setdefault("callbacks", [])
        callbacks.append(state.usage)
        if diagnostic:
            diagnostic.thread_id = thread_id
            callbacks.append(diagnostic)
        metadata = config.setdefault("metadata", {})
        if admission:
            metadata.update(promptVersion=prompt.version if prompt else None,
                            promptFingerprint=prompt.fingerprint if prompt else None,
                            promptReleaseRevision=admission["revision"])
        if run:
            config.setdefault("configurable", {})["trace_id"] = run.diagnostic_id
            metadata["chatRunId"] = str(run.request_id)
        metadata.update(modelConfigRevision=snapshot.revision, modelConfigFingerprint=snapshot.fingerprint)
        request_id = ((admission or {}).get("requestId")
                      or (diagnostic.request_id if diagnostic else None) or str(uuid4()))
        trace = langfuse_integration.begin(
            name=f"chat.{endpoint}", request_id=request_id, thread_id=thread_id,
            user_id=user_id, bundle=prompt, metadata={**metadata, "route": route},
        )
        if trace.handler:
            callbacks.append(trace.handler)
        if diagnostic:
            diagnostic.link("langfuseTraceId", trace.trace_id)
            if admission:
                diagnostic.link("promptRequestId", admission["requestId"])
        transcript = ChatTranscript(thread_id, state.observation, diagnostic)
        try:
            yield state, transcript
        finally:
            state.observation.finish("cancelled")
            if diagnostic:
                diagnostic.outcome = state.observation.outcome
            await _finalize(state, trace, transcript.content, snapshot, admission, storage,
                            request_id=request_id, thread_id=thread_id, user_id=user_id,
                            message=message, suspended=bool(run and run.suspended))
    finally:
        if not state.observation.closed:
            state.observation.finish("failure")
        reset_configuration(token)


async def _finalize(state, trace, output, snapshot, admission, storage, *,
                    request_id, thread_id, user_id, message, suspended):
    outcome, route = state.observation.outcome, state.observation.route
    try:
        trace.finish(outcome, output=output, metadata={"route": route})
    except Exception:
        DIAGNOSTIC_WRITES.labels("trace_finalize_failed").inc()
    if suspended:
        return
    with anyio.move_on_after(5, shield=True) as scope:
        if admission:
            try:
                await PromptRepository(storage).finalize(admission, outcome, {
                    **state.summary, "route": route, "modelConfigRevision": snapshot.revision,
                    "modelConfigFingerprint": snapshot.fingerprint, "langfuseTraceId": trace.trace_id,
                })
            except Exception:
                DIAGNOSTIC_WRITES.labels("observation_finalize_failed").inc()
        if outcome == "failure" and message:
            try:
                from agent.evaluation.online_failures import record_online_failure
                prompt = (admission or {}).get("snapshot")
                await record_online_failure(
                    storage, request_id=request_id, owner=user_id, thread_id=thread_id, question=message,
                    route=route, prompt_version=prompt.version if prompt else None, trace_id=trace.trace_id,
                )
            except Exception as exc:
                logging.getLogger(__name__).warning("Online failure capture unavailable: %s", type(exc).__name__)
    if scope.cancel_called:
        DIAGNOSTIC_WRITES.labels("finalize_timeout").inc()
