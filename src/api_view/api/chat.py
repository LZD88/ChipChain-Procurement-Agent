"""
对话 API 模块

提供流式对话接口、中断恢复接口和会话状态查询接口
"""

import asyncio
import uuid
import re
import logging
import time
from contextlib import aclosing, asynccontextmanager
from typing import AsyncGenerator

import anyio
from deepagents import create_deep_agent, DeepAgentState
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from langgraph.types import Command

from agent.schema import ChatRequest
from api_view.agent_loader import agent_loader
from api_view.chat_approval import record_hitl_approval_requests, record_hitl_resume_events
from api_view.chat_debug_log import chat_debug_logging, write_debug_log
from api_view.chat_models import ChatRunStatus, ResumeRequest
from api_view.chat_run_state import _ActiveChatRun, _ChatStreamingResponse, _track_preflight
from api_view.chat_stream_support import (
    AgentIdleTimeout, create_sse_message, current_subagent_name, extract_content_from_token,
    extract_subagent_name, parse_task_subagent_type, serialize_tool_result,
    with_idle_timeout,
)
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
from api_view.observability import StreamObservation, REQUEST_ROUTES, CLASSIFIER_DURATION
from agent.request_routing import route_request
from agent.request_classifier import resolve_request_route
from agent.runtime_config import RuntimeConfig
from agent.prompt_releases.repository import PromptRepository, enabled as prompt_releases_enabled, ReleaseConflict
from agent.prompt_releases.usage import UsageRecorder, CURRENT_USAGE
from agent.request_tasks import task_type
from agent.diagnostics import CURRENT_DIAGNOSTIC, DIAGNOSTIC_WRITES, current_stage




@asynccontextmanager
async def _chat_lifespan(app: FastAPI):
    async with chat_debug_logging():
        async with chat_execution_lifespan(app, recover_chat_runs):
            yield


router = APIRouter(dependencies=[Depends(require_same_origin_request)], lifespan=_chat_lifespan)

AGENT_PREPARATION_TIMEOUT_SECONDS = 300
AGENT_PREPARATION_PROGRESS_SECONDS = 10


# ============================================================
# 中断恢复请求模型
# ============================================================





# ============================================================
# 流式对话核心逻辑
# ============================================================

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
    """
    流式生成对话响应，支持 Human-in-the-Loop 中断与恢复。

    两种调用模式：
    1. 初始对话 — 传入 message（用户消息）
    2. 中断恢复 — 传入 resume_data（Command.resume 的值）

    当 Agent 触发中断时（request_order_info 数据补充 / order_create|update HITL 审批），
    流会发送 interrupt 事件后结束。前端收集用户决策后通过 /resume 端点恢复。

    同时累积完整的展示消息列表（包含子代理消息），在流结束后存入 MySQL。
    """
    endpoint = "resume" if resume_data is not None else "chat"
    routing_config = RuntimeConfig.from_env()
    route = route_request(message, enabled=routing_config.request_routing_enabled,
                          resume=resume_data is not None)
    route_mode = "direct" if direct_response is not None and resume_data is None else route.mode
    observation = StreamObservation(endpoint, route=route_mode).start()
    agent_graph = None
    context = {"user_id": user_id, "username": user_id}
    if direct_response is not None:
        context["guardrail_response"] = direct_response
    config = agent_loader.create_config(thread_id, user_id=user_id)
    prompt_snapshot = (prompt_admission or {}).get("snapshot")
    usage_recorder = CURRENT_USAGE.get() or UsageRecorder()
    diagnostic = CURRENT_DIAGNOSTIC.get()
    config.setdefault("callbacks", []).append(usage_recorder)
    if diagnostic:
        diagnostic.thread_id = thread_id
        diagnostic.task_type = task_type(message, route_mode, resume=resume_data is not None)
        diagnostic.route = "resume" if resume_data is not None else route_mode
        config["callbacks"].append(diagnostic)
    if prompt_admission:
        config["metadata"] = {"promptVersion": prompt_snapshot.version if prompt_snapshot else None,
                              "promptFingerprint": prompt_snapshot.fingerprint if prompt_snapshot else None,
                              "promptReleaseRevision": prompt_admission["revision"]}
    if run:
        config.setdefault("configurable", {})["trace_id"] = run.diagnostic_id
        config.setdefault("metadata", {})["chatRunId"] = str(run.request_id)

    from agent.platform.runtime import pin_configuration, reset_configuration, runtime_configuration
    from agent.platform.telemetry import langfuse_integration
    runtime_token = pin_configuration()
    model_snapshot = runtime_configuration.snapshot()
    config.setdefault("metadata", {}).update(modelConfigRevision=model_snapshot.revision,
                                              modelConfigFingerprint=model_snapshot.fingerprint)
    evidence_id = ((prompt_admission or {}).get("requestId")
                   or (diagnostic.request_id if diagnostic else None) or str(uuid.uuid4()))
    trace_handle = langfuse_integration.begin(name=f"chat.{endpoint}",
        request_id=evidence_id,
        thread_id=thread_id, user_id=user_id, bundle=prompt_snapshot,
        metadata={**config["metadata"], "route": route_mode})
    if trace_handle.handler:
        config.setdefault("callbacks", []).append(trace_handle.handler)
    if diagnostic:
        diagnostic.link("langfuseTraceId", trace_handle.trace_id)
        if prompt_admission: diagnostic.link("promptRequestId", prompt_admission["requestId"])

    collected_content = ""
    # 工具调用表：按 LLM 的 tool_call_id 关联（ToolMessage.tool_call_id 用于结果匹配）
    tool_calls = {}
    # 当前消息内 tool_call index -> tool_call_id（args 流式片段只带 index 不带 id）
    index_to_call_id = {}
    # 子代理名称栈：task 工具声明子代理后入栈，结果返回后出栈（支持嵌套）
    subagent_stack = []

    display_messages = []
    debug_context = thread_id
    try:
        # ---- 根据模式构建 input 和 display_messages ----
        if resume_data is not None:
            # 恢复模式：加载已有展示消息，用 Command(resume=...) 恢复
            existing = await agent_loader.get_display_messages(thread_id) or []
            display_messages = existing
            current_input = Command(resume=resume_data)
        else:
            # 包含已有历史；新会话由端点预存的问题只保留一份。
            current_input = {"messages": [{"role": "user", "content": message}]}
            display_messages = list(await agent_loader.get_display_messages(thread_id) or [])
            if not (display_messages and display_messages[-1].get("role") == "user"
                    and display_messages[-1].get("content") == message):
                display_messages.append({
                    "id": f"user-{uuid.uuid4()}",
                    "role": "user",
                    "content": message,
                })


        def _last_display_is_assistant():
            return (display_messages and
                    display_messages[-1]["role"] == "assistant" and
                    (not diagnostic or display_messages[-1].get('requestId') == diagnostic.request_id))

        write_debug_log(debug_context, "STREAM_START", {
            "message": message,
            "thread_id": thread_id,
            "is_resume": resume_data is not None,
        })

        # 在耗时的沙箱/模型初始化之前把会话 ID 交给前端，左侧列表可立即同步。
        if resume_data is None:
            yield create_sse_message({
                "type": "session",
                "thread_id": thread_id,
                **({"request_id": diagnostic.request_id} if diagnostic else {}),
            })

        if route_mode != "direct" and route.reason == "uncertain":
            if routing_config.request_router_llm_enabled:
                yield create_sse_message({
                    "type": "progress", "stage": "routing",
                    "message": "正在识别处理方式…", "thread_id": thread_id,
                })
            classification_started = time.perf_counter()
            try:
                with current_stage("classification"):
                    route = await resolve_request_route(
                        message, enabled=routing_config.request_routing_enabled,
                        classifier_enabled=routing_config.request_router_llm_enabled,
                        timeout=routing_config.request_router_timeout_seconds,
                    )
            except asyncio.CancelledError:
                CLASSIFIER_DURATION.labels("cancelled").observe(time.perf_counter() - classification_started)
                raise
            if routing_config.request_router_llm_enabled:
                CLASSIFIER_DURATION.labels(route.reason).observe(time.perf_counter() - classification_started)
            route_mode = route.mode
            observation.route = route_mode
        if diagnostic:
            diagnostic.route = "resume" if resume_data is not None else route_mode
            diagnostic.task_type = task_type(message, route_mode, resume=resume_data is not None)
        REQUEST_ROUTES.labels(route_mode, "guardrail" if route_mode == "direct" else route.reason).inc()
        if prompt_admission:
            yield create_sse_message({"type": "prompt_version", "version": prompt_snapshot.version if prompt_snapshot else None,
                                      "request_id": prompt_admission["requestId"], "cohort": prompt_admission["cohort"],
                                      "release_revision": prompt_admission["revision"], "thread_id": thread_id})

        if direct_response is not None and resume_data is None:
            agent_graph = agent_loader.get_direct_response_agent(direct_response)
        elif route.mode == "standard_quote":
            agent_graph = agent_loader.get_standard_quote_agent(route.quote)
        elif route.mode == "lightweight":
            agent_graph = (agent_loader.get_lightweight_agent(prompt_snapshot=prompt_snapshot)
                           if prompt_snapshot else agent_loader.get_lightweight_agent())
        else:
            preparation = (prepare_agent(user_id, thread_id, endpoint, prompt_snapshot=prompt_snapshot)
                           if prompt_snapshot else prepare_agent(user_id, thread_id, endpoint))
            with current_stage("preparation"):
                async with aclosing(preparation) as preparation_stream:
                    async for progress, prepared_graph in preparation_stream:
                        if progress is not None:
                            yield progress
                        else:
                            agent_graph = prepared_graph

        if direct_response is None:
            yield create_sse_message({
                "type": "progress",
                "stage": "reasoning",
                "message": {
                    "lightweight": "正在处理您的问题…",
                    "standard_quote": "正在用采购规则核验报价与交期…",
                }.get(route.mode, "正在拆解需求，核验库存、预算、交期与供应商…"),
                "thread_id": thread_id,
            })

        # 流式调用 agent.astream()
        # stream_mode=["messages", "values"] — messages 流显示 + values 流检测中断
        graph_events = with_idle_timeout(agent_graph.astream(
            input=current_input,
            config=config,
            context=context,
            stream_mode=["messages", "values"],
            subgraphs=True, # 启用子代理流式输出
            version="v2",
        ))
        async for chunk in graph_events:
            chunk_type = chunk.get("type")

            # ---- 值流（中断检测，必须在 messages 处理之前）----
            if chunk_type == "values" and chunk.get("interrupts"):
                interrupts = chunk["interrupts"]
                yield create_sse_message({
                    "type": "progress", "stage": "checkpoint", "thread_id": thread_id,
                    "message": "正在保存待确认事项…",
                })
                # LangGraph flushes pending checkpoint writes as the interrupted stream closes.
                try:
                    async with asyncio.timeout(15):
                        async for _ in graph_events:
                            pass
                except TimeoutError as exc:
                    raise RuntimeError("待确认事项保存超时，请重新打开会话核对状态。") from exc
                interrupt_events = []
                write_debug_log(debug_context, "INTERRUPT_DETECTED", {
                    "count": len(interrupts),
                })

                for interrupt in interrupts:
                    interrupt_value = interrupt.value

                    if "action_requests" in interrupt_value:
                        # ---- 第 2 层：HITL 审批中断（interrupt_on 配置）----
                        await record_hitl_approval_requests(
                            DecisionRepository(mysql_storage),
                            thread_id=thread_id,
                            user_id=user_id,
                            action_requests=interrupt_value["action_requests"],
                            **({"prompt_metadata": config.get("metadata")} if prompt_admission else {}),
                        )
                        interrupt_events.append({
                            "type": "interrupt",
                            "interrupt_type": "hitl_approval",
                            "action_requests": interrupt_value["action_requests"],
                            "review_configs": interrupt_value.get("review_configs", []),
                            "thread_id": thread_id,
                        })
                        write_debug_log(debug_context, "INTERRUPT_HITL", {
                            "actions": [a["name"] for a in interrupt_value["action_requests"]],
                        })

                    elif interrupt_value.get("type") == "order_info_request":
                        # ---- 第 1 层：数据补充中断（request_order_info 工具）----
                        interrupt_events.append({
                            "type": "interrupt",
                            "interrupt_type": "order_info_supplement",
                            "missing_fields": interrupt_value["missing_fields"],
                            "collected_data": interrupt_value["collected_data"],
                            "thread_id": thread_id,
                        })
                        write_debug_log(debug_context, "INTERRUPT_SUPPLEMENT", {
                            "missing_fields": interrupt_value["missing_fields"],
                        })

                    else:
                        # 未知中断类型，透传原始值
                        interrupt_events.append({
                            "type": "interrupt",
                            "interrupt_type": "unknown",
                            "interrupt_value": str(interrupt_value)[:2000],
                            "thread_id": thread_id,
                        })

                # 兜底：将所有 calling 状态的工具标记为 done
                for dm in display_messages:
                    if dm["role"] == "tool" and dm["tool_status"] == "calling":
                        dm["tool_status"] = "done"

                # 清理空的 assistant 消息
                cleaned = [
                    dm for dm in display_messages
                    if not (dm["role"] == "assistant" and not dm.get("content"))
                ]

                # 保存部分展示消息到 MySQL（中断前的消息状态）
                # 注意：resume 模式下 display_messages 已含历史，保存时会覆盖旧记录
                saved = (await run.store_result(thread_id, cleaned, "interrupted") if run
                         else await agent_loader.save_display_messages(thread_id, cleaned))
                if run and not saved:
                    raise RuntimeError("待确认消息保存失败，请查看会话状态。")
                write_debug_log(debug_context, "SAVE_DISPLAY_INTERRUPT", {
                    "thread_id": thread_id,
                    "message_count": len(cleaned),
                })

                # 发送 done 事件标记流结束（前端由此知道可以展示中断 UI）
                observation.finish("interrupted")
                if run:
                    run.outcome = "interrupted"
                for event in interrupt_events:
                    yield create_sse_message(event)
                yield create_sse_message({
                    "type": "done",
                    "thread_id": thread_id,
                    "content": collected_content,
                    "interrupted": True,
                })
                return  # ← 结束本次流，等待前端 POST /resume

            # ---- 消息流（token / tool_call / tool_result）----
            if chunk_type != "messages":
                continue

            token, metadata = chunk["data"]
            # messages 流也包含中间件写入的系统消息。仅展示助手输出与工具结果。
            message_type = getattr(token, "type", None)
            if message_type not in {"ai", "AIMessageChunk", "tool", "ToolMessageChunk"}:
                continue
            namespace = chunk.get("ns", ())

            # 判断消息来源：子代理消息优先用 task 工具声明的子代理名称，
            # 否则退回从 namespace 提取（可能是内部运行 ID）。
            is_subagent = any(s.startswith("tools:") for s in namespace)
            if is_subagent:
                source = current_subagent_name(subagent_stack) or extract_subagent_name(namespace)
            else:
                source = "main"

            write_debug_log(debug_context, "RAW_CHUNK", {
                "ns": list(namespace),
                "source": source,
            }, raw_token=token)

            # 处理工具调用
            if hasattr(token, 'tool_call_chunks') and token.tool_call_chunks:
                for tool_chunk in token.tool_call_chunks:
                    # 工具开始调用
                    if tool_chunk.get('name'):
                        # 使用 LLM 给出的 tool_call_id，保证与后续 ToolMessage.tool_call_id 一致
                        tool_id = tool_chunk.get('id') or str(uuid.uuid4())
                        new_tool = {
                            "id": tool_id,
                            "name": tool_chunk['name'],
                            "args": "",
                            "source": source,
                            "subagent_type": None
                        }
                        tool_calls[tool_id] = new_tool
                        if tool_chunk.get('index') is not None:
                            index_to_call_id[tool_chunk['index']] = tool_id

                        yield create_sse_message({
                            "type": "tool_start",
                            "tool_call_id": tool_id,
                            "tool_name": tool_chunk['name'],
                            "source": source
                        })
                        observation.tool(tool_chunk['name'], "started")

                        # 添加到展示消息
                        display_messages.append({
                            "id": tool_id,
                            "role": "tool",
                            "tool_name": tool_chunk['name'],
                            "args": "",
                            "text": "",
                            "images": [],
                            "source": source,
                            "tool_status": "calling"
                        })

                        write_debug_log(debug_context, "TOOL_START", {
                            "name": tool_chunk['name'],
                            "source": source,
                            "active_tools": len(tool_calls)
                        })

                    # 工具参数
                    if tool_chunk.get('args'):
                        args_str = tool_chunk['args']
                        # args 流式片段通常只带 index 不带 id，用 index 映射回正确工具
                        tool_id = tool_chunk.get('id') or index_to_call_id.get(tool_chunk.get('index'), "")
                        tool = tool_calls.get(tool_id)
                        if tool:
                            tool["args"] += args_str
                            # task 工具：解析被委派的子代理名称，供后续子代理消息标注来源
                            if tool["name"] == "task" and not tool["subagent_type"]:
                                subagent_type = parse_task_subagent_type(tool["args"])
                                if subagent_type:
                                    tool["subagent_type"] = subagent_type
                                    subagent_stack.append(subagent_type)

                        yield create_sse_message({
                            "type": "tool_args",
                            "tool_call_id": tool_id,
                            "args": args_str,
                            "source": source
                        })

                        # 更新展示消息中对应工具的 args（按工具 ID 精确匹配）
                        for dm in reversed(display_messages):
                            if dm["role"] == "tool" and dm["id"] == tool_id:
                                dm["args"] += args_str
                                break

            # 处理工具执行结果
            if message_type in {"tool", "ToolMessageChunk"}:
                tool_name = getattr(token, 'name', '未知工具')
                result_content = getattr(token, 'content', '')

                # 序列化工具结果为结构化数据
                serialized = serialize_tool_result(result_content)
                if diagnostic:
                    decision = re.search(r'"decisionId"\s*:\s*"(DEC-[A-Za-z0-9_-]+)"', serialized["text"])
                    order = re.search(r'"orderId"\s*:\s*"?(\d+)', serialized["text"])
                    if decision: diagnostic.link("decisionId",decision.group(1))
                    if order: diagnostic.link("orderId",order.group(1))

                # 用 ToolMessage 自带的 tool_call_id 精确匹配对应工具，
                # 避免并行/嵌套工具调用时按栈顺序错配。
                tool_call_id = getattr(token, 'tool_call_id', '')
                tool = tool_calls.get(tool_call_id)
                tool_id = tool["id"] if tool else tool_call_id

                # task 工具完成：其声明的子代理已结束，弹出子代理名称栈
                if tool and tool.get("name") == "task" and tool.get("subagent_type") and subagent_stack:
                    subagent_stack.pop()

                yield create_sse_message({
                    "type": "tool_result",
                    "tool_name": tool_name,
                    "tool_call_id": tool_id,
                    "text": serialized["text"],
                    "images": serialized["images"],
                    "source": source
                })

                # 更新展示消息中对应工具的结果
                for dm in reversed(display_messages):
                    if dm["role"] == "tool" and dm["id"] == tool_id:
                        dm["text"] = serialized["text"]
                        dm["images"] = serialized["images"]
                        dm["tool_status"] = "done"
                        break

                write_debug_log(debug_context, "TOOL_RESULT", {
                    "tool_name": tool_name,
                    "tool_id": tool_id,
                    "text_preview": serialized["text"][:300],
                    "images_count": len(serialized["images"]),
                    "source": source,
                    "active_tools": len(tool_calls)
                })

                # 发送 tool_end 事件，标记工具调用结束
                yield create_sse_message({
                    "type": "tool_end",
                    "tool_name": tool_name,
                    "tool_call_id": tool_id,
                    "source": source
                })
                observation.tool(tool_name, "success")

                # 确保展示消息中的工具标记为 done（兜底）
                for dm in reversed(display_messages):
                    if dm["role"] == "tool" and dm["id"] == tool_id and dm["tool_status"] == "calling":
                        dm["tool_status"] = "done"
                        break

            # 处理 AI 文本内容
            # 注意：ToolMessage（type == "tool"）的内容是工具执行结果，已在上面
            # tool_result 事件中处理。这里必须跳过，否则工具结果会被当作 AI 文本重复输出。
            content_text = extract_content_from_token(token)
            observation.token(token, content_text or "")
            has_tool_calls = hasattr(token, 'tool_call_chunks') and token.tool_call_chunks
            is_tool_result = message_type in {"tool", "ToolMessageChunk"}

            if content_text and not has_tool_calls and not is_tool_result:
                if diagnostic and source == "main": diagnostic.answer()
                collected_content += content_text
                yield create_sse_message({
                    "type": "token",
                    "content": content_text,
                    "source": source
                })
                write_debug_log(debug_context, "TOKEN", {
                    "content": content_text[:200],
                    "source": source
                })

                # 更新展示消息：如果最后一条是 assistant 则追加，否则新建
                if _last_display_is_assistant():
                    display_messages[-1]["content"] += content_text
                    display_messages[-1]["source"] = source
                else:
                    display_messages.append({
                        "id": f"assistant-{uuid.uuid4()}",
                        "role": "assistant",
                        "content": content_text,
                        "requestId": diagnostic.request_id if diagnostic else None,
                        "source": source
                    })

        # ---- 流正常结束（无中断）----
        # 兜底：将所有 calling 状态的工具标记为 done
        for dm in display_messages:
            if dm["role"] == "tool" and dm["tool_status"] == "calling":
                dm["tool_status"] = "done"

        # 清理空的 assistant 消息
        display_messages = [
            dm for dm in display_messages
            if not (dm["role"] == "assistant" and not dm.get("content"))
        ]

        # 保存完整历史（包含本轮以及已有的用户、助手和子代理消息）。
        all_messages = display_messages
        saved = (await run.store_result(thread_id, all_messages, "success") if run
                 else await agent_loader.save_display_messages(thread_id, all_messages))
        if run and not saved:
            raise RuntimeError("回复保存失败，请查看会话状态。")
        write_debug_log(debug_context, "SAVE_DISPLAY", {
            "thread_id": thread_id,
            "total_count": len(all_messages)
        })

        # 流结束，发送 done 事件
        write_debug_log(debug_context, "STREAM_DONE", {
            "thread_id": thread_id,
            "total_content_len": len(collected_content)
        })

        observation.finish("success")
        if run:
            run.outcome = "success"
        yield create_sse_message({"type":"usage", "usage":usage_recorder.result(),
                                  "request_id":diagnostic.request_id if diagnostic else None})
        yield create_sse_message({
            "type": "done",
            "thread_id": thread_id,
            "content": collected_content
        })

    except asyncio.CancelledError:
        if run and not run.suspended and display_messages:
            for message in display_messages:
                if message.get("role") == "tool" and message.get("tool_status") == "calling":
                    message["tool_status"] = "ended"
            with anyio.move_on_after(3, shield=True):
                await run.store_result(thread_id, display_messages, "cancelled")
        raise
    except AgentIdleTimeout as e:
        # 模型可能在工具已经成功（尤其是审批后的写操作）后卡在最终总结阶段。
        # 此时不能把整轮伪装成失败并诱导用户重试写操作；保存已经产生的消息和
        # 工具结果，以可恢复的“部分完成”结束。完全没有输出时仍按真正超时处理。
        has_completed_tool = any(
            message.get("role") == "tool"
            and message.get("tool_status") == "done"
            and (message.get("text") or message.get("images"))
            for message in display_messages
        )
        if collected_content.strip() or has_completed_tool:
            for message in display_messages:
                if message.get("role") == "tool" and message.get("tool_status") == "calling":
                    message["tool_status"] = "ended"
            notice = (
                "\n\n> 本轮已取得的结果已保存，但最终总结生成超时。"
                "请先核对上方工具结果或决策证据；涉及写操作时不要直接重复提交。"
            )
            recovered_content = collected_content.rstrip() + notice
            display_messages.append({
                "id": f"assistant-{uuid.uuid4()}",
                "role": "assistant",
                "content": notice.strip(),
                "source": "system",
            })
            partial_messages = [
                message for message in display_messages
                if not (message.get("role") == "assistant" and not message.get("content"))
            ]
            saved = (await run.store_result(thread_id, partial_messages, "partial") if run
                     else await agent_loader.save_display_messages(thread_id, partial_messages))
            write_debug_log(debug_context, "STREAM_PARTIAL_TIMEOUT", {
                "thread_id": thread_id,
                "content_len": len(collected_content),
                "has_completed_tool": has_completed_tool,
            })
            observation.finish("failure")
            if run:
                run.outcome = "partial" if saved else "failure"
                if not saved:
                    yield create_sse_message({"type": "error", "message": "回复保存失败，请查看会话状态。"})
                    return
            yield create_sse_message({
                "type": "done",
                "thread_id": thread_id,
                "content": recovered_content,
                "partial": True,
                "reason": "idle_timeout",
            })
            return
        if display_messages:
            if run:
                await run.store_result(thread_id, display_messages, "failure")
            else:
                await agent_loader.save_display_messages(thread_id, display_messages)
        write_debug_log(debug_context, "STREAM_ERROR", {"error": str(e)})
        observation.finish("failure")
        if run:
            run.outcome = "failure"
        yield create_sse_message({"type": "error", "message": str(e)})
    except Exception as e:
        if display_messages:
            # 普通请求和审批恢复都保存已取得的消息，避免成功工具结果在异常后丢失。
            if run:
                await run.store_result(thread_id, display_messages, "failure")
            else:
                await agent_loader.save_display_messages(thread_id, display_messages)
        write_debug_log(debug_context, "STREAM_ERROR", {"error": str(e)})
        observation.finish("failure")
        if run:
            run.outcome = "failure"
        yield create_sse_message({
            "type": "error",
            "message": str(e) or "请求处理失败，请稍后重试。"
        })
    finally:
        observation.finish("cancelled")
        if diagnostic: diagnostic.outcome = observation.outcome
        reset_configuration(runtime_token)
        # Bounded auxiliary cleanup must survive the terminal SSE disconnect.
        try:
            with anyio.move_on_after(5, shield=True) as cleanup_scope:
                try:
                    trace_handle.finish(observation.outcome, output=collected_content, metadata={"route": route_mode})
                except Exception:
                    DIAGNOSTIC_WRITES.labels("trace_finalize_failed").inc()
                if isinstance(agent_graph, GraphLease):
                    await agent_graph.release()
                if prompt_admission and (not run or not run.suspended):
                    await PromptRepository(mysql_storage).finalize(
                        prompt_admission, observation.outcome, {**usage_recorder.result(), "route": route_mode,
                            "modelConfigRevision": model_snapshot.revision,
                            "modelConfigFingerprint": model_snapshot.fingerprint,
                            "langfuseTraceId": trace_handle.trace_id})
                if observation.outcome == "failure" and message and not (run and run.suspended):
                    try:
                        from agent.evaluation.online_failures import record_online_failure
                        await record_online_failure(mysql_storage, request_id=evidence_id,
                            owner=user_id, thread_id=thread_id, question=message, route=route_mode,
                            prompt_version=prompt_snapshot.version if prompt_snapshot else None, trace_id=trace_handle.trace_id)
                    except Exception as capture_error:
                        logging.getLogger(__name__).warning("Online failure capture unavailable: %s", type(capture_error).__name__)
            if cleanup_scope.cancel_called:
                DIAGNOSTIC_WRITES.labels("finalize_timeout").inc()
        except Exception:
            DIAGNOSTIC_WRITES.labels("observation_finalize_failed").inc()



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
