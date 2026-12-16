"""Coarse labels for telemetry and suggested regression templates, never for execution."""

def task_type(question, route, *, resume=False):
    if resume:
        return "follow_up"
    text = (question or "").lower()
    if any(word in text for word in ("下单", "创建采购", "采购单", "生成订单", "order_create")):
        if not any(word in text for word in ("不下单", "不要下单", "禁止下单")):
            return "order"
    if route == "standard_quote" or any(word in text for word in ("比价", "报价", "采购分析", "供应商推荐", "procurement_compare")):
        return "compare"
    if any(word in text for word in ("查库存", "库存", "物料", "查订单", "查询", "inventory_query")):
        return "lookup"
    return "chat" if route in ("direct", "lightweight") else "other"
