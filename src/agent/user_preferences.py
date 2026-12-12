"""Persist the current account's presentation preferences independently of chats."""

import json
import re
from collections.abc import Mapping

from langchain.tools import ToolRuntime
from langchain_core.tools import BaseTool, StructuredTool, ToolException

from agent.mysql_storage import MySQLStorage
from agent.tools.chart_generator import CHART_GROUPS


OUTPUT_FORMATS = frozenset({"table", "chart", "text", "bullets"})
CHART_TYPES = frozenset(kind for kinds in CHART_GROUPS.values() for kind in kinds)
_ACCEPTED_VALUES = {
    "preferred_output": OUTPUT_FORMATS.__contains__,
    "preferred_chart_type": CHART_TYPES.__contains__,
    "preferred_currency": re.compile(r"[A-Z]{3}").fullmatch,
    "preferred_language": re.compile(r"[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-(?:[A-Z]{2}|[0-9]{3}))?").fullmatch,
}
_SAVE_INTENT = re.compile(
    r"^(?:请[，,\s]*)?(?:帮我|麻烦你)?\s*(?:"
    r"(?:以后|今后|从今往后)[，,\s]*(?:都|就|默认|统一|一直|请|别|不再|使用|用|以)"
    r"|记住[：:\s，,]*"
    r"|(?:设置|修改|更新|重置|清除|取消)(?:一下)?(?:我(?:的)?)?(?:长期|默认)?(?:展示|输出)?偏好"
    r"|(?:把|将)(?:我的)?(?:默认(?:的)?(?:回答|输出|展示|图表|币种|语言)|长期偏好)"
    r")"
)
_DISPLAY_SETTING = re.compile(r"偏好|格式|表格|图|列表|条列|纯文本|币种|[中英]文|语言|人民币|美元|欧元|\b[A-Z]{3}\b")


class UserPreferencesRepository:
    """Bind queries to the authenticated account used to build the graph."""

    def __init__(self, storage: MySQLStorage, user_id: str):
        self.storage = storage
        self.user_id = user_id

    async def get(self) -> dict[str, str]:
        async with self.storage.cursor() as cur:
            return await self._get(cur)

    async def _get(self, cur) -> dict[str, str]:
        await cur.execute(
            "SELECT preferences FROM app_user_preferences WHERE user_id = %s",
            (self.user_id,),
        )
        row = await cur.fetchone()
        return json.loads(row["preferences"]) if row else {}

    async def update(self, preferences: Mapping[str, str | None]) -> dict[str, str]:
        """Merge an explicit update. Fields set to null reset to their defaults."""
        for name, value in preferences.items():
            accepts = _ACCEPTED_VALUES.get(name)
            if accepts is None or (value is not None and (not isinstance(value, str) or not accepts(value))):
                raise ValueError("偏好字段或取值不受支持")
        if not preferences:
            return await self.get()

        patch = json.dumps(dict(preferences), ensure_ascii=False, separators=(",", ":"))
        async with self.storage.cursor(transaction=True) as cur:
            await cur.execute(
                """
                INSERT INTO app_user_preferences (user_id, preferences)
                VALUES (%s, JSON_MERGE_PATCH(JSON_OBJECT(), %s))
                ON DUPLICATE KEY UPDATE preferences = JSON_MERGE_PATCH(preferences, %s)
                """,
                (self.user_id, patch, patch),
            )
            return await self._get(cur)

    async def clear(self) -> None:
        async with self.storage.cursor() as cur:
            await cur.execute("DELETE FROM app_user_preferences WHERE user_id = %s", (self.user_id,))


def create_preferences_tools(repository: UserPreferencesRepository) -> tuple[BaseTool, BaseTool]:
    async def get_user_preferences() -> dict[str, str]:
        """读取当前登录账号保存的长期偏好。空结果表示使用默认设置。"""
        return await repository.get()

    async def set_user_preferences(changes: dict[str, str | None], runtime: ToolRuntime) -> dict[str, str]:
        """仅在用户明确说以后持续使用、记住或重置偏好时保存。临时格式要求无需调用。

        changes 仅传本次指定字段：preferred_output（table/chart/text/bullets）、
        preferred_chart_type（图表类型，例如 bar/line/pie）、preferred_currency（三位币种代码）、
        preferred_language（语言标签，例如 zh-CN）。设为 null 可重置对应字段。
        """
        latest = next((message.text for message in reversed(runtime.state.get("messages", []))
                       if message.type == "human"), "")
        if (latest.rstrip().endswith(("？", "?")) or not _SAVE_INTENT.match(latest)
                or not _DISPLAY_SETTING.search(latest)):
            raise ToolException("尚未收到明确的长期偏好指令，本轮按临时要求处理。")
        try:
            return await repository.update(changes)
        except ValueError as error:
            raise ToolException(str(error)) from error

    return (
        StructuredTool.from_function(coroutine=get_user_preferences),
        StructuredTool.from_function(coroutine=set_user_preferences, handle_tool_error=True),
    )
