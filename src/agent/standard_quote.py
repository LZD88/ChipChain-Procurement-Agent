"""One signed comparison, rendered directly from durable ERP evidence."""
import asyncio
import logging
import re

from deepagents import DeepAgentState
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from agent.diagnostics import CURRENT_DIAGNOSTIC, current_stage
from agent.middlewares.business_result import comparison_answer, parse_business_result
from agent.request_routing import StandardQuote
from agent.tools.scoped_mcp import wrap_signed_mcp_tool


logger = logging.getLogger(__name__)


async def execute_standard_quote(tool, quote: StandardQuote, config: RunnableConfig) -> str:
    data = None
    try:
        if tool is None:
            raise ValueError("comparison tool unavailable")
        with current_stage("standard_quote"):
            async with asyncio.timeout(20):
                content = await tool.ainvoke({
                    "part_name": quote.part_name,
                    "quantity": quote.quantity,
                    "unit": quote.unit,
                    "budget": float(quote.budget),
                    "max_lead_time_days": quote.max_lead_time_days,
                }, config=config)
        data = parse_business_result(content)
        decision_id = data.get("decisionId") if data else None
        if (not data or data.get("error") or not isinstance(decision_id, str)
                or not re.fullmatch(r"DEC-[A-Za-z0-9_-]+", decision_id)):
            raise ValueError("comparison evidence unavailable")
        answer = comparison_answer(data)
        if answer is None:
            raise ValueError("invalid comparison result")
    except Exception as error:
        if data and data.get("errorCode") == "TOO_MANY_CANDIDATES":
            logger.info("Standard quote rejected: too many candidates")
            raise RuntimeError("候选物料过多，请使用更精确的型号或料号重新比价。") from None
        logger.warning("Standard quote failed (%s)", type(error).__name__)
        raise RuntimeError("标准比价暂未完成，未取得可核验的推荐结果。本次未创建订单。") from None
    diagnostic = CURRENT_DIAGNOSTIC.get()
    if diagnostic:
        diagnostic.link("decisionId", decision_id)
    return f"{answer}\n\n决策编号：`{decision_id}`"


def build_standard_quote_graph(raw_tool, quote: StandardQuote, *, checkpointer):
    tool = wrap_signed_mcp_tool(raw_tool) if raw_tool is not None else None

    async def compare(_state, config: RunnableConfig):
        answer = await execute_standard_quote(tool, quote, config)
        return {"messages": [AIMessage(content=answer)]}

    graph = StateGraph(DeepAgentState)
    graph.add_node("standard_quote", compare)
    graph.add_edge(START, "standard_quote")
    graph.add_edge("standard_quote", END)
    return graph.compile(checkpointer=checkpointer)
