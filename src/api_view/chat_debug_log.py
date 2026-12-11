"""Opt-in asynchronous and bounded summaries for chat-stream diagnostics."""

from __future__ import annotations

import json
import logging
import os
import queue
import tempfile
import threading
from collections.abc import Mapping
from contextlib import asynccontextmanager
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path
from typing import Any


_DEFAULT_PATH = Path(tempfile.gettempdir()) / "deepagent_debug" / "chat-stream.log"
_DEFAULT_MAX_BYTES = 10 * 1024 * 1024
_DEFAULT_BACKUP_COUNT = 3
_DEFAULT_QUEUE_SIZE = 2048
_MAX_STRING = 160
_MAX_ITEMS = 20
_CONTENT_KEY_PARTS = (
    "message", "content", "text", "args", "result", "prompt", "response", "query",
    "preview", "secret", "token", "password",
)

logger = logging.getLogger(__name__)
_active_writer: "_AsyncDebugWriter | None" = None
_active_users = 0
_active_lock = threading.Lock()


class _DroppingQueueHandler(QueueHandler):
    def __init__(self, target: queue.Queue):
        super().__init__(target)
        self._dropped = 0
        self._dropped_lock = threading.Lock()

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            self.note_dropped()

    def note_dropped(self) -> None:
        with self._dropped_lock:
            self._dropped += 1

    def take_dropped(self) -> int:
        with self._dropped_lock:
            dropped, self._dropped = self._dropped, 0
        return dropped


class _AsyncDebugWriter:
    def __init__(
        self, path: Path, *, max_bytes: int = _DEFAULT_MAX_BYTES,
        backup_count: int = _DEFAULT_BACKUP_COUNT, queue_size: int = _DEFAULT_QUEUE_SIZE,
    ) -> None:
        if max_bytes < 1 or backup_count < 0 or queue_size < 1:
            raise ValueError("Invalid chat debug log bounds")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.queue: queue.Queue = queue.Queue(maxsize=queue_size)
        self.file_handler = RotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8", delay=True,
        )
        self.file_handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S",
        ))
        self.queue_handler = _DroppingQueueHandler(self.queue)
        self.logger = logging.Logger(f"api_view.chat_debug.{id(self)}", level=logging.INFO)
        self.logger.propagate = False
        self.logger.addHandler(self.queue_handler)
        self.listener: QueueListener | None = None

    def start(self) -> None:
        self.listener = QueueListener(
            self.queue, self.file_handler, respect_handler_level=True,
        )
        self.listener.start()

    def stop(self) -> None:
        self.logger.removeHandler(self.queue_handler)
        if self.listener is not None:
            self.listener.stop()
            self.listener = None
        dropped = self.queue_handler.take_dropped()
        if dropped:
            marker = logging.LogRecord(
                self.logger.name, logging.WARNING, __file__, 0,
                '{"event":"DEBUG_LOG_DROPPED","dropped":%d}', (dropped,), None,
            )
            self.file_handler.handle(marker)
        self.file_handler.close()

    def note_dropped(self) -> None:
        self.queue_handler.note_dropped()

    def write(self, thread_id: str, event_type: str, data: Any, raw_token: Any = None) -> None:
        record = {
            "threadId": _bounded_text(thread_id),
            "event": _bounded_text(event_type),
            "data": _summarize_event_data(data),
        }
        if raw_token is not None:
            record["token"] = _summarize_token(raw_token)
        self.logger.info("%s", json.dumps(
            record, ensure_ascii=False, separators=(",", ":"), default=_json_default,
        ))


def _json_default(value: Any) -> dict[str, str]:
    return {"type": type(value).__name__}


def _enabled() -> bool:
    return os.getenv("AGENT_DEBUG_LOG_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _bounded_text(value: Any, maximum: int = _MAX_STRING) -> str:
    text = str(value)
    return text if len(text) <= maximum else text[:maximum] + "…"


def _content_summary(value: Any) -> dict[str, Any] | int | str:
    if isinstance(value, (str, bytes, bytearray)):
        return {"chars": len(value)}
    if isinstance(value, Mapping):
        return {"fields": len(value)}
    if isinstance(value, (list, tuple, set)):
        return {"items": len(value)}
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return {"type": type(value).__name__}


def _summarize_event_data(value: Any, *, depth: int = 0) -> Any:
    if depth > 3:
        return {"type": type(value).__name__}
    if isinstance(value, Mapping):
        result = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_ITEMS:
                result["omittedFields"] = len(value) - index
                break
            name = _bounded_text(key, 64)
            normalized = name.lower()
            if any(part in normalized for part in _CONTENT_KEY_PARTS):
                result[name] = _content_summary(item)
            else:
                result[name] = _summarize_event_data(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        summarized = [_summarize_event_data(item, depth=depth + 1) for item in items[:_MAX_ITEMS]]
        if len(items) > _MAX_ITEMS:
            summarized.append({"omittedItems": len(items) - _MAX_ITEMS})
        return summarized
    if isinstance(value, str):
        return _bounded_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return {"type": type(value).__name__}


def _field(item, key, default=None):
    return item.get(key, default) if isinstance(item, Mapping) else getattr(item, key, default)


def _summarize_token(token: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "type": _bounded_text(_field(token, "type") or ""),
        "name": _bounded_text(_field(token, "name") or ""),
        "id": _bounded_text(_field(token, "id") or ""),
    }
    content = _field(token, "content")
    if content is not None:
        result["content"] = _content_summary(content)
    chunks = _field(token, "tool_call_chunks") or []
    if chunks:
        tools = []
        for chunk in chunks[:_MAX_ITEMS]:
            tools.append({
                "name": _bounded_text(_field(chunk, "name") or ""),
                "id": _bounded_text(_field(chunk, "id") or ""),
                "index": _field(chunk, "index"),
                "args": _content_summary(_field(chunk, "args") or ""),
            })
        result["toolCallChunks"] = tools
    return result


@asynccontextmanager
async def chat_debug_logging(
    path: str | Path | None = None, *, max_bytes: int = _DEFAULT_MAX_BYTES,
    backup_count: int = _DEFAULT_BACKUP_COUNT,
):
    global _active_writer, _active_users
    if not _enabled():
        yield
        return
    configured = path or os.getenv("AGENT_DEBUG_LOG_PATH", "").strip() or _DEFAULT_PATH
    attached = False
    with _active_lock:
        if _active_writer is not None:
            _active_users += 1
            attached = True
        else:
            writer = None
            try:
                writer = _AsyncDebugWriter(
                    Path(configured), max_bytes=max_bytes, backup_count=backup_count,
                )
                writer.start()
            except Exception:
                logger.exception("Chat debug logging is unavailable; continuing without it")
                if writer is not None:
                    try:
                        writer.stop()
                    except Exception:
                        logger.exception("Incomplete chat debug logging setup could not be cleaned up")
            else:
                _active_writer = writer
                _active_users = 1
                attached = True
    if not attached:
        yield
        return
    try:
        yield
    finally:
        writer = None
        with _active_lock:
            _active_users = max(0, _active_users - 1)
            if _active_users == 0:
                writer, _active_writer = _active_writer, None
        if writer is not None:
            try:
                writer.stop()
            except Exception:
                logger.exception("Chat debug logging could not shut down cleanly")


def write_debug_log(thread_id: str, event_type: str, data: Any, raw_token: Any = None) -> None:
    """Enqueue a summary without touching disk on the request event loop."""
    writer = _active_writer
    if writer is None:
        return
    try:
        writer.write(thread_id, event_type, data, raw_token)
    except Exception:
        writer.note_dropped()
