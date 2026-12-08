"""Provide the latest saved display preferences once per conversation turn."""

from typing import Annotated, NotRequired

from langchain.agents.middleware.types import AgentMiddleware, AgentState, PrivateStateAttr
from langchain_core.messages import SystemMessage
from langgraph.runtime import Runtime

from agent.schema import ProcurementContext
from agent.user_preferences import UserPreferencesRepository


class PreferenceState(AgentState):
    saved_display_preferences: NotRequired[Annotated[dict[str, str], PrivateStateAttr]]


class UserPreferencesMiddleware(AgentMiddleware[PreferenceState, ProcurementContext, None]):
    state_schema = PreferenceState

    def __init__(self, storage):
        self.storage = storage

    async def abefore_agent(self, state: PreferenceState, runtime: Runtime) -> dict:
        context = runtime.context
        user_id = context.get("user_id") if isinstance(context, dict) else getattr(context, "user_id", None)
        preferences = await UserPreferencesRepository(self.storage, user_id).get() if user_id else {}
        return {"saved_display_preferences": preferences}

    def _with_preferences(self, request):
        preferences = request.state.get("saved_display_preferences")
        if not preferences:
            return request
        values = "\n".join(f"{key}: {value}" for key, value in sorted(preferences.items()))
        notice = (
            f"【本账号已保存的展示偏好】\n{values}\n"
            "本轮的明确要求优先。preferred_language 指定回复语言，简体中文为默认语言。"
            "展示偏好不得改变工具证据和业务约束。"
        )
        base = request.system_message
        if base is None:
            return request.override(system_message=SystemMessage(content=notice))
        content = (base.content + "\n\n" + notice if isinstance(base.content, str)
                   else [*base.content, {"type": "text", "text": notice}])
        return request.override(system_message=base.model_copy(update={"content": content}))

    def wrap_model_call(self, request, handler):
        return handler(self._with_preferences(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._with_preferences(request))
