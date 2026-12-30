"""Durable terminal states for chat and approval streams."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from uuid import uuid4

import anyio

from agent.chat_runs import ChatRunOutcome
from agent.decision_repository import DecisionRepository
from api_view.chat_approval import record_hitl_approval_requests
from api_view.chat_debug_log import write_debug_log
from api_view.chat_run_state import _ActiveChatRun
from api_view.chat_stream_support import AgentIdleTimeout
from api_view.chat_transcript import ChatTranscript


@dataclass
class ChatCompletion:
    transcript: ChatTranscript
    run: _ActiveChatRun | None
    save_history: Callable[[str, list], Awaitable[bool]]

    async def _store(self, outcome: ChatRunOutcome, messages: list[dict]) -> bool:
        thread_id = self.transcript.thread_id
        if self.run:
            return await self.run.store_result(thread_id, messages, outcome)
        return await self.save_history(thread_id, messages)

    def _finish(self, outcome: ChatRunOutcome) -> None:
        self.transcript.observation.finish("failure" if outcome == "partial" else outcome)
        if self.run:
            self.run.outcome = outcome

    async def complete(self, *, interrupted: bool = False) -> dict:
        history = self.transcript
        history.finish_tools("done")
        messages = history.cleaned()
        outcome = "interrupted" if interrupted else "success"
        saved = await self._store(outcome, messages)
        if self.run and not saved:
            raise RuntimeError("待确认消息保存失败，请查看会话状态。" if interrupted else "回复保存失败，请查看会话状态。")
        write_debug_log(history.thread_id, "SAVE_DISPLAY_INTERRUPT" if interrupted else "SAVE_DISPLAY", {
            "thread_id": history.thread_id, "message_count": len(messages),
        })
        self._finish(outcome)
        event = {"type": "done", "thread_id": history.thread_id, "content": history.content}
        if interrupted:
            event["interrupted"] = True
        else:
            write_debug_log(history.thread_id, "STREAM_DONE", {
                "thread_id": history.thread_id, "total_content_len": len(history.content),
            })
        return event

    async def interrupt(self, events: AsyncIterator, interrupts, repository: DecisionRepository,
                        *, user_id: str, prompt_metadata: dict | None) -> list[dict]:
        """Expose approval controls only after checkpoint, evidence and history are durable."""
        try:
            async with asyncio.timeout(15):
                async for _ in events:
                    pass
        except TimeoutError as exc:
            raise RuntimeError("待确认事项保存超时，请重新打开会话核对状态。") from exc

        thread_id = self.transcript.thread_id
        write_debug_log(thread_id, "INTERRUPT_DETECTED", {"count": len(interrupts)})
        pending = []
        for item in interrupts:
            value = item.value
            event = {"type": "interrupt", "thread_id": thread_id}
            if isinstance(value, dict) and "action_requests" in value:
                actions = [dict(action) for action in value["action_requests"]]
                await record_hitl_approval_requests(
                    repository, thread_id=thread_id, user_id=user_id,
                    action_requests=actions, prompt_metadata=prompt_metadata, interrupt_id=getattr(item, "id", None),
                )
                event.update(interrupt_type="hitl_approval", action_requests=actions,
                             review_configs=value.get("review_configs", []))
                write_debug_log(thread_id, "INTERRUPT_HITL", {"actions": [a["name"] for a in actions]})
            elif isinstance(value, dict) and value.get("type") == "order_info_request":
                event.update(interrupt_type="order_info_supplement", missing_fields=value["missing_fields"],
                             collected_data=value["collected_data"])
                write_debug_log(thread_id, "INTERRUPT_SUPPLEMENT", {"missing_fields": value["missing_fields"]})
            else:
                event.update(interrupt_type="unknown", interrupt_value=str(value)[:2000])
            pending.append(event)
        pending.append(await self.complete(interrupted=True))
        return pending

    async def cancel(self) -> None:
        if self.run and not self.run.suspended and self.transcript.messages:
            self.transcript.finish_tools("ended")
            with anyio.move_on_after(3, shield=True):
                await self._store("cancelled", self.transcript.messages)

    async def fail(self, error: Exception) -> dict:
        history = self.transcript
        if isinstance(error, AgentIdleTimeout):
            has_tool = any(m.get("role") == "tool" and m.get("tool_status") == "done" and
                           (m.get("text") or m.get("images")) for m in history.messages)
            if history.content.strip() or has_tool:
                return await self._partial(has_tool)
        if history.messages:
            await self._store("failure", history.messages)
        write_debug_log(history.thread_id, "STREAM_ERROR", {"error": str(error)})
        self._finish("failure")
        return {"type": "error", "message": str(error) or "请求处理失败，请稍后重试。"}

    async def _partial(self, has_tool: bool) -> dict:
        # A completed write must remain visible if the model's final summary stalls.
        history = self.transcript
        history.finish_tools("ended")
        notice = ("\n\n> 本轮已取得的结果已保存，但最终总结生成超时。"
                  "请先核对上方工具结果或决策证据；涉及写操作时不要直接重复提交。")
        history.messages.append({"id": f"assistant-{uuid4()}", "role": "assistant",
                                 "content": notice.strip(), "source": "system"})
        saved = await self._store("partial", history.cleaned())
        write_debug_log(history.thread_id, "STREAM_PARTIAL_TIMEOUT", {
            "thread_id": history.thread_id, "content_len": len(history.content), "has_completed_tool": has_tool,
        })
        if self.run and not saved:
            self._finish("failure")
            return {"type": "error", "message": "回复保存失败，请查看会话状态。"}
        self._finish("partial")
        return {"type": "done", "thread_id": history.thread_id, "content": history.content.rstrip() + notice,
                "partial": True, "reason": "idle_timeout"}
