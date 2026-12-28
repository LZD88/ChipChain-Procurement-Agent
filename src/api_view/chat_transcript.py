"""Per-turn LangGraph message conversion. No database, graph or HTTP ownership."""
from __future__ import annotations

import re
from uuid import uuid4

from agent.diagnostics import RequestDiagnostic
from api_view.chat_debug_log import write_debug_log
from api_view.chat_stream_support import (
    current_subagent_name, extract_content_from_token, extract_subagent_name,
    parse_task_subagent_type, serialize_tool_result,
)
from api_view.observability import StreamObservation


class ChatTranscript:
    """Keep display history and outgoing events in sync, including parallel tool calls."""

    def __init__(self, thread_id: str, observation: StreamObservation, diagnostic: RequestDiagnostic | None):
        self.thread_id = thread_id
        self.observation = observation
        self.diagnostic = diagnostic
        self.messages: list[dict] = []
        self.content = ""
        self._tools: dict[str, dict] = {}
        self._by_index: dict[tuple, str] = {}
        self._tasks: dict[str, str] = {}

    def start(self, history: list[dict], message: str | None, *, resume: bool) -> None:
        self.messages = list(history)
        if resume:
            return
        last = self.messages[-1] if self.messages else {}
        if last.get("role") != "user" or last.get("content") != message:
            self.messages.append({"id": f"user-{uuid4()}", "role": "user", "content": message})

    def feed(self, chunk: dict) -> list[dict]:
        """Apply a complete chunk before exposing it to a disconnecting consumer."""
        token, _ = chunk["data"]
        kind = getattr(token, "type", None)
        if kind not in {"ai", "AIMessageChunk", "tool", "ToolMessageChunk"}:
            return []
        namespace = tuple(chunk.get("ns", ()))
        source = "main"
        if any(segment.startswith("tools:") for segment in namespace):
            source = current_subagent_name(list(self._tasks.values())) or extract_subagent_name(namespace)
        write_debug_log(self.thread_id, "RAW_CHUNK", {"ns": list(namespace), "source": source}, raw_token=token)
        events = []
        calls = getattr(token, "tool_call_chunks", None)
        for part in calls or ():
            events.extend(self._tool_part(part, namespace, source))
        result = kind in {"tool", "ToolMessageChunk"}
        if result:
            events.extend(self._tool_result(token, source))
        text = extract_content_from_token(token)
        self.observation.token(token, text or "")
        if text and not calls and not result:
            self._append_text(text, source)
            events.append({"type": "token", "content": text, "source": source})
        return events

    def _tool_part(self, part: dict, namespace: tuple, source: str) -> list[dict]:
        events = []
        index = (namespace, part.get("index"))
        call_id = part.get("id")
        if part.get("name"):
            call_id = call_id or str(uuid4())
            if part.get("index") is not None:
                self._by_index[index] = call_id
            tool = {"id": call_id, "role": "tool", "tool_name": part["name"], "args": "",
                    "text": "", "images": [], "source": source, "tool_status": "calling"}
            self._tools[call_id] = tool
            self.messages.append(tool)
            self.observation.tool(part["name"], "started")
            write_debug_log(self.thread_id, "TOOL_START", {
                "name": part["name"], "source": source, "active_tools": len(self._tools),
            })
            events.append({"type": "tool_start", "tool_call_id": call_id,
                           "tool_name": part["name"], "source": source})
        if args := part.get("args"):
            call_id = call_id or self._by_index.get(index, "")
            tool = self._tools.get(call_id)
            if tool:
                tool["args"] += args
                if tool["tool_name"] == "task" and call_id not in self._tasks:
                    name = parse_task_subagent_type(tool["args"])
                    if name:
                        self._tasks[call_id] = name
            events.append({"type": "tool_args", "tool_call_id": call_id, "args": args, "source": source})
        return events

    def _tool_result(self, token, source: str) -> list[dict]:
        result = serialize_tool_result(getattr(token, "content", ""))
        if self.diagnostic:
            decision = re.search(r'"decisionId"\s*:\s*"(DEC-[A-Za-z0-9_-]+)"', result["text"])
            order = re.search(r'"orderId"\s*:\s*"?(\d+)', result["text"])
            if decision:
                self.diagnostic.link("decisionId", decision.group(1))
            if order:
                self.diagnostic.link("orderId", order.group(1))
        call_id = getattr(token, "tool_call_id", "")
        name = getattr(token, "name", "未知工具")
        self._tasks.pop(call_id, None)
        tool = self._tools.get(call_id)
        if tool is None:
            # A resumed graph can finish a tool started before the checkpoint.
            tool = next((m for m in reversed(self.messages)
                         if m.get("role") == "tool" and m.get("id") == call_id), None)
        if tool is not None:
            tool.update(result, tool_status="done")
        write_debug_log(self.thread_id, "TOOL_RESULT", {
            "tool_name": name, "tool_id": call_id, "text_preview": result["text"][:300],
            "images_count": len(result["images"]), "source": source, "active_tools": len(self._tools),
        })
        self.observation.tool(name, "success")
        identity = {"tool_name": name, "tool_call_id": call_id, "source": source}
        return [{"type": "tool_result", **identity, **result}, {"type": "tool_end", **identity}]

    def _append_text(self, text: str, source: str) -> None:
        if self.diagnostic and source == "main":
            self.diagnostic.answer()
        self.content += text
        write_debug_log(self.thread_id, "TOKEN", {"content": text[:200], "source": source})
        last = self.messages[-1] if self.messages else {}
        request_id = self.diagnostic.request_id if self.diagnostic else None
        if last.get("role") == "assistant" and (not self.diagnostic or last.get("requestId") == request_id):
            last["content"] += text
            last["source"] = source
        else:
            self.messages.append({"id": f"assistant-{uuid4()}", "role": "assistant",
                                  "content": text, "requestId": request_id, "source": source})

    def finish_tools(self, status: str) -> None:
        for item in self.messages:
            if item.get("role") == "tool" and item.get("tool_status") == "calling":
                item["tool_status"] = status

    def cleaned(self) -> list[dict]:
        return [item for item in self.messages if item.get("role") != "assistant" or item.get("content")]
