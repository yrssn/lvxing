"""独立厦航任务队列，既不调用也不改变九旅行的调度器。"""
import asyncio
import json
import copy
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta

from models import AppSetting, XiamenQuery, XiamenTask, XiamenTaskLog
from services.xiamenair import collector as xiamenair

_loop_task = None
_jobs = {}
_controls = set()
_execution_lock = asyncio.Lock()
ACTIVE = ("queued", "running", "stopping")
NETWORK_RETRIES = 2


def next_time(task, now=None):
    now = now or xiamenair.now_cn()
    candidate = datetime.combine(now.date(), task.time_of_day)
    if candidate <= now:
        candidate += timedelta(days=task.interval_days)
    return candidate


def task_dates(task, today=None):
    today = today or xiamenair.now_cn().date()
    if task.window_mode == "fixed":
        start, end = task.fixed_date_from, task.fixed_date_to or task.fixed_date_from
    else:
        start = today + timedelta(days=task.days_ahead)
        end = start + timedelta(days=task.days_count - 1)
    # 固定日期监控自动跳过已过期的航班日期。
    return [start + timedelta(days=i) for i in range((end - start).days + 1)
            if start + timedelta(days=i) >= today]


def stop_requested(task_id):
    from core.db import SessionLocal
    with SessionLocal() as db:
        task = db.get(XiamenTask, task_id)
        return not task or bool(task.stop_requested)


def scope_key(log_id):
    return f"xiamen_log_scope_{log_id}"


def task_scope(task, today=None):
    return {"routes": copy.deepcopy(task.routes), "dates": [str(d) for d in task_dates(task, today)],
            "mfOnly": bool(task.mf_only), "repeatCollection": bool(task.repeat_collection),
            "minDelaySec": task.min_delay_sec, "maxDelaySec": task.max_delay_sec,
            "restEvery": task.rest_every, "restMinSeconds": task.rest_min_seconds, "restMaxSeconds": task.rest_max_seconds}


def scope_json(config):
    # app_setting is MySQL TEXT. Completed rows belong in the log's JSON detail.
    return json.dumps({k: v for k, v in config.items() if k != "resumed"}, separators=(",", ":"))


def completed_items(db, items, keys, mf_only):
    ids = {item["queryId"] for item in items if item.get("queryId")}
    if not ids:
        return {}
    sources = xiamenair.query_sources(xiamenair.miniapp.selected())
    snapshots = db.query(XiamenQuery).filter(
        XiamenQuery.id.in_(ids), XiamenQuery.source.in_(sources), XiamenQuery.mf_only == int(mf_only))
    valid = {q.id: (q.dpt, q.arr, str(q.flight_date)) for q in snapshots}
    completed = {}
    for item in items:
        key = (item.get("dpt"), item.get("arr"), item.get("flightDate"))
        if key in keys and valid.get(item.get("queryId")) == key:
            completed.setdefault(key, item)
    return completed


def selected_execution(db, task, log, action):
    if log.status in ACTIVE:
        raise xiamenair.CollectionStopped("此记录仍在执行，请先停止并等待结束", "busy")
    row = db.query(AppSetting).filter_by(setting_key=scope_key(log.id)).first()
    legacy = row is None
    scope = json.loads(row.setting_value) if row else task_scope(task, log.started_at.date())
    # Snapshots created before these options existed used the original fixed policy.
    scope.setdefault("restEvery", 10)
    scope.setdefault("repeatCollection", False)
    scope.setdefault("restMinSeconds", 180)
    scope.setdefault("restMaxSeconds", 300)
    keys = {(r['dpt'], r['arr'], d) for r in scope['routes'] for d in scope['dates']}
    if legacy and (len(keys) != log.total or any(
            (d.get('dpt'), d.get('arr'), d.get('flightDate')) not in keys for d in log.detail or [])):
        raise xiamenair.CollectionStopped("旧记录未保存完整参数，且与当前任务不匹配；请用任务的重新执行功能", "configuration")
    today = xiamenair.now_cn().date()
    scope['dates'] = [d for d in scope['dates'] if today <= date.fromisoformat(d) <= today + timedelta(days=90)]
    keys = {(r['dpt'], r['arr'], d) for r in scope['routes'] for d in scope['dates']}
    if not keys:
        raise xiamenair.CollectionStopped("此记录的航班日期已过期，没有可执行的查询", "configuration")
    resumed = []
    if action == 'resume':
        items = (log.detail or []) + scope.get("resumed", [])  # Older snapshots also held rows.
        resumed = list(completed_items(db, items, keys, scope["mfOnly"]).values())
    return dict(scope, resumed=resumed, sourceLogId=log.id, legacy=legacy,
                total=len(keys), remaining=len(keys) - len(resumed))


def enqueue(task_id, trigger="manual", controlled=False, execution=None):
    from core.db import SessionLocal
    if task_id in _controls and not controlled:
        return False
    with SessionLocal() as db:
        ready = db.query(XiamenTask).filter_by(id=task_id, status="idle")
        updates = {"status": "queued", "stop_requested": 0, "retry_log_id": None}
        if trigger == "schedule":
            task = ready.filter(XiamenTask.next_run_at <= xiamenair.now_cn()).first()
            if not task:
                return False
            ready = ready.filter_by(next_run_at=task.next_run_at, retry_log_id=task.retry_log_id)
            if task.retry_log_id:
                source = db.get(XiamenTaskLog, task.retry_log_id)
                try:
                    if not source or source.task_id != task.id:
                        raise xiamenair.CollectionStopped("原执行记录已删除", "configuration")
                    execution = selected_execution(db, task, source, "resume")
                except xiamenair.CollectionStopped as exc:
                    if source and source.task_id == task.id:
                        source.message = f"延时续跑已取消。{exc}"
                    ready.update({"retry_log_id": None, "next_run_at": next_time(task) if task.enabled else None})
                    db.commit()
                    return False
                trigger = "retry"
            else:
                ready = ready.filter_by(enabled=1)
        else:
            task = ready.first()
            if task and task.retry_log_id:
                updates["next_run_at"] = next_time(task) if task.enabled else None
        count = ready.update(updates)
        db.commit()
    if not count:
        return False
    job = asyncio.create_task(run_task(task_id, trigger, execution))
    _jobs[task_id] = job
    def forget(finished):
        if _jobs.get(task_id) is finished:
            _jobs.pop(task_id, None)
        if not finished.cancelled() and (error := finished.exception()):
            print(f"[xiamenair] 任务 #{task_id} 异常退出: {type(error).__name__}")
    job.add_done_callback(forget)
    return True


def recover_abandoned(db, task_id=None):
    """Run on the single scheduler event loop, never in a request thread."""
    active = db.query(XiamenTask).filter(XiamenTask.status.in_(ACTIVE))
    if task_id is not None:
        active = active.filter_by(id=task_id)
    now = xiamenair.now_cn()
    for task in active.with_for_update().all():
        job = _jobs.get(task.id)
        if job and not job.done():
            continue
        if task.stop_requested or task.status == "stopping":
            status, message = "cancelled", "已停止，已完成的数据保留"
            if task.enabled and (not task.next_run_at or task.next_run_at <= now):
                task.next_run_at = next_time(task, now)
        else:
            status, message = "interrupted", "执行意外中断，已保留进度，请检查后续跑"
            task.enabled, task.next_run_at = 0, None
        task.status, task.stop_requested, task.last_status = "idle", 0, status
        db.query(XiamenTaskLog).filter(
            XiamenTaskLog.task_id == task.id, XiamenTaskLog.status.in_(ACTIVE)
        ).update({"status": status, "message": message, "finished_at": now})


@asynccontextmanager
async def control_task(task_id):
    """Serialize delete/restart and wait for the old runner before changing rows."""
    from core.db import SessionLocal
    if task_id in _controls:
        raise xiamenair.CollectionStopped("此任务正在停止、重启或删除，请稍候", "busy")
    _controls.add(task_id)
    try:
        with SessionLocal() as db:
            task = db.get(XiamenTask, task_id)
            if task and task.status in ACTIVE:
                task.stop_requested, task.status, task.enabled, task.next_run_at = 1, "stopping", 0, None
                db.commit()
        job = _jobs.get(task_id)
        if job and not job.done():
            try:
                await asyncio.wait_for(asyncio.shield(job), timeout=240)
            except TimeoutError:
                raise xiamenair.CollectionStopped("已请求停止，当前请求尚未结束，请稍后重试", "busy") from None
        with SessionLocal() as db:
            recover_abandoned(db, task_id)
            db.commit()
            task = db.get(XiamenTask, task_id)
            if task and task.status in ACTIVE:
                raise xiamenair.CollectionStopped("任务仍在停止中，请稍后重试", "busy")
        yield
    finally:
        _controls.discard(task_id)


async def collect_task_item(item, flight_date, mf_only, task_id, lo, hi, rest, repeat_collection, progress,
                            fresh_login=False, retry_page=False):
    def stopped():
        return stop_requested(task_id)

    attempt = 0
    page_retried = False
    login_retry_used = False
    login_cooldown_waited = False
    while True:
        if stopped():
            raise xiamenair.CollectionStopped("已停止，已完成的数据保留", "cancelled")
        retry_label = "查询页缺少 uds，换新页面重试，" if page_retried else ""
        if attempt:
            item["retryCount"] = attempt
            retry_label = f"连接中断，自动重试 {attempt}/{NETWORK_RETRIES}，"
        try:
            result = await xiamenair.collect(
                item["dpt"], item["arr"], flight_date, mf_only, task_id, lo, hi,
                stopped=stopped, progress=lambda msg: progress(retry_label + msg), rest=rest,
                repeat_collection=repeat_collection, **({"fresh_login": True} if fresh_login else {}))
        except xiamenair.LoginRetry as exc:
            if exc.reason != "cooldown":
                fresh_login = False
            if exc.reason == "cooldown":
                if login_cooldown_waited:
                    raise xiamenair.CollectionStopped(f"登录仍在冷却。{exc}", "login_retry") from None
                login_cooldown_waited = True
                action = "等待登录间隔"
            else:
                if login_retry_used:
                    raise xiamenair.CollectionStopped(f"自动恢复登录后仍未成功。{exc}", "login_retry") from None
                login_retry_used = True
                action = "将复核官网会员状态" if exc.reason == "unconfirmed_after_submit" else "将重新打开登录页再试一次"
            until = xiamenair.gate.clock() + exc.delay
            when = datetime.fromtimestamp(until, xiamenair.CN_TZ).strftime("%H:%M:%S")
            progress(f"{exc}。{action}，预计 {when} 继续")
            # The browser and request gate are free while this task waits.
            xiamenair.gate.login_retry_at = until
            try:
                await xiamenair.gate.wait(until, stopped)
            finally:
                xiamenair.gate.login_retry_at = None
        except xiamenair.CollectionStopped as exc:
            if exc.kind == "query_page" and retry_page and not page_retried:
                # Each browser query opens a fresh tab. Go through the shared request
                # gate again so the previous request's spacing, rest and stop apply.
                page_retried = True
                item["pageRetryMessage"] = str(exc)
                fresh_login = True
                continue
            if exc.kind != "transient_network":
                raise
            if attempt == NETWORK_RETRIES:
                item.update(skipped=True, error=f"已重试 {attempt} 次，跳过本条。{exc}")
                return item["error"]
            attempt += 1
        else:
            item.update(queryId=result["queryId"], rowCount=result["rowCount"], cached=result["cached"])
            if result.get("reuse") == "history":
                item.update(reuse="history", capturedAt=result["capturedAt"])
            return result["message"]


async def run_task(task_id, trigger, execution=None):
    from core.db import SessionLocal
    log_id = None
    status, message, detail = "success", "", []
    failure_kind = None
    completed = offer_count = total = 0

    def progress(text):
        with SessionLocal() as db:
            log = db.get(XiamenTaskLog, log_id)
            log.message = text[:500]
            db.commit()

    try:
        # Create the log and its scope atomically, including progress inherited while queued.
        with SessionLocal() as db:
            task = db.get(XiamenTask, task_id)
            if not task:
                return
            initial_scope = execution if execution is not None else task_scope(task)
            total = len(initial_scope["routes"]) * len(initial_scope["dates"])
            detail = [dict(item, resumed=True) for item in initial_scope.get("resumed", [])]
            completed = len(detail)
            offer_count = sum(item.get("rowCount", 0) for item in detail)
            log = XiamenTaskLog(task_id=task_id, trigger_type=trigger, status="queued",
                                total=total, completed=completed, offer_count=offer_count, detail=detail,
                                message="已排队，等待其他厦航任务完成", started_at=xiamenair.now_cn())
            db.add(log)
            db.flush()
            db.add(AppSetting(setting_key=scope_key(log.id), setting_value=scope_json(initial_scope)))
            db.commit()
            log_id = log.id
        while _execution_lock.locked():
            if stop_requested(task_id):
                raise xiamenair.CollectionStopped("已取消排队，未发送请求", "cancelled")
            await asyncio.sleep(1)
        async with _execution_lock:
            if stop_requested(task_id):
                raise xiamenair.CollectionStopped("已取消排队，未发送请求", "cancelled")
            with SessionLocal() as db:
                task = db.get(XiamenTask, task_id, with_for_update=True)
                if not task or task.stop_requested:
                    raise xiamenair.CollectionStopped("已取消排队，未发送请求", "cancelled")
                task.status = "running"
                retry_page = bool(task.failure_retry_hours)
                task.last_run_at = xiamenair.now_cn()
                # Resume only the latest incomplete run with exactly the same route/date scope.
                config = execution if execution is not None else task_scope(task)
                dates = [date.fromisoformat(d) for d in config['dates'] if date.fromisoformat(d) >= xiamenair.now_cn().date()]
                routes = list(config['routes'])
                mf_only, lo, hi = config['mfOnly'], config['minDelaySec'], config['maxDelaySec']
                rest = xiamenair.RequestRest(config['restEvery'], config['restMinSeconds'], config['restMaxSeconds'])
                saved_scope = db.query(AppSetting).filter_by(setting_key=scope_key(log_id)).one()
                saved_scope.setting_value = scope_json(dict(config, dates=[str(d) for d in dates]))
                previous = db.query(XiamenTaskLog).filter(
                    XiamenTaskLog.task_id == task_id, XiamenTaskLog.id < log_id
                ).order_by(XiamenTaskLog.id.desc()).first()
                resumed = {}
                scope = {(r["dpt"], r["arr"], str(d)) for d in dates for r in routes}
                if execution is not None:
                    resumed = {(old['dpt'], old['arr'], old['flightDate']): old for old in detail}
                if (execution is None and trigger != "restart" and previous and previous.started_at.date() == xiamenair.now_cn().date()
                        and previous.total == len(scope)
                        and previous.status in ("blocked", "interrupted", "cancelled", "failed")):
                    resumed = completed_items(db, previous.detail or [], scope, mf_only)
                detail = [dict(item, resumed=True) for key, item in resumed.items() if key in scope]
                completed = len(detail)
                offer_count = sum(item.get("rowCount", 0) for item in detail)
                total = len(routes) * len(dates)
                log = db.get(XiamenTaskLog, log_id)
                log.status, log.total = "running", total
                log.completed, log.offer_count, log.detail = completed, offer_count, list(detail)
                db.commit()
                # expire_on_commit=False，复制执行配置后关闭连接。
            if not dates:
                message = "固定日期段已结束，任务已自动停用"
                with SessionLocal() as db:
                    task = db.get(XiamenTask, task_id)
                    task.enabled = 0
                    db.commit()
            for flight_date in dates:
                for route in routes:
                    if (route["dpt"], route["arr"], str(flight_date)) in resumed:
                        continue
                    await asyncio.sleep(0)  # Cache-only stretches must still allow stop requests.
                    if stop_requested(task_id):
                        raise xiamenair.CollectionStopped("已停止；已完成的数据保留", "cancelled")
                    prefix = f"{completed + 1}/{total} {route['dpt']}→{route['arr']} {flight_date}："
                    item = {"dpt": route["dpt"], "arr": route["arr"], "flightDate": str(flight_date)}
                    try:
                        item_message = await collect_task_item(
                            item, flight_date, mf_only, task_id, lo, hi, rest, config['repeatCollection'],
                            lambda msg: progress(prefix + msg), fresh_login=trigger in ("retry", "resume_log"),
                            retry_page=retry_page)
                    except xiamenair.CollectionStopped as e:
                        item["error"] = str(e)
                        detail.append(item)
                        raise
                    completed += 1
                    offer_count += item.get("rowCount", 0)
                    detail.append(item)
                    with SessionLocal() as db:
                        log = db.get(XiamenTaskLog, log_id)
                        log.completed, log.offer_count, log.detail = completed, offer_count, list(detail)
                        log.message = prefix + item_message
                        db.commit()
            if not message:
                skipped = sum(1 for item in detail if item.get("skipped"))
                if skipped:
                    message = f"已处理 {completed}/{total} 条，成功 {completed - skipped} 条，网络中断跳过 {skipped} 条，获得 {offer_count} 条优惠（含复用缓存）"
                else:
                    reused = sum(1 for item in detail if item.get("resumed") or item.get("cached"))
                    message = f"完成 {completed}/{total} 项，其中复用 {reused} 项，合计 {offer_count} 条优惠"
    except xiamenair.CollectionStopped as e:
        status = "cancelled" if e.kind == "cancelled" else "blocked"
        failure_kind = e.kind
        message = str(e)
    except asyncio.CancelledError:
        status, message = "interrupted", "服务停止，任务已暂停；已完成的数据保留，请检查后重新启用"
        with SessionLocal() as db:
            task = db.get(XiamenTask, task_id)
            if task:
                task.enabled = 0
                db.commit()
        raise
    except Exception as e:
        # 不打印外部请求头、Cookie、SQL 参数或原始响应。
        failure_kind = "failed"
        status, message = "failed", "内部处理失败，任务已停止（" + type(e).__name__ + "）"
    finally:
        with SessionLocal() as db:
            task = db.get(XiamenTask, task_id, with_for_update=True)
            log = db.get(XiamenTaskLog, log_id) if log_id else None
            if task and log_id is None:
                log = XiamenTaskLog(task_id=task_id, trigger_type=trigger, total=total,
                                    started_at=xiamenair.now_cn())
                db.add(log)
            if task and task.stop_requested and status in ("blocked", "failed"):
                status, message = "cancelled", "已停止，已完成的数据保留"
                failure_kind = "cancelled"
            if log:
                log.status, log.message, log.detail = status, message, list(detail)
                log.completed, log.offer_count = completed, offer_count
                log.finished_at = xiamenair.now_cn()
            if task:
                retry = (log_id and failure_kind in ("login_retry", "network", "failed", "query_page") and task.failure_retry_hours
                         and not task.stop_requested and trigger != "retry")
                if retry:
                    task.retry_log_id = log_id
                    task.next_run_at = log.finished_at + timedelta(hours=task.failure_retry_hours)
                    log.message = f"{message}。将在 {task.next_run_at:%Y-%m-%d %H:%M} 从此记录自动续跑"
                elif failure_kind in ("session", "risk", "schema", "configuration", "browser", "login_retry"):
                    task.enabled = 0
                    log.message = message + "；任务已停用，处理后手动启用"
                task.status, task.stop_requested, task.last_status = "idle", 0, status
                if not retry and (trigger in ("schedule", "retry") or not task.enabled or
                                  (task.next_run_at and task.next_run_at <= xiamenair.now_cn())):
                    task.next_run_at = next_time(task) if task.enabled else None
            db.commit()


async def loop():
    from core.db import SessionLocal
    while True:
        try:
            with SessionLocal() as db:
                recover_abandoned(db)
                db.commit()
                ids = [row[0] for row in db.query(XiamenTask.id).filter(
                    (XiamenTask.enabled == 1) | XiamenTask.retry_log_id.isnot(None), XiamenTask.status == "idle",
                    XiamenTask.next_run_at <= xiamenair.now_cn()).order_by(XiamenTask.next_run_at).all()]
            for task_id in ids:
                enqueue(task_id, "schedule")
        except Exception as e:
            print("[xiamenair] 调度检查失败:", type(e).__name__)
        await asyncio.sleep(15)


def start():
    global _loop_task
    from core.db import SessionLocal
    with SessionLocal() as db:
        recover_abandoned(db)
        db.query(XiamenTaskLog).filter(XiamenTaskLog.status.in_(ACTIVE)).update(
            {"status": "interrupted", "message": "服务重启中断，请检查已采集记录后手动启用任务", "finished_at": xiamenair.now_cn()})
        db.commit()
    _loop_task = asyncio.create_task(loop())


async def stop():
    global _loop_task
    jobs = list(_jobs.values()) + ([_loop_task] if _loop_task else [])
    for job in jobs:
        job.cancel()
    if jobs:
        await asyncio.gather(*jobs, return_exceptions=True)
    _loop_task = None
