"""MySQL request claims for recoverable chat operations."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

import aiomysql

from agent.mysql_storage import MySQLStorage


ChatRunKind = Literal["chat", "resume"]
ChatRunOutcome = Literal["success", "interrupted", "partial", "failure", "cancelled", "needs_review"]
CHAT_RUN_LEASE_SECONDS = 60
_RUN_COLUMNS = "request_id, kind, thread_id, status, created_at, updated_at"
_SELECT_RUN = (
    f"SELECT {_RUN_COLUMNS}, request_hash "
    "FROM chat_runs WHERE user_id = %s AND request_id = %s"
)


class ChatRunConflict(ValueError):
    """The account already used this request ID for a different operation."""


class ChatRunThreadNotFound(ValueError):
    """The requested thread is unavailable to the account."""


class _ThreadPreparationLostLease(Exception):
    """Roll back thread creation if the lease no longer authorizes binding it."""


@dataclass(frozen=True)
class ChatRun:
    request_id: UUID
    kind: ChatRunKind
    thread_id: str | None
    status: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def _from_row(cls, row: dict) -> ChatRun:
        return cls(
            request_id=UUID(row["request_id"]),
            kind=row["kind"],
            thread_id=row["thread_id"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


@dataclass(frozen=True)
class RecoveryClaim:
    run: ChatRun
    user_id: str
    execution_phase: str | None
    payload: dict | None = field(repr=False)
    original_thread_id: str | None
    diagnostic_id: str | None
    prompt_request_id: str | None
    checkpoint_id: str | None
    result_status: ChatRunOutcome | None

    @classmethod
    def _from_row(cls, row: dict) -> RecoveryClaim:
        saved = row["recovery_input"]
        private = json.loads(saved) if saved is not None else None
        original_thread_id, payload = (private[1], private[2]) if private else (None, None)
        return cls(
            run=ChatRun._from_row(row), user_id=row["user_id"], execution_phase=row["execution_phase"],
            payload=payload, original_thread_id=original_thread_id, diagnostic_id=row["diagnostic_id"],
            prompt_request_id=row["prompt_request_id"],
            checkpoint_id=private[3] if private and len(private) > 3 else None,
            result_status=row["result_status"],
        )


class ChatRunRepository:
    def __init__(self, storage: MySQLStorage) -> None:
        self.storage = storage

    async def claim(
        self,
        user_id: str,
        request_id: UUID,
        kind: ChatRunKind,
        payload: dict,
        *,
        lease_token: UUID,
        thread_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> tuple[ChatRun, bool]:
        """Return the stored run and whether this caller created it."""
        canonical_input = json.dumps(
            [kind, thread_id, payload], sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        request_hash = hashlib.sha256(canonical_input.encode("ascii")).hexdigest()
        recovery_input = json.dumps([kind, thread_id, payload, checkpoint_id], separators=(",", ":"), allow_nan=False)
        key = (user_id, str(request_id))
        token = str(lease_token)
        async with self.storage.cursor(transaction=True) as cur:
            thread_available = True
            if thread_id is not None:
                await cur.execute(
                    "SELECT 1 FROM chat_threads WHERE thread_id = %s AND user_id = %s FOR SHARE",
                    (thread_id, user_id),
                )
                thread_available = await cur.fetchone() is not None

            created = False
            if thread_available:
                try:
                    await cur.execute(
                        "INSERT INTO chat_runs (user_id, request_id, kind, thread_id, request_hash, "
                        "status, created_at, updated_at, execution_phase, lease_token, lease_expires_at, recovery_input) "
                        "VALUES (%s, %s, %s, %s, %s, 'claimed', UTC_TIMESTAMP(6), UTC_TIMESTAMP(6), "
                        "'preflight', %s, TIMESTAMPADD(SECOND, %s, UTC_TIMESTAMP(6)), %s)",
                        (*key, kind, thread_id, request_hash, token, CHAT_RUN_LEASE_SECONDS, recovery_input),
                    )
                except aiomysql.IntegrityError as exc:
                    if exc.args[0] != 1062:
                        raise
                else:
                    created = True

            # A deleted thread still has a request record owned by the original account.
            await cur.execute(_SELECT_RUN + " FOR SHARE", key)
            row = await cur.fetchone()
            if row is None:
                if not thread_available:
                    raise ChatRunThreadNotFound("会话不存在或不属于当前用户")
                raise ChatRunConflict("该请求编号的运行记录已失效")
            if row["request_hash"] != request_hash:
                raise ChatRunConflict("该请求编号已用于不同的操作")
            return ChatRun._from_row(row), created

    async def get(self, user_id: str, request_id: UUID) -> ChatRun | None:
        async with self.storage.cursor() as cur:
            await cur.execute(_SELECT_RUN, (user_id, str(request_id)))
            row = await cur.fetchone()
        return ChatRun._from_row(row) if row is not None else None

    async def prepare_thread(
        self, user_id: str, request_id: UUID, thread_id: str, *, lease_token: UUID, diagnostic_id: str,
        create: bool = False, project_id: str | None = None,
    ) -> bool:
        """Create and bind the thread atomically, or record its preflight association."""
        try:
            async with self.storage.cursor(transaction=create) as cur:
                if create:
                    try:
                        await self.storage.register_thread(thread_id, user_id, project_id, cur=cur)
                    except ValueError as exc:
                        raise ChatRunThreadNotFound(str(exc)) from exc
                await cur.execute(
                    "UPDATE chat_runs AS r JOIN chat_threads AS t ON t.thread_id = %s AND t.user_id = r.user_id "
                    "SET r.thread_id = t.thread_id, r.diagnostic_id = %s, r.updated_at = UTC_TIMESTAMP(6) "
                    "WHERE r.user_id = %s AND r.request_id = %s AND r.status = 'claimed' "
                    "AND r.lease_token = %s AND r.lease_expires_at > UTC_TIMESTAMP(6) "
                    "AND (r.thread_id IS NULL OR r.thread_id = t.thread_id)",
                    (thread_id, diagnostic_id, user_id, str(request_id), str(lease_token)),
                )
                if create and cur.rowcount != 1:
                    raise _ThreadPreparationLostLease
                return cur.rowcount == 1
        except _ThreadPreparationLostLease:
            return False

    async def start(
        self, user_id: str, request_id: UUID, thread_id: str, *, lease_token: UUID,
        prompt_request_id: str | None = None,
    ) -> bool:
        """Bind the thread and record that execution may start under this lease."""
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute("SELECT 1 FROM chat_threads WHERE thread_id = %s AND user_id = %s FOR UPDATE",
                              (thread_id, user_id))
            if not await cur.fetchone():
                return False
            await cur.execute(
                "SELECT 1 FROM chat_runs WHERE thread_id = %s AND status = 'running' "
                "AND request_id <> %s LIMIT 1", (thread_id, str(request_id)),
            )
            if await cur.fetchone():
                return False
            await cur.execute(
                "UPDATE chat_runs AS r JOIN chat_threads AS t ON t.thread_id = %s AND t.user_id = r.user_id "
                "SET r.thread_id = t.thread_id, r.status = 'running', r.execution_phase = 'started', "
                "r.prompt_request_id = COALESCE(%s, r.prompt_request_id), r.recovery_input = NULL, "
                "r.lease_expires_at = TIMESTAMPADD(SECOND, %s, UTC_TIMESTAMP(6)), r.updated_at = UTC_TIMESTAMP(6) "
                "WHERE r.user_id = %s AND r.request_id = %s AND r.status = 'claimed' "
                "AND r.lease_token = %s AND r.lease_expires_at > UTC_TIMESTAMP(6) "
                "AND (r.thread_id IS NULL OR r.thread_id = t.thread_id)",
                (thread_id, prompt_request_id, CHAT_RUN_LEASE_SECONDS, user_id, str(request_id), str(lease_token)),
            )
            return cur.rowcount == 1

    async def attach_prompt(self, user_id: str, request_id: UUID, *, lease_token: UUID,
                            prompt_request_id: str, cur) -> bool:
        await cur.execute(
            "UPDATE chat_runs SET prompt_request_id = %s WHERE user_id = %s AND request_id = %s "
            "AND status = 'claimed' AND lease_token = %s AND lease_expires_at > UTC_TIMESTAMP(6)",
            (prompt_request_id, user_id, str(request_id), str(lease_token)),
        )
        return cur.rowcount == 1

    async def store_result(self, user_id: str, request_id: UUID, thread_id: str, messages: list,
                           outcome: ChatRunOutcome, *, lease_token: UUID) -> bool:
        """Commit history and its matching durable outcome in the same transaction."""
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute("SELECT 1 FROM chat_threads WHERE thread_id = %s AND user_id = %s FOR UPDATE",
                              (thread_id, user_id))
            if not await cur.fetchone():
                return False
            await cur.execute(
                "UPDATE chat_runs SET result_status = %s WHERE user_id = %s AND request_id = %s AND thread_id = %s "
                "AND status = 'running' AND (result_status IS NULL OR (result_status = 'failure' AND %s = 'success')) "
                "AND lease_token = %s "
                "AND lease_expires_at > UTC_TIMESTAMP(6)",
                (outcome, user_id, str(request_id), thread_id, outcome, str(lease_token)),
            )
            if cur.rowcount != 1:
                return False
            await self.storage.save_display_messages(thread_id, messages, cur=cur)
            return True

    async def take_expired(self, *, lease_token: UUID, limit: int = 4) -> list[RecoveryClaim]:
        """Claim expired active rows without changing their persisted execution phase."""
        if not 1 <= limit <= 100:
            raise ValueError("invalid chat recovery limit")
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute(
                f"SELECT {_RUN_COLUMNS}, user_id, execution_phase, recovery_input, diagnostic_id, "
                "prompt_request_id, result_status "
                "FROM chat_runs WHERE status IN ('claimed', 'running') "
                "AND (lease_expires_at IS NULL OR lease_expires_at <= UTC_TIMESTAMP(6)) "
                "ORDER BY status, lease_expires_at, updated_at LIMIT %s FOR UPDATE SKIP LOCKED",
                (limit,),
            )
            claims = [RecoveryClaim._from_row(row) for row in await cur.fetchall()]
            if claims:
                await cur.executemany(
                    "UPDATE chat_runs SET lease_token = %s, "
                    "lease_expires_at = TIMESTAMPADD(SECOND, %s, UTC_TIMESTAMP(6)) "
                    "WHERE user_id = %s AND request_id = %s",
                    [(str(lease_token), CHAT_RUN_LEASE_SECONDS, claim.user_id, str(claim.run.request_id))
                     for claim in claims],
                )
            return claims

    async def renew_lease(self, user_id: str, request_id: UUID, *, lease_token: UUID) -> bool:
        async with self.storage.cursor() as cur:
            await cur.execute(
                "UPDATE chat_runs SET lease_expires_at = TIMESTAMPADD(SECOND, %s, UTC_TIMESTAMP(6)) "
                "WHERE user_id = %s AND request_id = %s AND status IN ('claimed', 'running') "
                "AND lease_token = %s AND lease_expires_at > UTC_TIMESTAMP(6)",
                (CHAT_RUN_LEASE_SECONDS, user_id, str(request_id), str(lease_token)),
            )
            return cur.rowcount == 1

    async def finish(self, user_id: str, request_id: UUID, outcome: ChatRunOutcome, *, lease_token: UUID) -> bool:
        """Only the current lease holder can commit the first terminal outcome."""
        async with self.storage.cursor() as cur:
            # Expiry makes a run eligible for recovery. Clearing or replacing its token fences off the old worker.
            await cur.execute(
                "UPDATE chat_runs SET status = %s, lease_token = NULL, lease_expires_at = NULL, recovery_input = NULL, "
                "updated_at = UTC_TIMESTAMP(6) "
                "WHERE user_id = %s AND request_id = %s AND status IN ('claimed', 'running') AND lease_token = %s",
                (outcome, user_id, str(request_id), str(lease_token)),
            )
            return cur.rowcount == 1

    async def purge_terminal(
        self,
        *,
        now: datetime | None = None,
        retention_days: int | None = None,
        limit: int = 100,
    ) -> int:
        """Delete old terminal requests without touching claims eligible for recovery."""
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        if retention_days is None:
            retention_days = int(os.getenv("CHAT_RUN_RETENTION_DAYS", "30"))
        if retention_days < 1 or limit < 1 or limit > 1000:
            raise ValueError("invalid chat run retention configuration")
        cutoff = now - timedelta(days=retention_days)
        async with self.storage.cursor() as cur:
            await cur.execute(
                "DELETE FROM chat_runs WHERE status NOT IN ('claimed','running') "
                "AND updated_at < %s ORDER BY updated_at,request_id LIMIT %s",
                (cutoff, limit),
            )
            return cur.rowcount
