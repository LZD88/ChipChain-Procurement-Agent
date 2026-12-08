"""Read sidebar metadata without loading each conversation's message bodies."""

from collections.abc import Callable
from datetime import datetime, timezone
import logging
from typing import TYPE_CHECKING, Any

from agent.schema import Session, SessionListResponse

if TYPE_CHECKING:
    from agent.mysql_storage import MySQLStorage

logger = logging.getLogger(__name__)


CHECKPOINT_SUMMARY_DDL = """
CREATE TABLE IF NOT EXISTS session_checkpoint_summaries (
    thread_id VARCHAR(150) NOT NULL PRIMARY KEY,
    checkpoint_id VARCHAR(150) NOT NULL,
    preview VARCHAR(51) NOT NULL,
    message_count INT UNSIGNED NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    FOREIGN KEY (thread_id) REFERENCES chat_threads(thread_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
"""

_ACTIVE_SESSIONS = """
    SELECT t.*, COALESCE(display.updated_at, c.updated_at) AS updated_at,
           display.updated_at IS NOT NULL AS has_display,
           c.preview, c.message_count
    FROM chat_threads AS t
    LEFT JOIN LATERAL (
        SELECT MAX(m.updated_at) AS updated_at
        FROM session_display_messages AS m
        WHERE m.thread_id = t.thread_id
    ) AS display ON TRUE
    LEFT JOIN session_checkpoint_summaries AS c
        ON c.thread_id = t.thread_id AND c.message_count > 0
    WHERE t.user_id = %s AND (display.updated_at IS NOT NULL OR c.thread_id IS NOT NULL)
"""


def _title(preview: str | None) -> str:
    if not preview:
        return "新会话"
    return preview[:50] + ("..." if len(preview) > 50 else "")


async def _refresh_checkpoint_summaries(
    storage: "MySQLStorage", user_id: str, serialize_messages: Callable[[list[Any]], list[dict]],
) -> None:
    # Checkpoint messages are SDK-serialized blobs. Decode only legacy conversations
    # that have no display rows and whose latest checkpoint has not been summarized.
    after = ""
    while True:
        async with storage.cursor() as cur:
            await cur.execute(
                """
                SELECT t.thread_id, latest.checkpoint_id, latest.checkpoint_at, t.created_at
                FROM chat_threads AS t
                JOIN LATERAL (
                    SELECT checkpoint_id, JSON_UNQUOTE(JSON_EXTRACT(checkpoint, '$.ts')) AS checkpoint_at
                    FROM checkpoints
                    WHERE thread_id = t.thread_id AND checkpoint_ns = ''
                      AND checkpoint_ns_hash = UNHEX(MD5(''))
                    ORDER BY checkpoint_id DESC LIMIT 1
                ) AS latest ON TRUE
                LEFT JOIN session_checkpoint_summaries AS c ON c.thread_id = t.thread_id
                WHERE t.user_id = %s AND t.thread_id > %s
                  AND NOT EXISTS (SELECT 1 FROM session_display_messages AS m WHERE m.thread_id = t.thread_id)
                  AND NOT (c.checkpoint_id <=> latest.checkpoint_id)
                ORDER BY t.thread_id LIMIT 32
                """,
                (user_id, after),
            )
            legacy = await cur.fetchall()
        if not legacy:
            break

        for row in legacy:
            thread_id, checkpoint_id = row["thread_id"], row["checkpoint_id"]
            try:
                checkpoint = await storage.checkpointer.aget_tuple({
                    "configurable": {"thread_id": thread_id, "checkpoint_id": checkpoint_id},
                })
                if checkpoint is None:
                    continue
                messages = serialize_messages(checkpoint.checkpoint["channel_values"].get("messages", []))
                preview = next((item.get("content") or "" for item in messages if item.get("role") == "user"), "")
                updated_at = row["created_at"]
                if timestamp := row["checkpoint_at"]:
                    updated_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                    if updated_at.tzinfo is not None:
                        updated_at = updated_at.astimezone(timezone.utc).replace(tzinfo=None)
            except Exception:
                logger.warning("无法汇总旧会话：thread=%s", thread_id, exc_info=True)
                continue

            async with storage.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO session_checkpoint_summaries(thread_id, checkpoint_id, preview, message_count, updated_at)
                    SELECT incoming.* FROM (
                        SELECT t.thread_id, %s AS new_id, %s AS new_preview,
                               %s AS new_count, %s AS new_updated_at
                        FROM chat_threads AS t WHERE t.thread_id = %s AND t.user_id = %s
                    ) AS incoming
                    ON DUPLICATE KEY UPDATE
                        preview = IF(checkpoint_id < new_id, new_preview, preview),
                        message_count = IF(checkpoint_id < new_id, new_count, message_count),
                        updated_at = IF(checkpoint_id < new_id, new_updated_at, updated_at),
                        checkpoint_id = GREATEST(checkpoint_id, new_id)
                    """,
                    (checkpoint_id, preview[:51], len(messages), updated_at, thread_id, user_id),
                )
        after = legacy[-1]["thread_id"]


async def list_sessions(
    storage: "MySQLStorage", user_id: str, *, page: int, limit: int,
    serialize_messages: Callable[[list[Any]], list[dict]],
) -> SessionListResponse:
    await _refresh_checkpoint_summaries(storage, user_id, serialize_messages)
    offset = min((page - 1) * limit, (1 << 64) - 1)
    async with storage.cursor() as cur:
        await cur.execute(
            f"""
            WITH active AS ({_ACTIVE_SESSIONS}), page_rows AS (
                SELECT * FROM active
                ORDER BY pinned DESC, updated_at DESC, thread_id DESC LIMIT %s OFFSET %s
            ), totals AS (SELECT COUNT(*) AS total FROM active)
            SELECT p.thread_id, p.custom_title, p.created_at, p.updated_at, p.project_id, p.pinned,
                   CASE WHEN p.has_display THEN (
                       SELECT CASE WHEN JSON_TYPE(JSON_EXTRACT(m.message, '$.content')) = 'NULL'
                               THEN NULL ELSE LEFT(JSON_UNQUOTE(JSON_EXTRACT(m.message, '$.content')), 51) END
                       FROM session_display_messages AS m
                       WHERE m.thread_id = p.thread_id
                         AND JSON_EXTRACT(m.message, '$.role') = 'user'
                       ORDER BY m.message_index LIMIT 1
                   ) ELSE p.preview END AS preview,
                   CASE WHEN p.has_display THEN (
                       SELECT COUNT(*) FROM session_display_messages AS m WHERE m.thread_id = p.thread_id
                   ) ELSE p.message_count END AS message_count,
                   totals.total
            FROM totals LEFT JOIN page_rows AS p ON TRUE
            ORDER BY p.pinned DESC, p.updated_at DESC, p.thread_id DESC
            """,
            (user_id, limit, offset),
        )
        rows = await cur.fetchall()

    sessions = [
        Session(
            thread_id=row["thread_id"],
            title=row["custom_title"] or _title(row["preview"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"].replace(tzinfo=timezone.utc),
            message_count=row["message_count"],
            project_id=row["project_id"],
            pinned=bool(row["pinned"]),
        )
        for row in rows if row["thread_id"] is not None
    ]
    return SessionListResponse(sessions=sessions, total=rows[0]["total"], page=page, limit=limit)
