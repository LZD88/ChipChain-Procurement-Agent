"""Request and response contracts exposed by the chat routes."""

import uuid
from datetime import datetime, timezone

from pydantic import BaseModel

from agent.chat_runs import ChatRun, ChatRunKind


class ResumeRequest(BaseModel):
    """中断恢复请求体，resume 字段的格式取决于中断类型：
    - 数据补充中断: {"supplement": "用户自由文本输入"}
    - HITL 审批中断: {"decisions": [{"type": "approve"}]} 或 [{"type": "reject"}]
    """
    resume: dict
    request_id: uuid.UUID | None = None
    model_config = {"extra": "forbid"}


class ChatRunStatus(BaseModel):
    request_id: uuid.UUID
    kind: ChatRunKind
    thread_id: str | None
    status: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_run(cls, run: ChatRun) -> "ChatRunStatus":
        return cls(
            request_id=run.request_id,
            kind=run.kind,
            thread_id=run.thread_id,
            status=run.status,
            created_at=run.created_at.replace(tzinfo=timezone.utc),
            updated_at=run.updated_at.replace(tzinfo=timezone.utc),
        )
