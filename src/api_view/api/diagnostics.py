"""Owner-scoped diagnostics. Cross-user access requires an explicit capability."""
import json
from datetime import datetime,timezone,timedelta
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from agent.authorization import TIMING_IMPORT
from agent.procurement_timings import TimingConflict, TimingImport, import_timings
from agent.diagnostics import FIRST_ANSWER_TARGETS
from agent.business_value import business_value
from agent.cost_analysis import cost_analysis, cost_requests
from agent.usage_budgets import BudgetRule, daily_budgets, set_budget
from fastapi import Header
from agent.mysql_storage import mysql_storage
from api_view.auth import require_user, require_same_origin_request

router = APIRouter(prefix="/diagnostics")
FIRST_ANSWER = "CAST(JSON_UNQUOTE(JSON_EXTRACT(summary_json,'$.firstAnswerSeconds')) AS DOUBLE)"
FIRST_ANSWER_NUMBER = "JSON_TYPE(JSON_EXTRACT(summary_json,'$.firstAnswerSeconds')) IN ('INTEGER','DOUBLE','DECIMAL')"


@router.get("/business-value")
async def procurement_value(response: Response, actor: str = Depends(require_user),
                            hours: int = Query(24, ge=1, le=72), all_users: bool = False):
    response.headers["Cache-Control"] = "no-store"
    if all_users and not await mysql_storage.has_capability(actor, "diagnostics:view"):
        raise HTTPException(403, "未开通跨用户请求诊断权限")
    result = await business_value(mysql_storage, actor, hours, all_users=all_users)
    result["canImportTimings"] = await mysql_storage.has_capability(actor, TIMING_IMPORT)
    return result


@router.post("/business-value/import", dependencies=[Depends(require_same_origin_request)])
async def import_procurement_timings(request: Request, response: Response, actor: str = Depends(require_user)):
    headers = {"Cache-Control": "no-store"}
    response.headers.update(headers)
    if not await mysql_storage.has_capability(actor, TIMING_IMPORT):
        raise HTTPException(403, "当前账号没有实测导入权限", headers=headers)
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > 65536:
            raise HTTPException(413, "每批最多 64 KB", headers=headers)
        payload.extend(chunk)
    try:
        batch = TimingImport.model_validate_json(payload)
    except ValueError:
        # Do not echo an invalid line. It may contain information the operator forgot to remove.
        raise HTTPException(422, "请检查匿名任务编号、操作类型、完成时间和用时，移除多余字段。", headers=headers) from None
    try:
        return await import_timings(mysql_storage, actor, batch)
    except TimingConflict as exc:
        raise HTTPException(409, str(exc), headers=headers) from None


@router.get("/costs")
async def costs(response: Response, actor: str = Depends(require_user),
                hours: int = Query(24, ge=1, le=72), all_users: bool = False,
                model: str | None = Query(None, min_length=1, max_length=200),
                start: datetime | None = None, end: datetime | None = None):
    response.headers["Cache-Control"] = "no-store"
    if all_users and not await mysql_storage.has_capability(actor, "diagnostics:view"):
        raise HTTPException(403, "未开通跨用户请求诊断权限")
    if model is not None:
        if not start or not end or not start.tzinfo or not end.tzinfo or not 0 < (end-start).total_seconds() <= 72*3600:
            raise HTTPException(422, "请选择带时区且不超过 72 小时的费用时段")
        return await cost_requests(mysql_storage, actor, model, start.astimezone(timezone.utc).replace(tzinfo=None),
                                   end.astimezone(timezone.utc).replace(tzinfo=None), all_users=all_users)
    return await cost_analysis(mysql_storage, actor, hours, all_users=all_users)


@router.get("/requests")
async def requests(response: Response, actor: str = Depends(require_user), all_users: bool = False,
                   route: str | None = Query(None,pattern="^(direct|lightweight|standard_quote|sandbox|resume|unclassified)$"),
                   outcome: str | None = Query(None,pattern='^(success|failure|interrupted|cancelled|rejected)$'),
                   model: str | None = Query(None,min_length=1,max_length=100),
                   request_id: str | None = Query(None,max_length=36),
                   minutes: int = Query(60,ge=5,le=10080),
                   start: datetime | None = None,end: datetime | None = None,
                   min_duration: float | None = Query(None,ge=0,le=86400),tool_error:bool=False,
                   completed_only: bool = False, min_duration_exclusive: bool = False,
                   completion_window: bool = False,
                   first_answer_missed: bool = False,
                   sort: str = Query('recent',pattern='^(recent|slowest|first_answer)$'),
                   page: int = Query(1,ge=1,le=10000), size: int = Query(20,ge=1,le=100)):
    response.headers["Cache-Control"] = "no-store"
    if all_users and not await mysql_storage.has_capability(actor,"diagnostics:view"):
        raise HTTPException(403,"未开通跨用户请求诊断权限")
    conditions, parameters = ["created_at>=UTC_TIMESTAMP(6)-INTERVAL 7 DAY"], []
    if not all_users:
        conditions.append("owner_user_id=%s");parameters.append(actor)
    if route:
        conditions.append("route=%s");parameters.append(route)
    normalize=lambda value:value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if completion_window and not (start and end):
        raise HTTPException(422, '请指定完整的告警时间窗')
    if end is not None and start is None:
        try:
            start = normalize(end) - timedelta(minutes=minutes)
        except OverflowError as exc:
            raise HTTPException(422, "结束时间超出可查询范围") from exc
    if start and end and normalize(start)>=normalize(end):raise HTTPException(422,'开始时间必须早于结束时间')
    if start and end and (normalize(end)-normalize(start)).total_seconds()>604800:raise HTTPException(422,'最多查询 7 天范围')
    if not start:conditions.append('created_at>=UTC_TIMESTAMP(6)-INTERVAL %s MINUTE');parameters.append(minutes)
    for time_value,operator in ((start,'>' if completion_window else '>='),(end,'<=')):
        if time_value:
            value=time_value.astimezone(timezone.utc).replace(tzinfo=None) if time_value.tzinfo else time_value
            conditions.append('created_at'+operator+'%s');parameters.append(value)
    if outcome:conditions.append('outcome=%s');parameters.append(outcome)
    if completed_only or first_answer_missed:
        conditions.append("outcome IN ('success','failure')")
    if first_answer_missed:
        target = FIRST_ANSWER_TARGETS.get(route)
        if target is None:
            raise HTTPException(422, "请选择设有首答目标的处理路径")
        conditions.append(f"CASE WHEN {FIRST_ANSWER_NUMBER} THEN {FIRST_ANSWER}>%s ELSE TRUE END")
        parameters.append(target)
    if request_id:
        try:UUID(request_id)
        except ValueError:raise HTTPException(422,'查询编号无效') from None
        conditions.append('request_id=%s');parameters.append(request_id)
    if min_duration is not None:
        conditions.append('duration_seconds>%s' if min_duration_exclusive else 'duration_seconds>=%s')
        parameters.append(min_duration)
    if sort == 'first_answer':
        conditions.append(FIRST_ANSWER_NUMBER)
    if tool_error:conditions.append("COALESCE(JSON_EXTRACT(summary_json,'$.toolErrors'),0)>0")
    if model:
        conditions.append("JSON_CONTAINS(JSON_EXTRACT(summary_json,'$.usage.byModel[*].model'),%s)");parameters.append(json.dumps(model))
    where = " WHERE "+" AND ".join(conditions) if conditions else ""
    order = {'slowest': 'duration_seconds DESC,', 'first_answer': 'firstAnswerSeconds DESC,'}.get(sort, '')
    async with mysql_storage.cursor() as cur:
        await cur.execute("SELECT COUNT(*) AS n FROM agent_request_diagnostics"+where,tuple(parameters))
        total = (await cur.fetchone())["n"]
        first_answer = f"CASE WHEN {FIRST_ANSWER_NUMBER} THEN {FIRST_ANSWER} END"
        await cur.execute(
            "SELECT request_id AS requestId,thread_id AS threadId,route,outcome,duration_seconds AS durationSeconds,"
            f"created_at AS createdAt,{first_answer} AS firstAnswerSeconds FROM agent_request_diagnostics"
            + where + f" ORDER BY {order}created_at DESC,request_id LIMIT %s OFFSET %s",
            tuple(parameters+[size,(page-1)*size]),
        )
        rows = list(await cur.fetchall())
    return {"items":rows,"total":total,"page":page,"size":size,"retentionDays":7,
            "windowMinutes":minutes,"completionWindow":completion_window,"firstAnswerMissed":first_answer_missed}

@router.get("/requests/{request_id}")
async def detail(request_id: str, response: Response, actor: str = Depends(require_user)):
    response.headers["Cache-Control"]="no-store"
    try: UUID(request_id)
    except ValueError: raise HTTPException(404,"请求记录不存在") from None
    admin = await mysql_storage.has_capability(actor,"diagnostics:view")
    async with mysql_storage.cursor() as cur:
        await cur.execute("SELECT summary_json FROM agent_request_diagnostics WHERE request_id=%s AND created_at>=UTC_TIMESTAMP(6)-INTERVAL 7 DAY"+("" if admin else " AND owner_user_id=%s"), (request_id,) if admin else (request_id,actor))
        row = await cur.fetchone()
    if not row: raise HTTPException(404,"请求记录不存在或已超过保留期")
    return json.loads(row["summary_json"]) if isinstance(row["summary_json"],str) else row["summary_json"]

@router.get("/slowdown")
async def slowdown_evidence(start: datetime, end: datetime, response: Response,
                            actor: str = Depends(require_user), all_users: bool = False):
    from agent.slowdown import slowdown
    response.headers["Cache-Control"] = "no-store"
    if all_users and not await mysql_storage.has_capability(actor, "diagnostics:view"):
        raise HTTPException(403, "未开通跨用户请求诊断权限")
    if not start.tzinfo or not end.tzinfo:
        raise HTTPException(422, "请指定时区")
    left, right = (v.astimezone(timezone.utc).replace(tzinfo=None) for v in (start,end))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if (left >= right or right-left > timedelta(days=7) or right > now + timedelta(minutes=1)
            or left < now - timedelta(days=7, minutes=1)):
        raise HTTPException(422, "请选择最近七天内的时段")
    return await slowdown(mysql_storage, actor, left, right, all_users,
                          use_history=left - (right-left) < now - timedelta(days=7))

@router.get("/budgets")
async def budgets(response: Response, actor: str = Depends(require_user)):
    response.headers["Cache-Control"] = "no-store"
    return await daily_budgets(mysql_storage, actor)


@router.put("/budgets")
async def update_budget(rule: BudgetRule, response: Response, actor: str = Depends(require_user),
                        x_requested_with: str = Header("")):
    response.headers["Cache-Control"] = "no-store"
    if x_requested_with != "DeepAgent":
        raise HTTPException(403, "请在观测中心设置预算")
    await set_budget(mysql_storage, actor, rule)
    return await daily_budgets(mysql_storage, actor)
