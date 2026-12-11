"""Read and cancel endpoints for persisted chat runs and thread history."""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from agent.chat_runs import ChatRunRepository
from agent.schema import ChatResponse, Message
from api_view.auth import require_thread, require_user
from api_view.chat_models import ChatRunStatus


router = APIRouter()


def _chat_api():
    from api_view.api import chat
    return chat


@router.get("/chat-runs/{request_id}")
async def get_chat_run_status(
    request_id: uuid.UUID, response: Response, user_id: str = Depends(require_user),
) -> ChatRunStatus:
    """Return persisted request status to its owner."""
    run = await ChatRunRepository(_chat_api().mysql_storage).get(user_id, request_id)
    if run is None:
        raise HTTPException(404, "请求不存在", headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return ChatRunStatus.from_run(run)


@router.post("/chat-runs/{request_id}/cancel", responses={202: {"model": ChatRunStatus}})
async def cancel_chat_run(
    request_id: uuid.UUID, http_request: Request, response: Response, user_id: str = Depends(require_user),
) -> ChatRunStatus:
    """Request a stop of the caller's live generation and leave approval execution intact."""
    state = await get_chat_run_status(request_id, response, user_id)
    if state.status not in {"claimed", "running"}:
        return state
    if state.kind == "resume":
        raise HTTPException(409, detail={
            "code": "chat_resume_in_progress", "message": "确认已提交，请等待处理结果。",
        })
    if http_request.app.state.chat_execution.cancel(user_id, request_id):
        response.status_code = 202
        response.headers["Location"] = http_request.url_for("get_chat_run_status", request_id=str(request_id)).path
        return state
    state = await get_chat_run_status(request_id, response, user_id)
    if state.status not in {"claimed", "running"}:
        return state
    raise HTTPException(409, detail={
        "code": "chat_run_not_cancellable", "message": "当前无法停止生成，请查询最新状态。",
    })


@router.get("/chat/{thread_id}")
async def get_chat_state(thread_id: str, user_id: str = Depends(require_thread)):
    """获取会话状态"""
    try:
        messages = await _chat_api().agent_loader.get_current_messages(thread_id)

        message_list = []
        for i, msg in enumerate(messages):
            message = Message(
                id=f"msg-{i}",
                role=msg.get("role", "assistant"),
                content=msg.get("content", ""),
                created_at=datetime.now(),
                tool_calls=msg.get("tool_calls"),
                tool_call_id=msg.get("tool_call_id"),
            )
            message_list.append(message)

        return ChatResponse(
            thread_id=thread_id,
            messages=message_list
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/chat/{thread_id}/history")
async def get_chat_history(
    thread_id: str,
    limit: int = Query(50, ge=1, le=100),
    user_id: str = Depends(require_thread),
):
    """获取会话历史状态列表"""
    try:
        states = await _chat_api().agent_loader.get_state_history(thread_id, limit)

        return {
            "thread_id": thread_id,
            "states": [
                {
                    "config": state.config,
                    "values": state.values,
                    "created_at": state.created_at,
                    "parent_config": state.parent_config
                }
                for state in states
            ]
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
