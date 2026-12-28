"""
对话 API 模块

提供流式对话接口、中断恢复接口和会话状态查询接口
"""

import asyncio
import uuid
import time
from contextlib import aclosing, asynccontextmanager
from typing import AsyncGenerator

import anyio
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from langgraph.types import Command

from agent.schema import ChatRequest
from api_view.agent_loader import agent_loader
from api_view.chat_approval import record_hitl_approval_requests, record_hitl_resume_events
from api_view.chat_debug_log import chat_debug_logging, write_debug_log
from api_view.chat_models import ChatRunStatus, ResumeRequest
from api_view.chat_run_state import _ActiveChatRun, _ChatStreamingResponse, _track_preflight
from api_view.chat_stream_support import AgentIdleTimeout, create_sse_message, with_idle_timeout
from api_view.chat_completion import ChatCompletion
from api_view.chat_telemetry import observe_chat
from api_view.chat_execution import ChatExecution, chat_execution_lifespan
from api_view.chat_recovery import ChatRecovery
from api_view.chat_status_routes import router as chat_status_router
from api_view.runtime_preparation import GraphLease
from api_view.auth import require_same_origin_request, require_thread, require_user
from agent.mysql_storage import mysql_storage
from agent.chat_runs import (
    ChatRunConflict, ChatRunKind, ChatRunRepository, ChatRunThreadNotFound,
)
from agent.decision_repository import DecisionRepository
from agent.input_guard import InputSafetyError, get_input_guard
from api_view.observability import REQUEST_ROUTES, CLASSIFIER_DURATION
from agent.request_routing import RequestRoute, route_request
from agent.request_classifier import resolve_request_route
from agent.runtime_config import RuntimeConfig
from agent.prompt_releases.repository import PromptRepository, enabled as prompt_releases_enabled, ReleaseConflict
from agent.diagnostics import CURRENT_DIAGNOSTIC, DIAGNOSTIC_WRITES, current_stage


@asynccontextmanager
async def _chat_lifespan(app: FastAPI):
    async with chat_debug_logging():
        async with chat_execution_lifespan(app, recover_chat_runs):
            yield


router = APIRouter(dependencies=[Depends(require_same_origin_request)], lifespan=_chat_lifespan)

AGENT_PREPARATION_TIMEOUT_SECONDS = 300
AGENT_PREPARATION_PROGRESS_SECONDS = 10


async def prepare_agent(user_id: str, thread_id: str, endpoint="chat", prompt_snapshot=None):
    """Bound this request's acquisition; shared preparation owns its lifecycle."""
    yield create_sse_message({
        "type": "progress", "stage": "preparing",
        "message": "正在连接采购分析环境…", "thread_id": thread_id,
    }), None
    started = asyncio.get_running_loop().time()
    options = {"prompt_snapshot": prompt_snapshot} if prompt_snapshot else {}
    preparation = asyncio.create_task(agent_loader.get_agent_for_user(user_id, endpoint=endpoint, **options))
    delivered = False
    try:
        async with asyncio.timeout(AGENT_PREPARATION_TIMEOUT_SECONDS):
            while not preparation.done():
                completed, _ = await asyncio.wait(
                    {preparation}, timeout=AGENT_PREPARATION_PROGRESS_SECONDS,
                )
                if not completed:
                    elapsed = int(asyncio.get_running_loop().time() - started)
                    yield create_sse_message({
                        "type": "progress", "stage": "preparing",
                        "message": f"正在连接并检查采购分析环境，已等待 {elapsed} 秒…",
                        "thread_id": thread_id,
                    }), None
            delivered = True
            yield None, preparation.result()
    except TimeoutError as exc:
        raise RuntimeError("分析环境连接超时，请稍后重试。会话和问题已为您保留。") from exc
    finally:
        if not preparation.done():
            preparation.cancel()
        await asyncio.gather(preparation, return_exceptions=True)
        if not delivered and not preparation.cancelled() and preparation.exception() is None:
            lease = preparation.result()
            if isinstance(lease, GraphLease):
                await lease.release()


async def stream_chat_response(
    message: str = None,
    thread_id: str = None,
    resume_data: dict = None,
    *,
    user_id: str,
    direct_response: str | None = None,
    prompt_admission: dict | None = None,
    run: _ActiveChatRun | None = None,
) -> AsyncGenerator[str, None]:
    """Stream one new question or resume an existing approval without replaying the user message."""
    resume = resume_data is not None
    endpoint = "resume" if resume else "chat"
    settings = RuntimeConfig.from_env()
    route = route_request(message, enabled=settings.request_routing_enabled, resume=resume)
    direct = direct_response is not None and not resume
    mode = "direct" if direct else route.mode
    context = {"user_id": user_id, "username": user_id}
    if direct:
        context["guardrail_response"] = direct_response
    config = agent_loader.create_config(thread_id, user_id=user_id)
    prompt = (prompt_admission or {}).get("snapshot")
    async with observe_chat(
        storage=mysql_storage, config=config, thread_id=thread_id, user_id=user_id, endpoint=endpoint,
        message=message, route=mode, admission=prompt_admission, run=run,
    ) as (telemetry, transcript):
        completion = ChatCompletion(transcript, run, agent_loader.save_display_messages)
        graph = None
        try:
            history = await agent_loader.get_display_messages(thread_id)
            transcript.start(history or [], message, resume=resume)
            write_debug_log(thread_id, "STREAM_START", {
                "message": message, "thread_id": thread_id, "is_resume": resume,
            })
            if not resume:
                event = {"type": "session", "thread_id": thread_id}
                if telemetry.diagnostic:
                    event["request_id"] = telemetry.diagnostic.request_id
                yield create_sse_message(event)

            if not direct and route.reason == "uncertain":
                if settings.request_router_llm_enabled:
                    yield create_sse_message({"type": "progress", "stage": "routing",
                                              "message": "正在识别处理方式…", "thread_id": thread_id})
                route = await _classify(message, settings)
                mode = route.mode
                telemetry.route(mode, message)
            REQUEST_ROUTES.labels(mode, "guardrail" if direct else route.reason).inc()
            if prompt_admission:
                yield create_sse_message({
                    "type": "prompt_version", "version": prompt.version if prompt else None,
                    "request_id": prompt_admission["requestId"], "cohort": prompt_admission["cohort"],
                    "release_revision": prompt_admission["revision"], "thread_id": thread_id,
                })

            options = {"prompt_snapshot": prompt} if prompt else {}
            if direct:
                graph = agent_loader.get_direct_response_agent(direct_response)
            elif mode == "standard_quote":
                with current_stage("graph_setup"):
                    graph = agent_loader.get_standard_quote_agent(route.quote, thread_id)
            elif mode == "lightweight":
                graph = agent_loader.get_lightweight_agent(**options)
            else:
                with current_stage("preparation"):
                    async with aclosing(prepare_agent(user_id, thread_id, endpoint, **options)) as preparation:
                        async for progress, prepared in preparation:
                            if progress is None:
                                graph = prepared
                            else:
                                yield progress
            if not direct:
                yield create_sse_message({
                    "type": "progress", "stage": "reasoning", "thread_id": thread_id,
                    "message": {
                        "lightweight": "正在处理您的问题…",
                        "standard_quote": "正在用采购规则核验报价与交期…",
                    }.get(mode, "正在拆解需求，核验库存、预算、交期与供应商…"),
                })
            current_input = (Command(resume=resume_data) if resume else
                             {"messages": [{"role": "user", "content": message}]})
            stream = graph.astream(input=current_input, config=config, context=context,
                                   stream_mode=["messages", "values"], subgraphs=True, version="v2")
            async with aclosing(with_idle_timeout(stream)) as events:
                async for chunk in events:
                    if chunk.get("type") == "values" and chunk.get("interrupts"):
                        yield create_sse_message({"type": "progress", "stage": "checkpoint",
                                                  "thread_id": thread_id, "message": "正在保存待确认事项…"})
                        pending = await completion.interrupt(
                            events, chunk["interrupts"], DecisionRepository(mysql_storage),
                            user_id=user_id, prompt_metadata=config.get("metadata") if prompt_admission else None,
                        )
                        for event in pending:
                            yield create_sse_message(event)
                        return
                    if chunk.get("type") == "messages":
                        for event in transcript.feed(chunk):
                            yield create_sse_message(event)
            done = await completion.complete()
            yield create_sse_message({"type": "usage", "usage": telemetry.summary,
                                      "request_id": telemetry.diagnostic.request_id if telemetry.diagnostic else None})
            yield create_sse_message(done)
        except asyncio.CancelledError:
            await completion.cancel()
            raise
        except Exception as error:
            yield create_sse_message(await completion.fail(error))
        finally:
            if isinstance(graph, GraphLease):
                try:
                    with anyio.fail_after(5, shield=True):
                        await graph.release()
                except Exception:
                    DIAGNOSTIC_WRITES.labels("graph_release_failed").inc()


async def _classify(message: str, settings: RuntimeConfig) -> RequestRoute:
    started = time.perf_counter()
    try:
        with current_stage("classification"):
            route = await resolve_request_route(
                message, enabled=settings.request_routing_enabled,
                classifier_enabled=settings.request_router_llm_enabled,
                timeout=settings.request_router_timeout_seconds,
            )
    except asyncio.CancelledError:
        CLASSIFIER_DURATION.labels("cancelled").observe(time.perf_counter() - started)
        raise
    if settings.request_router_llm_enabled:
        CLASSIFIER_DURATION.labels(route.reason).observe(time.perf_counter() - started)
    return route


# ============================================================
# API 端点
# ============================================================

async def admit_prompt_request(thread_id, user_id, message=None, *, direct=False, resume=False, run=None):
    if not prompt_releases_enabled():
        if not resume:
            return None
        binding = await PromptRepository(mysql_storage).binding(thread_id)
        if not binding or not binding.get("pending"):
            return None
    route = "direct" if direct else route_request(message, enabled=RuntimeConfig.from_env().request_routing_enabled, resume=resume).mode
    try:
        return await PromptRepository(mysql_storage).admit(
            thread_id, user_id, route, resume=resume, attach_request=run.attach_prompt if run else None,
        )
    except ReleaseConflict as exc:
        raise HTTPException(409, detail=str(exc)) from None
    except Exception:
        raise HTTPException(503, detail="提示词版本暂不可用，请稍后重试；尚未执行模型或业务操作。") from None


async def _claim_chat_run(
    http_request: Request, user_id: str, request_id: uuid.UUID | None,
    kind: ChatRunKind, payload: dict, thread_id: str | None, *, checkpoint_id: str | None = None,
) -> _ActiveChatRun | JSONResponse | None:
    if request_id is None:
        if thread_id is not None:
            await require_thread(thread_id, user_id)
        return None
    repository = ChatRunRepository(mysql_storage)
    lease_token = uuid.uuid4()
    if kind == "resume" and await repository.get(user_id, request_id) is None:
        await require_thread(thread_id, user_id)
        checkpoint_id = await agent_loader.pending_checkpoint_id(thread_id)
    try:
        run, created = await repository.claim(
            user_id, request_id, kind, payload, thread_id=thread_id, lease_token=lease_token,
            checkpoint_id=checkpoint_id,
        )
    except ChatRunConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ChatRunThreadNotFound:
        raise HTTPException(404, "会话不存在") from None
    except ValueError:
        raise HTTPException(422, "请求数据包含无效的 JSON 数值") from None
    if created:
        diagnostic = CURRENT_DIAGNOSTIC.get()
        diagnostic_id = diagnostic.request_id if diagnostic else str(uuid.uuid4())
        return _ActiveChatRun(user_id, request_id, repository, lease_token, diagnostic_id, checkpoint_id)
    location = http_request.url_for("get_chat_run_status", request_id=str(request_id)).path
    return JSONResponse(
        ChatRunStatus.from_run(run).model_dump(mode="json"),
        headers={"Location": location, "Cache-Control": "no-store"},
    )


def _chat_response(
    request: Request, stream: AsyncGenerator[str, None], run: _ActiveChatRun | None,
    *, prompt_admission: dict | None = None,
) -> _ChatStreamingResponse:
    if run is None:
        return _ChatStreamingResponse(stream)

    events = _start_chat_job(
        request.app.state.chat_execution, stream, run,
        finish_diagnostic=getattr(request.state, "finish_request_diagnostic", None),
        prompt_admission=prompt_admission,
    )
    request.state.request_diagnostic_deferred = True
    return _ChatStreamingResponse(events)


def _start_chat_job(execution, stream, run, *, finish_diagnostic=None, prompt_admission=None, recovering=False):
    diagnostic = CURRENT_DIAGNOSTIC.get()

    async def finalize(cancelled: bool) -> bool:
        if run.suspended:
            return False
        outcome = run.outcome or ("cancelled" if cancelled else "failure")
        try:
            # A stop can arrive before the generator enters its own cleanup.
            if outcome == "cancelled" and prompt_admission:
                try:
                    with anyio.fail_after(3, shield=True):
                        await PromptRepository(mysql_storage).finalize(
                            prompt_admission, "cancelled", {"reason": "chat_run_cancelled"},
                        )
                except Exception:
                    DIAGNOSTIC_WRITES.labels("cancelled_admission_finalize_failed").inc()
            await run.finish(outcome)
            if not run.persisted:
                run.suspend()
        finally:
            if diagnostic is not None:
                diagnostic.outcome = "failure" if outcome == "partial" else outcome
            if finish_diagnostic is not None:
                await finish_diagnostic()
        return outcome == "cancelled" and run.persisted

    return execution.start(
        run.user_id, run.request_id, stream, finalize=finalize, renew=run.renew,
        on_suspend=run.suspend, is_terminal=lambda: run.outcome is not None,
        is_suspended=lambda: run.suspended, recovering=recovering,
    )


async def _prepare_send(message, thread_id, project_id, user_id, run):
    if thread_id is not None and await agent_loader.has_pending_interrupt(thread_id):
        raise HTTPException(409, detail="当前会话有待处理的确认事项，请先完成审批或补充信息。")
    try:
        with current_stage("input_check"):
            direct_response = await get_input_guard().check_text(message, user_id=user_id)
    except InputSafetyError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message}) from None

    new_thread = thread_id is None
    if new_thread:
        thread_id = str(uuid.uuid4())
    try:
        if run:
            await run.prepare_thread(thread_id, create_thread=new_thread, project_id=project_id)
        elif new_thread:
            await mysql_storage.register_thread(thread_id, user_id, project_id)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from None
    if new_thread:
        saved = await agent_loader.save_display_messages(thread_id, [{
            "id": f"user-{uuid.uuid4()}", "role": "user", "content": message,
        }])
        if run and not saved:
            raise HTTPException(503, "消息保存失败，未开始处理。")

    admission = await admit_prompt_request(thread_id, user_id, message, direct=direct_response is not None, run=run)
    await _begin_execution(run, thread_id, admission)
    if run and not new_thread and await agent_loader.has_pending_interrupt(thread_id):
        if admission:
            await PromptRepository(mysql_storage).finalize(admission, 'interrupted', {"reason": "chat_pending_confirmation"})
        raise HTTPException(409, "当前会话有待处理的确认事项，请先完成审批或补充信息。")
    return stream_chat_response(
        message=message, thread_id=thread_id, user_id=user_id, direct_response=direct_response,
        **({"prompt_admission": admission} if admission else {}), **({"run": run} if run else {}),
    ), admission


async def _begin_execution(run, thread_id, admission):
    if run is not None:
        try:
            await run.start(thread_id)
        except HTTPException:
            if admission:
                await PromptRepository(mysql_storage).finalize(admission, "cancelled", {"reason": "chat_start_rejected"})
            raise


async def _prepare_resume(thread_id, body, user_id, run):
    try:
        with current_stage("input_check"):
            await get_input_guard().check_resume(body, user_id=user_id)
    except InputSafetyError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message}) from None

    if run:
        await run.prepare_thread(thread_id)
    admission = await admit_prompt_request(thread_id, user_id, resume=True, run=run)
    await _begin_execution(run, thread_id, admission)
    try:
        if run:
            from api_view.api.history import _pending_interrupt_data
            pending = await _pending_interrupt_data(thread_id, user_id, storage=mysql_storage)
            expected_type = "hitl_approval" if "decisions" in body else "order_info_supplement"
            if (not run.checkpoint_id or await agent_loader.pending_checkpoint_id(thread_id) != run.checkpoint_id
                    or not pending or pending["interrupt_type"] != expected_type):
                raise ValueError("待确认事项已变化，请刷新会话。")
        decisions = body.get("decisions")
        if decisions is not None:
            await record_hitl_resume_events(
                DecisionRepository(mysql_storage), thread_id=thread_id, user_id=user_id, decisions=decisions,
            )
    except ValueError as exc:
        if admission:
            await PromptRepository(mysql_storage).finalize(admission, "interrupted", {"reason": "approval_resume_rejected"})
        raise HTTPException(409, detail=str(exc)) from None
    return stream_chat_response(
        thread_id=thread_id, resume_data=body, user_id=user_id,
        **({"prompt_admission": admission} if admission else {}), **({"run": run} if run else {}),
    ), admission


async def recover_chat_runs(app: FastAPI, execution: ChatExecution) -> None:
    recovery = ChatRecovery(
        mysql_storage, agent_loader, _prepare_send, _prepare_resume, _start_chat_job, _track_preflight,
    )
    await recovery.run_forever(app, execution)


@router.post("/chat/stream")
async def chat_stream(request: ChatRequest, http_request: Request, user_id: str = Depends(require_user)):
    """
    流式对话接口

    接收用户消息，返回 SSE 流式响应
    支持实时显示 AI 生成的内容和工具调用信息
    检测到 Human-in-the-Loop 中断时会发送 interrupt 事件
    """
    thread_id = request.thread_id or None
    run = await _claim_chat_run(
        http_request, user_id, request.request_id, "chat",
        {"message": request.message, "project_id": request.project_id if thread_id is None else None},
        thread_id,
    )
    if isinstance(run, JSONResponse):
        return run
    async with _track_preflight(run):
        stream, admission = await _prepare_send(request.message, thread_id, request.project_id, user_id, run)
        return _chat_response(http_request, stream, run, prompt_admission=admission)


@router.post("/chat/{thread_id}/resume")
async def chat_resume(thread_id: str, request: ResumeRequest, http_request: Request, user_id: str = Depends(require_user)):
    """
    中断恢复接口

    当中断发生后，前端收集用户决策/补充数据，通过此端点恢复 Agent 执行。
    request.resume 的格式取决于中断类型：
    - 数据补充: {"supplement": "用户输入的补充信息"}
    - HITL 审批: {"decisions": [{"type": "approve"}]} 或 [{"type": "reject"}]
    """
    run = await _claim_chat_run(http_request, user_id, request.request_id, "resume", request.resume, thread_id)
    if isinstance(run, JSONResponse):
        return run
    async with _track_preflight(run):
        stream, admission = await _prepare_resume(thread_id, request.resume, user_id, run)
        return _chat_response(http_request, stream, run, prompt_admission=admission)


router.include_router(chat_status_router)
