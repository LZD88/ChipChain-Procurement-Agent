"""Coarse labels for telemetry and suggested regression templates, never for execution."""
import re

ORDER_ACTIONS = ("下单", "创建采购单", "创建采购", "生成采购单", "提交采购单", "生成订单", "order_create")
NEGATED_ORDER = re.compile(r"(?:不(?:要|用|需要)?|禁止|别)\s*(?:" + "|".join((*ORDER_ACTIONS, "采购单")) + ")")


def task_type(question, route, *, resume=False):
    if resume:
        return "follow_up"
    text = (question or "").lower()
    if route == "standard_quote":
        return "compare"
    actions = NEGATED_ORDER.sub("", text)
    if any(word in actions for word in ORDER_ACTIONS):
        return "order"
    if any(word in text for word in ("比价", "报价", "采购分析", "供应商推荐", "procurement_compare")):
        return "compare"
    if any(word in text for word in ("库存", "物料", "查订单", "查采购单", "采购单状态", "查询", "inventory_query")):
        return "lookup"
    if "采购单" in actions:
        return "order"
    return "chat" if route in ("direct", "lightweight") else "other"
