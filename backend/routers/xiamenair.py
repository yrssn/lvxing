"""厦航独立模块 API。仅航线三字码从原航线库导入。"""
import re
import csv
import io
import asyncio
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import func

from core import auth
from services.xiamenair import collector as service
from schedulers import xiamenair as scheduler
from core.db import SessionLocal
from models import AppSetting, QueryParam, User, XiamenOffer, XiamenQuery, XiamenTask, XiamenTaskLog

router = APIRouter(prefix="/api/xiamenair", tags=["xiamenair"])


def airport(value):
    value = value.strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", value):
        raise HTTPException(400, "机场必须是三字码")
    return value


def valid_date(value):
    today = service.now_cn().date()
    if not today <= value <= today + timedelta(days=90):
        raise HTTPException(400, "航班日期需在今天至未来 90 天内")
    return value


class SessionIn(BaseModel):
    cookie: str = Field(min_length=1, max_length=16000)
    uds: str = Field(min_length=1, max_length=2000)


class QueryIn(BaseModel):
    dpt: str
    arr: str
    flightDate: date
    mfOnly: bool = True


class TaskIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    routeIds: list[int] = Field(min_length=1)
    windowMode: str = "rolling"
    daysAhead: int = Field(default=1, ge=0, le=90)
    daysCount: int = Field(default=7, ge=1, le=30)
    fixedDateFrom: date | None = None
    fixedDateTo: date | None = None
    intervalDays: int = Field(default=1, ge=1, le=30)
    timeOfDay: str = "09:00"
    minDelaySec: int = Field(default=30, ge=0, le=3600)
    maxDelaySec: int = Field(default=60, ge=0, le=3600)
    restEvery: int = Field(default=10, ge=0, le=2147483647, strict=True)
    repeatCollection: bool = False
    failureRetryHours: int = Field(default=2, ge=0, le=720, strict=True)
    failureRetryMinutes: int | None = Field(default=None, ge=0, le=43200, strict=True)
    restMinSeconds: int = Field(default=180, ge=0, le=2147483647, strict=True)
    restMaxSeconds: int = Field(default=300, ge=0, le=2147483647, strict=True)
    mfOnly: bool = True
    enabled: bool = False


@router.get("/settings")
def get_settings(user: User = Depends(auth.get_current_user)):
    return {"success": True, "data": service.public_settings()}


@router.put("/settings")
async def put_settings(body: SessionIn, user: User = Depends(auth.require_admin)):
    cookie, uds = body.cookie.strip(), body.uds.strip()
    if not cookie or not uds or any(c in cookie + uds for c in "\r\n"):
        raise HTTPException(400, "Cookie 和 uds 必填，且不能包含换行")
    try:
        await service.save_session(cookie, uds)
    except service.CollectionStopped as e:
        raise HTTPException(409, str(e))
    return {"success": True}


@router.get("/routes")
def routes(user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        rows = db.query(QueryParam).filter(QueryParam.enabled == 1).order_by(QueryParam.id).all()
        seen, result = {}, []
        for p in rows:
            dpt, arr = p.dpt.strip().upper(), p.arr.strip().upper()
            if re.fullmatch(r"[A-Z]{3}", dpt) and re.fullmatch(r"[A-Z]{3}", arr) and dpt != arr:
                if (dpt, arr) in seen:
                    item = seen[dpt, arr]
                    for field in ("name", "remark"):
                        value = getattr(p, field) or ""
                        if value and value not in item[field]:
                            item[field] = "；".join(filter(None, [item[field], value]))
                else:
                    item = {"id": p.id, "dpt": dpt, "arr": arr, "name": p.name or "", "remark": p.remark or ""}
                    seen[dpt, arr] = item
                    result.append(item)
        return {"success": True, "data": result}


@router.post("/query")
async def query(body: QueryIn, user: User = Depends(auth.get_current_user)):
    dpt, arr = airport(body.dpt), airport(body.arr)
    if dpt == arr:
        raise HTTPException(400, "出发与到达不能相同")
    valid_date(body.flightDate)
    try:
        result = await service.collect(dpt, arr, body.flightDate, body.mfOnly, manual=True)
    except service.CollectionStopped as e:
        raise HTTPException(429 if e.kind in ("risk", "quota", "cooldown") else 409, str(e))
    return {"success": True, "data": result}


@router.get("/offers")
def offers(dpt: str = "", arr: str = "", flightNo: str = "", dateFrom: date | None = None,
           dateTo: date | None = None, capturedFrom: datetime | None = None, capturedTo: datetime | None = None, cabinType: str = "", latest: bool = True, mfOnly: bool = True,
           page: int = Query(1, ge=1), pageSize: int = Query(20, ge=1, le=100),
           exportCsv: bool = False, user: User = Depends(auth.get_current_user)):
    if dateFrom and dateTo and dateFrom > dateTo:
        raise HTTPException(400, "开始日期不能晚于结束日期")
    if capturedFrom and capturedTo and capturedFrom > capturedTo:
        raise HTTPException(400, "采集开始时间不能晚于结束时间")
    if cabinType not in ("", "Economy", "Business", "First", "Mixed"):
        raise HTTPException(400, "舱等筛选无效")
    with SessionLocal() as db:
        q = db.query(XiamenOffer, XiamenQuery).join(XiamenQuery, XiamenOffer.query_id == XiamenQuery.id)
        if latest:
            newest = db.query(func.max(XiamenQuery.id)).group_by(XiamenQuery.dpt, XiamenQuery.arr, XiamenQuery.flight_date)
            q = q.filter(XiamenOffer.query_id.in_(newest))
        if dpt:
            q = q.filter(XiamenQuery.dpt == airport(dpt))
        if arr:
            q = q.filter(XiamenQuery.arr == airport(arr))
        if dateFrom:
            q = q.filter(XiamenOffer.flight_date >= dateFrom)
        if dateTo:
            q = q.filter(XiamenOffer.flight_date <= dateTo)
        if capturedFrom:
            q = q.filter(XiamenOffer.created_at >= capturedFrom)
        if capturedTo:
            q = q.filter(XiamenOffer.created_at <= capturedTo)
        if flightNo.strip():
            q = q.filter(XiamenOffer.flight_numbers.contains(flightNo.strip().upper(), autoescape=True))
        if mfOnly:
            q = q.filter(XiamenOffer.all_mf == 1)
        q = q.order_by(XiamenOffer.created_at.desc(), XiamenOffer.total_amount, XiamenOffer.id.desc())
        if cabinType:
            # 整程全部航段属于同一舱等才归入该类；混合舱等单列。
            rows = [(o, snap) for o, snap in q.all()
                    if (len(set(o.payload.get("cabinTypes", []))) > 1 if cabinType == "Mixed"
                        else set(o.payload.get("cabinTypes", [])) == {cabinType})]
            total = len(rows)
            if not exportCsv:
                rows = rows[(page-1)*pageSize:page*pageSize]
        else:
            total = q.count()
            if exportCsv and total > 50000:
                raise HTTPException(400, "导出最多 50000 条，请缩小日期或航线范围")
            rows = q.all() if exportCsv else q.offset((page-1)*pageSize).limit(pageSize).all()
        if exportCsv:
            if total > 50000:
                raise HTTPException(400, "导出最多 50000 条，请缩小日期或航线范围")
            return {"success": True, "data": {"csv": export_offers(rows), "total": total,
                    "filename": "xiamen-offers-" + service.now_cn().strftime("%Y%m%d-%H%M%S") + ".csv"}}
        return {"success": True, "data": {"total": total, "items": [dict(
            o.payload, id=o.id, queryId=o.query_id, flightDate=str(o.flight_date), capturedAt=o.created_at.isoformat(),
            requestedRoute=[snap.dpt, snap.arr], source=snap.source, taskId=snap.task_id,
        ) for o, snap in rows]}}


def export_offers(rows):
    output = io.StringIO(newline="")
    output.write("\ufeff")  # Excel recognises UTF-8 Chinese column names.
    writer = csv.writer(output)
    writer.writerow(["出发日期", "查询航线", "实际行程", "航班组合", "舱等", "每段舱位", "币种",
                     "整程含税价", "票面价", "税费", "起飞时间（当地）", "到达时间（当地）",
                     "优惠说明", "实际承运", "采集时间（北京时间）", "快照编号"])
    cabins = {"Economy": "经济舱", "Business": "商务舱", "First": "头等舱"}
    for offer, snap in rows:
        p = offer.payload
        segments = p.get("segments", [])
        departure = segments[0].get("departure", {}) if segments else {}
        arrival = segments[-1].get("arrival", {}) if segments else {}
        values = [str(offer.flight_date), f"{snap.dpt}-{snap.arr}", " → ".join(p.get("route", [])),
                  p.get("flightNo", ""), " / ".join(cabins.get(c, c) for c in p.get("cabinTypes", [])),
                  " / ".join(p.get("cabinCodes", [])), p.get("currency", ""), p.get("totalAmount", ""),
                  p.get("baseAmount", ""), p.get("taxAmount", ""), departure.get("aircraftScheduledDateTime", ""),
                  arrival.get("aircraftScheduledDateTime", ""),
                  "；".join(f"{x.get('title', '')}：{x.get('description', '')}" for x in p.get("promotions", [])),
                  "全程厦航" if offer.all_mf else "含其他航司", offer.created_at.isoformat(sep=" "), offer.query_id]
        # Quote CSV normally and neutralise spreadsheet formula interpretation.
        writer.writerow(["'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v for v in values])
    return output.getvalue()


def serialize_task(t):
    return {"id": t.id, "name": t.name, "routes": t.routes, "routeIds": [r["id"] for r in t.routes],
            "windowMode": t.window_mode, "daysAhead": t.days_ahead, "daysCount": t.days_count,
            "fixedDateFrom": str(t.fixed_date_from) if t.fixed_date_from else None,
            "fixedDateTo": str(t.fixed_date_to) if t.fixed_date_to else None,
            "intervalDays": t.interval_days, "timeOfDay": t.time_of_day.strftime("%H:%M"),
            "minDelaySec": t.min_delay_sec, "maxDelaySec": t.max_delay_sec, "mfOnly": bool(t.mf_only),
            "restEvery": t.rest_every, "restMinSeconds": t.rest_min_seconds, "restMaxSeconds": t.rest_max_seconds,
            "repeatCollection": bool(t.repeat_collection),
            "failureRetryMinutes": t.retry_minutes, "failureRetryHours": (t.retry_minutes + 59) // 60,
            "retryLogId": t.retry_log_id,
            "enabled": bool(t.enabled), "status": t.status, "lastStatus": t.last_status,
            "nextRunAt": t.next_run_at.isoformat() if t.next_run_at else None,
            "lastRunAt": t.last_run_at.isoformat() if t.last_run_at else None}


def apply_task(db, task, body):
    if not body.name.strip():
        raise HTTPException(400, "任务名称不能为空")
    if body.minDelaySec > body.maxDelaySec:
        raise HTTPException(400, "最小间隔不能大于最大间隔")
    # Older clients omit all rest fields when updating an existing task.
    def rest_value(field, column):
        return getattr(body, field) if task.id is None or field in body.model_fields_set else getattr(task, column)

    rest_every = rest_value("restEvery", "rest_every")
    rest_min = rest_value("restMinSeconds", "rest_min_seconds")
    rest_max = rest_value("restMaxSeconds", "rest_max_seconds")
    if rest_min > rest_max:
        raise HTTPException(400, "额外休息的最短时长不能大于最长时长")
    if body.windowMode not in ("rolling", "fixed"):
        raise HTTPException(400, "日期模式无效")
    try:
        tod = datetime.strptime(body.timeOfDay, "%H:%M").time()
    except ValueError:
        raise HTTPException(400, "执行时间格式应为 HH:MM")
    if body.windowMode == "fixed":
        if not body.fixedDateFrom:
            raise HTTPException(400, "请选择固定起始日期")
        start = valid_date(body.fixedDateFrom)
        end = valid_date(body.fixedDateTo or start)
        days = (end-start).days + 1
        if not 1 <= days <= 30:
            raise HTTPException(400, "固定日期段必须为 1–30 天")
    else:
        days = body.daysCount
        if body.daysAhead + days - 1 > 90:
            raise HTTPException(400, "窗口结束日期不能超过未来 90 天")
    selected, seen = [], set()
    for pid in dict.fromkeys(body.routeIds):
        p = db.get(QueryParam, pid)
        if not p or not p.enabled:
            raise HTTPException(400, f"航线 #{pid} 已不存在或已停用，请重新选择")
        dpt, arr = airport(p.dpt), airport(p.arr)
        if dpt == arr:
            raise HTTPException(400, "出发与到达不能相同")
        if (dpt, arr) not in seen:
            seen.add((dpt, arr))
            selected.append({"id": pid, "dpt": dpt, "arr": arr})
    task.name, task.routes = body.name.strip(), selected
    task.window_mode, task.days_ahead, task.days_count = body.windowMode, body.daysAhead, body.daysCount
    task.fixed_date_from = body.fixedDateFrom if body.windowMode == "fixed" else None
    task.fixed_date_to = (body.fixedDateTo or body.fixedDateFrom) if body.windowMode == "fixed" else None
    task.interval_days, task.time_of_day = body.intervalDays, tod
    task.min_delay_sec, task.max_delay_sec = body.minDelaySec, body.maxDelaySec
    task.rest_every, task.rest_min_seconds, task.rest_max_seconds = rest_every, rest_min, rest_max
    if task.id is None or "repeatCollection" in body.model_fields_set:
        task.repeat_collection = int(body.repeatCollection)
    if task.enabled and not body.enabled:
        task.retry_log_id = None
    task.mf_only, task.enabled = int(body.mfOnly), int(body.enabled)
    if body.failureRetryMinutes is not None:
        task.failure_retry_minutes = body.failureRetryMinutes
    elif task.id is None or "failureRetryHours" in body.model_fields_set:
        task.failure_retry_minutes = body.failureRetryHours * 60
    update_run_time(db, task)


def update_run_time(db, task):
    if task.retry_log_id and task.retry_minutes:
        log = db.get(XiamenTaskLog, task.retry_log_id)
        if log and log.finished_at:
            task.next_run_at = log.finished_at + timedelta(minutes=task.retry_minutes)
            return
    task.retry_log_id = None
    task.next_run_at = scheduler.next_time(task) if task.enabled else None


class FailureRetryIn(BaseModel):
    minutes: int | None = Field(default=None, ge=0, le=43200, strict=True)
    hours: int | None = Field(default=None, ge=0, le=720, strict=True)


@router.put("/tasks/{task_id}/failure-retry")
def configure_failure_retry(task_id: int, body: FailureRetryIn, user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        task = db.get(XiamenTask, task_id, with_for_update=True)
        if not task:
            raise HTTPException(404, "任务不存在")
        if (body.minutes is None) == (body.hours is None):
            raise HTTPException(422, "请指定一个重试间隔")
        task.failure_retry_minutes = body.minutes if body.minutes is not None else body.hours * 60
        if task.retry_log_id:
            update_run_time(db, task)
        db.commit()
        return {"success": True, "message": "失败重试设置已保存"}


@router.get("/tasks")
def tasks(user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        return {"success": True, "data": [serialize_task(t) for t in db.query(XiamenTask).order_by(XiamenTask.id.desc()).all()]}


@router.post("/tasks")
def create_task(body: TaskIn, user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        t = XiamenTask(status="idle", created_at=service.now_cn())
        apply_task(db, t, body)
        db.add(t)
        db.commit()
        return {"success": True, "data": serialize_task(t)}


@router.put("/tasks/{task_id}")
def update_task(task_id: int, body: TaskIn, user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        t = db.get(XiamenTask, task_id)
        if not t:
            raise HTTPException(404, "任务不存在")
        if t.status in scheduler.ACTIVE:
            raise HTTPException(409, "请先停止本次执行，再修改任务")
        apply_task(db, t, body)
        db.commit()
        return {"success": True}


@router.post("/tasks/{task_id}/run")
async def run_task(task_id: int, user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        if not db.get(XiamenTask, task_id):
            raise HTTPException(404, "任务不存在")
    if not scheduler.enqueue(task_id):
        raise HTTPException(409, "任务已经在排队或执行中")
    return {"success": True, "message": "已排队，将按任务设置的请求间隔执行"}


@router.post("/tasks/{task_id}/stop")
async def stop_task(task_id: int, user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        t = db.get(XiamenTask, task_id, with_for_update=True)
        if not t:
            raise HTTPException(404, "任务不存在")
        message = "本次任务已结束"
        if t.status in scheduler.ACTIVE:
            queued = t.status == "queued"
            t.stop_requested, t.status = 1, "stopping"
            db.flush()
            scheduler.recover_abandoned(db, task_id)
            if t.status == "idle":
                message = "已停止，已保留完成的数据"
            elif queued:
                message = "正在取消排队，本次不会发送查询"
            else:
                message = "正在停止，当前操作结束后将保留已完成的数据"
        if t.retry_log_id:
            t.retry_log_id = None
            t.next_run_at = scheduler.next_time(t) if t.enabled else None
            message = "已取消本次自动重试"
        db.commit()
        return {"success": True, "message": message}


class ToggleIn(BaseModel):
    enabled: bool


@router.post("/tasks/{task_id}/toggle")
def toggle_task(task_id: int, body: ToggleIn, user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        t = db.get(XiamenTask, task_id, with_for_update=True)
        if not t:
            raise HTTPException(404, "任务不存在")
        t.enabled = int(body.enabled)
        if not body.enabled:
            t.retry_log_id = None
        if not t.retry_log_id:
            t.next_run_at = scheduler.next_time(t) if body.enabled else None
        if not body.enabled and t.status in scheduler.ACTIVE:
            t.stop_requested, t.status = 1, "stopping"
        db.commit()
        return {"success": True}


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: int, user: User = Depends(auth.get_current_user)):
    try:
        async with scheduler.control_task(task_id):
            with SessionLocal() as db:
                t = db.get(XiamenTask, task_id)
                if not t:
                    raise HTTPException(404, "任务不存在")
                db.delete(t)  # 保留已采集报价与日志
                db.commit()
                return {"success": True}
    except service.CollectionStopped as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/tasks/{task_id}/restart")
async def restart_task(task_id: int, user: User = Depends(auth.get_current_user)):
    try:
        async with scheduler.control_task(task_id):
            with SessionLocal() as db:
                if not db.get(XiamenTask, task_id):
                    raise HTTPException(404, "任务不存在")
            if not scheduler.enqueue(task_id, "restart", controlled=True):
                raise HTTPException(409, "任务正在执行，请稍后再试")
            return {"success": True, "message": "已从头重新排队执行，将按任务的重复采集设置处理"}
    except service.CollectionStopped as exc:
        raise HTTPException(409, str(exc)) from None


def prepare_log(db, task_id, log_id, action):
    if action not in ('resume', 'restart'):
        raise HTTPException(400, "无效操作")
    task, log = db.get(XiamenTask, task_id), db.get(XiamenTaskLog, log_id)
    if not task or not log or log.task_id != task_id:
        raise HTTPException(404, "任务或记录不存在")
    try:
        return scheduler.selected_execution(db, task, log, action)
    except service.CollectionStopped as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/tasks/{task_id}/logs/{log_id}/execution")
def preview_log(task_id: int, log_id: int, action: str = 'resume', user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        return {"success": True, "data": prepare_log(db, task_id, log_id, action)}


class LogExecutionIn(BaseModel):
    action: str
    allowLegacy: bool = False


@router.post("/tasks/{task_id}/logs/{log_id}/execution")
async def execute_log(task_id: int, log_id: int, body: LogExecutionIn, user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        execution = prepare_log(db, task_id, log_id, body.action)
        task = db.get(XiamenTask, task_id)
        if task.status in scheduler.ACTIVE or task_id in scheduler._controls:
            raise HTTPException(409, "请先停止当前任务，等待结束后再执行选中的记录")
        if execution['legacy'] and not body.allowLegacy:
            raise HTTPException(409, "旧记录没有参数快照，请先确认按当前任务配置及原执行日期恢复")
        if not execution['remaining']:
            raise HTTPException(409, "此记录没有未完成的查询；如需重查请选择重新执行此记录")
    if not scheduler.enqueue(task_id, 'resume_log' if body.action == 'resume' else 'rerun_log', execution=execution):
        raise HTTPException(409, "任务正在执行，请稍后再试")
    return {"success": True, "message": f"已按记录 #{log_id} 排队，待查询 {execution['remaining']} 项；原记录保留"}


@router.delete("/tasks/{task_id}/logs/{log_id}")
def delete_task_log(task_id: int, log_id: int, user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        log = db.get(XiamenTaskLog, log_id)
        if not log or log.task_id != task_id:
            raise HTTPException(404, "日志不存在")
        task = db.get(XiamenTask, task_id)
        if log.status in scheduler.ACTIVE or (task and task.status in scheduler.ACTIVE):
            raise HTTPException(409, "请先停止此任务，再删除日志")
        if task and task.retry_log_id == log_id:
            task.retry_log_id = None
            task.next_run_at = scheduler.next_time(task) if task.enabled else None
        db.delete(log)
        db.query(AppSetting).filter_by(setting_key=scheduler.scope_key(log_id)).delete()
        db.commit()
        return {"success": True, "message": "日志已删除，已采集的优惠数据保留"}


@router.get("/tasks/{task_id}/logs")
def task_logs(task_id: int, page: int = Query(1, ge=1), user: User = Depends(auth.get_current_user)):
    with SessionLocal() as db:
        query = db.query(XiamenTaskLog).filter_by(task_id=task_id)
        count = query.count()
        rows = query.order_by(XiamenTaskLog.id.desc()).offset((page - 1) * 50).limit(50).all()
        return {"success": True, "total": count, "data": [{"id": r.id, "trigger": r.trigger_type, "status": r.status,
            "startedAt": r.started_at.isoformat(), "finishedAt": r.finished_at.isoformat() if r.finished_at else None,
            "total": r.total, "completed": r.completed, "offerCount": r.offer_count, "message": r.message,
            "detail": r.detail or []} for r in rows]}


async def check_browser_endpoint(x_xiamen_endpoint: str | None = Header(default=None),
                                 user: User = Depends(auth.require_admin)):
    """Desktop operations bind to the displayed browser when another admin switches."""
    if x_xiamen_endpoint is not None:
        from services.xiamenair import local_browser
        if (x_xiamen_endpoint not in ("server", "local")
                or local_browser.config().get("mode", "server") != x_xiamen_endpoint):
            raise HTTPException(409, "当前采集端已切换，请刷新后再操作")


@router.get("/browser", dependencies=[Depends(check_browser_endpoint)])
async def browser_status(user: User = Depends(auth.require_admin)):
    from services.xiamenair import browser_client
    if not browser_client.enabled():
        return {"success": True, "data": {"enabled": False}}
    try:
        return {"success": True, "data": dict(await browser_client.call("/status"), enabled=True)}
    except Exception:
        from services.xiamenair import local_browser
        return {"success": True, "data": {"enabled": True, "available": False,
                "lastError": "本地采集端无法连接，请检查本机采集程序" if local_browser.selected() else "浏览器服务无法连接，请检查容器状态"}}


class BrowserModeIn(BaseModel):
    maintenance: bool


class AutoLoginConfig(BaseModel):
    enabled: bool = False
    account: str = Field(default="", max_length=128)
    password: SecretStr = SecretStr("")
    consent: bool = False
    clear: bool = False


@router.post("/browser/login/config", dependencies=[Depends(check_browser_endpoint)])
async def auto_login_config(body: AutoLoginConfig, user: User = Depends(auth.require_admin)):
    from services.xiamenair import browser_client
    if not browser_client.enabled():
        raise HTTPException(400, "服务器未启用浏览器模式")
    if service.gate.lock.locked():
        raise HTTPException(409, "请先停止任务并等待当前操作结束")
    async with service.gate.lock:
        payload = body.model_dump(exclude={"password"})
        payload["password"] = body.password.get_secret_value()
        try:
            data = await browser_client.call("/login/config", payload)
        except Exception:
            raise HTTPException(400, "保存失败，请确认账号密码、协议授权及浏览器服务版本；更换账号须填写新密码") from None
        return {"success": True, "data": data}


@router.post("/browser/login", dependencies=[Depends(check_browser_endpoint)])
async def auto_login_test(body: AutoLoginConfig | None = None, user: User = Depends(auth.require_admin)):
    if service.manual_login_active:
        raise HTTPException(409, "正在处理登录，请等待当前登录操作结束")
    service.manual_login_active = True
    try:
        return await manual_login(body)
    finally:
        service.manual_login_active = False


async def manual_login(body):
    from services.xiamenair import browser_client
    if not browser_client.enabled():
        raise HTTPException(400, "服务器未启用浏览器模式")
    # An explicit login action takes over the shared browser after the in-flight
    # request finishes. Preserve progress and stop queued/scheduled repetitions.
    with SessionLocal() as db:
        db.query(XiamenTask).filter(XiamenTask.status.in_(scheduler.ACTIVE)).update(
            {"stop_requested": 1, "status": "stopping", "enabled": 0, "next_run_at": None})
        db.commit()
    try:
        await asyncio.wait_for(service.gate.lock.acquire(), timeout=120)
    except TimeoutError:
        raise HTTPException(409, "已请求暂停采集，但当前请求尚未结束，请稍后再点登录") from None
    try:
        state = service.gate.state()
        try:
            if body is not None and body.model_fields_set:
                payload = body.model_dump(exclude={"password"})
                payload["password"] = body.password.get_secret_value()
                await browser_client.call("/login/config", payload)
            result = await browser_client.call("/login", {"manual": True})
        except Exception:
            raise HTTPException(503, "无法发起登录，请检查账号密码和协议授权是否已保存，以及浏览器服务是否可用") from None
        if result.get("success") and state.get("errorKind") == "session":
            state.update(blocked=False, reason="", errorKind="")
            service.gate.save(state)
        return result
    finally:
        service.gate.lock.release()


class SmsLoginIn(BaseModel):
    challengeId: str = Field(max_length=128)
    code: SecretStr


@router.post("/browser/login/sms", dependencies=[Depends(check_browser_endpoint)])
async def sms_login(body: SmsLoginIn, user: User = Depends(auth.require_admin)):
    from services.xiamenair import browser_client
    code = body.code.get_secret_value().strip()
    if not re.fullmatch(r"[0-9]{4,8}", code):
        raise HTTPException(400, "请输入 4–8 位数字短信验证码")
    if not browser_client.enabled():
        raise HTTPException(400, "服务器未启用浏览器模式")
    if service.gate.lock.locked():
        raise HTTPException(409, "请等待当前操作结束")
    async with service.gate.lock:
        try:
            result = await browser_client.call('/login/sms', {'challengeId': body.challengeId, 'code': code})
        except Exception:
            raise HTTPException(409, "验证码未提交，请刷新浏览器状态；页面可能已变化、正在处理或提交次数过多") from None
        state = service.gate.state()
        if result.get("success") and state.get("errorKind") == "session":
            state.update(blocked=False, reason="", errorKind="")
            service.gate.save(state)
        # Never clear risk cooldown or automatically enable scheduled tasks.
        return result


@router.post("/browser/window/reset", dependencies=[Depends(check_browser_endpoint)])
async def reset_browser_window(user: User = Depends(auth.require_admin)):
    from services.xiamenair import browser_client
    if not browser_client.enabled():
        raise HTTPException(400, "服务器未启用浏览器模式")
    if service.gate.lock.locked():
        raise HTTPException(409, "请先停止任务并等待当前查询结束")
    async with service.gate.lock:
        try:
            await browser_client.call("/window/reset", {})
        except Exception:
            raise HTTPException(503, "重置失败，请确认浏览器服务已更新且没有任务在执行")
    return {"success": True, "message": "已恢复浏览器窗口位置与大小，请查看远程桌面"}


@router.post("/recover")
async def recover(user: User = Depends(auth.require_admin)):
    """Explicit operator recovery; do not launch tasks or reset counters."""
    from services.xiamenair import browser_client
    if service.gate.lock.locked():
        raise HTTPException(409, "请先停止任务并等待当前查询结束，再恢复")
    async with service.gate.lock:
        with SessionLocal() as db:
            if db.query(XiamenTask).filter(XiamenTask.status.in_(scheduler.ACTIVE)).first():
                raise HTTPException(409, "仍有排队或执行中的任务，请先停止，再恢复")
        state = service.gate.state()
        reason = state.get("reason", "")
        if state.get("cooldownUntil", 0) > service.time.time() and (
            state.get("errorKind") == "risk" or any(word in reason for word in ("限流", "验证要求", "风控"))
        ):
            raise HTTPException(409, "当前为航司限流或验证冷却，需完成验证并等待冷却结束；普通解析及网络错误可直接恢复")
        if browser_client.enabled():
            try:
                await browser_client.call("/mode", {"maintenance": False})
            except Exception:
                raise HTTPException(503, "浏览器服务未就绪，未清除错误；请检查服务并完成登录后重试")
        elif not service.public_settings()["configured"]:
            raise HTTPException(409, "请先保存当前采集端的有效凭据，再恢复")
        state.update(blocked=False, cooldownUntil=0, reason="", errorKind="")
        service.gate.save(state)
        return {"success": True, "message": "已清除错误并恢复查询；请执行一次验证。定时任务需自行启用，已有数据及今日计数保留。"}


@router.post("/browser/mode", dependencies=[Depends(check_browser_endpoint)])
async def browser_mode(body: BrowserModeIn, user: User = Depends(auth.require_admin)):
    from services.xiamenair import browser_client
    if not browser_client.enabled():
        raise HTTPException(400, "服务器未启用浏览器模式")
    if service.gate.lock.locked():
        raise HTTPException(409, "请先停止任务并等待当前查询结束")
    async with service.gate.lock:
        try:
            result = await browser_client.call("/mode", body.model_dump())
        except Exception:
            raise HTTPException(503, "浏览器服务不可用或仍在查询，请稍后检查")
        if not body.maintenance:
            state = service.gate.state()
            state["blocked"] = False
            if state.get("cooldownUntil", 0) <= service.time.time():
                state["reason"] = ""
            service.gate.save(state)
        return {"success": True, "data": result}
