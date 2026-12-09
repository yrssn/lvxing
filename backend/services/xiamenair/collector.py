"""厦航独立采集服务：会话、持久化限速、优惠快照。必须单 worker 运行。"""
import asyncio
import json
import random
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import NamedTuple

import httpx
from services.xiamenair import browser_client
from services.xiamenair import miniapp

from models import AppSetting, XiamenOffer, XiamenQuery
from services.xiamenair.parser import ResponseFormatError, parse_offers

URL = "https://csapi-2a.xiamenair.com/offer/api/v3/offer/shopping"
MAX_DAYS = 30
SESSION_KEY = "xiamenair_session"
STATE_KEY = "xiamenair_rate_state"
manual_login_active = False
CN_TZ = timezone(timedelta(hours=8))


def now_cn():
    return datetime.now(CN_TZ).replace(tzinfo=None)


class CollectionStopped(Exception):
    def __init__(self, message, kind="stopped", retry_after=0):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


class LoginRetry(CollectionStopped):
    def __init__(self, message, delay, reason):
        super().__init__(message, "session")
        self.delay = delay
        self.reason = reason


def read_setting(key):
    from core.db import SessionLocal
    with SessionLocal() as db:
        row = db.query(AppSetting).filter_by(setting_key=key).first()
        return json.loads(row.setting_value) if row and row.setting_value else {}


def write_setting(key, value):
    from core.db import SessionLocal
    with SessionLocal() as db:
        row = db.query(AppSetting).filter_by(setting_key=key).first()
        if row is None:
            row = AppSetting(setting_key=key)
            db.add(row)
        row.setting_value = json.dumps(value, ensure_ascii=False)
        db.commit()


def request_body(origin, destination, flight_date):
    return {
        "shoppingPreference": {
            "pricingMode": "Money", "wantSoldOut": True, "accountCodeSlogan": "",
            "connectionPreference": {"maxConnectionQuantity": -1},
            "flightPreference": {"cabinCombineMode": "Cabin", "lowestFare": False,
                                 "carrierPreferences": [{"carrierCode": "TKT_SHOPPING_CARRIERS_IN"}]},
        },
        "cabinClasses": ["Economy", "Business", "First"],
        "passengerCount": {"adult": 1, "child": 0, "infant": 0},
        "itineraries": [{"departureDate": str(flight_date), "origin": {"airport": {"code": origin}},
                         "destination": {"airport": {"code": destination}}, "segments": []}],
        "verifyInfo": None, "passengers": [],
    }


def response_error(response, data):
    """不要把 HTTP 200 当作业务成功，也不要把限流当作无优惠。"""
    code, tip = data.get("code"), str(data.get("tip", "")).lower()
    if response.status_code == 200 and data.get("success") is True and code == 0:
        return None
    # Preserve explicit rate-limit/verification signals, even if the tip also
    # mentions a token. Do not expose upstream text that may contain credentials.
    if response.status_code in (403, 429) or any(k in tip for k in ("captcha", "验证", "频繁", "风控")):
        return "risk", "厦航返回限流或验证要求，本次采集已停止并进入冷却"
    safe_code = str(code) if isinstance(code, int) or (isinstance(code, str) and code.isdigit() and len(code) < 12) else "未知"
    detail = f"（HTTP {response.status_code}，业务码 {safe_code}）"
    if "uds-empty" in tip:
        if miniapp.selected():
            return "session", "小程序请求凭据 uds 缺失" + detail + "；请更新同一次抓包的完整凭据"
        return "session", ("厦航拒绝查询：请求凭据 uds 缺失" + detail +
            ("；不等同于账号退出，请检查远程查询页，处理后点击清除错误并恢复" if browser_client.enabled()
             else "；请更新同一次查询的 Cookie 和 uds"))
    if response.status_code == 401 or code == 1001 or (response.status_code == 400 and code == 1003) or "登录" in tip:
        if miniapp.selected():
            return "session", "小程序凭据需要重新认证" + detail + "；请在小程序正常登录并重新抓包，更新完整凭据后恢复采集"
        return "session", "厦航要求重新认证" + detail + "；请检查登录状态，完成登录后恢复采集"
    if "token" in tip:
        if miniapp.selected():
            return "session", "小程序请求令牌异常" + detail + "；请更新同一次抓包的完整凭据后恢复采集"
        return "session", "厦航返回请求令牌异常" + detail + "；请检查查询页及登录状态，不能仅据此确认账号已退出"
    if code == 956100:
        return "risk", "厦航返回限流或验证要求，本次采集已停止并进入冷却"
    if response.status_code != 200 or data.get("success") is not True or code != 0:
        return "upstream", f"厦航接口错误（HTTP {response.status_code}，业务码 {str(code)[:40]}），本次采集已停止，15 分钟后再检查"
    return None


def retry_after_seconds(value, now):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - now)
        except (TypeError, ValueError, OverflowError):
            return 0


class RequestRest(NamedTuple):
    every: int = 10
    min_seconds: int = 180
    max_seconds: int = 300


class RequestGate:
    """所有厦航入口共用一个锁；计数和冷却写库，重启不清空限制。"""
    def __init__(self, load=None, save=None, clock=None, sleep=None, uniform=None):
        self.lock = asyncio.Lock()
        self.login_retry_at = None
        self.load = load or (lambda: read_setting(STATE_KEY))
        self.save = save or (lambda state: write_setting(STATE_KEY, state))
        self.clock = clock or time.time
        self.sleep = sleep or asyncio.sleep
        self.uniform = uniform or random.uniform

    def state(self):
        state = self.load()
        today = datetime.fromtimestamp(self.clock(), CN_TZ).date().isoformat()
        if state.get("day") != today:
            state.update(day=today, count=0)
        return state

    def check(self, state):
        if state.get("blocked"):
            raise CollectionStopped(state.get("reason", "请更新厦航会话"), "session")
        remaining = state.get("cooldownUntil", 0) - self.clock()
        if remaining > 0:
            previous = state.get("errorKind")
            kind = previous if previous in ("network", "upstream") else "cooldown"
            raise CollectionStopped(state.get("reason", "厦航采集冷却中"), kind, remaining)

    async def wait(self, until, stopped=None, progress=None):
        if progress:
            progress("等待请求间隔，预计 " + datetime.fromtimestamp(until, CN_TZ).strftime("%H:%M:%S") + " 发送")
        while self.clock() < until:
            if stopped and stopped():
                raise CollectionStopped("已停止；已完成的数据保留", "cancelled")
            await self.sleep(min(2, until - self.clock()))
        if stopped and stopped():
            raise CollectionStopped("已停止；已完成的数据保留", "cancelled")

    async def send(self, operation, min_delay=30, max_delay=60, stopped=None, progress=None, rest=RequestRest()):
        # 调用方须持锁；首次请求同样等待，多个任务不会各自突发请求。
        state = self.state()
        self.check(state)
        lo = max(0, min_delay)
        hi = max(lo, max_delay)
        until = max(state.get("nextAllowed", 0), self.clock() + self.uniform(lo, hi))
        state["nextAllowed"] = until
        self.save(state)
        await self.wait(until, stopped, progress)
        state = self.state()
        self.check(state)
        state["count"] = state.get("count", 0) + 1
        pause = (self.uniform(rest.min_seconds, rest.max_seconds)
                 if rest.every and state["count"] % rest.every == 0 else 0)
        # 请求前持久化计数及保守的崩溃恢复间隔。
        state["nextAllowed"] = self.clock() + max(90, pause)
        self.save(state)
        if progress:
            progress("正在查询厦航；浏览器模式最多等待 115 秒" if browser_client.enabled() else "正在查询厦航；单次最多等待 45 秒")
        try:
            response = await operation()
            try:
                data = response.json()
                if not isinstance(data, dict):
                    data = {}
            except ValueError:
                data = {}
            error = response_error(response, data)
            if error:
                kind, message = error
                self.fail(state, kind, message, response.headers.get("retry-after"))
                raise CollectionStopped(message, kind, max(0, state.get("cooldownUntil", 0) - self.clock()))
        except CollectionStopped as exc:
            if exc.kind == "startup_login":
                # The worker has not opened a shopping page yet.
                state["count"] -= 1
                state["nextAllowed"] = until
                self.save(state)
            elif exc.kind in ("transient_network", "query_page") and pause:
                state["nextAllowed"] = max(state["nextAllowed"], self.clock() + pause)
                self.save(state)
            raise
        except httpx.HTTPError as exc:
            message = f"厦航网络请求失败（{type(exc).__name__}），已停止；15 分钟冷却后再检查"
            self.fail(state, "network", message)
            raise CollectionStopped(message, "network", state["cooldownUntil"] - self.clock()) from None
        state["nextAllowed"] = self.clock() + max(self.uniform(lo, hi), pause)
        state["reason"] = ""
        self.save(state)
        return data

    def fail(self, state, kind, message, retry_after=None, *, login_endpoint=None):
        state["errorKind"] = kind
        state.pop("loginRetryEndpoint", None)
        if login_endpoint:
            state["loginRetryEndpoint"] = login_endpoint
        if kind == "session":
            state["blocked"] = True
        else:
            delay = 3600 if kind == "risk" else 900
            state["cooldownUntil"] = self.clock() + max(delay, retry_after_seconds(retry_after, self.clock()))
        state["reason"] = message
        self.save(state)


gate = RequestGate()


def public_settings():
    from services.xiamenair import local_browser
    session, state = read_setting(SESSION_KEY), gate.state()
    return {
        "configured": miniapp.configured() if miniapp.selected() else browser_client.enabled() or bool(session.get("cookie") and session.get("uds")),
        "collector": "miniapp" if miniapp.selected() else "browser" if browser_client.enabled() else "http",
        "browserEndpoint": local_browser.config().get("mode", "server"),
        "updatedAt": (read_setting(miniapp.KEY) if miniapp.selected() else session).get("updatedAt", ""), "dailyLimit": None,
        "todayCount": state.get("count", 0), "blocked": bool(state.get("blocked")),
        "reason": state.get("reason", ""), "busy": gate.lock.locked(), "loginBusy": manual_login_active,
        "loginRetryAt": datetime.fromtimestamp(gate.login_retry_at, CN_TZ).isoformat() if gate.login_retry_at else "",
        "cooldownUntil": datetime.fromtimestamp(state["cooldownUntil"], CN_TZ).isoformat() if state.get("cooldownUntil", 0) > time.time() else "",
        "nextAllowed": datetime.fromtimestamp(state["nextAllowed"], CN_TZ).isoformat() if state.get("nextAllowed", 0) > time.time() else "",
    }


async def save_session(cookie, uds):
    if gate.lock.locked():
        raise CollectionStopped("采集中，请先停止任务并等当前请求结束后更新会话", "busy")
    async with gate.lock:
        write_setting(SESSION_KEY, {"cookie": cookie, "uds": uds, "updatedAt": now_cn().isoformat(timespec="seconds")})
        state = gate.state()
        state["blocked"] = False
        if state.get("cooldownUntil", 0) <= time.time():
            state["reason"] = ""
        gate.save(state)  # 更新会话不清空当天计数或风控冷却


def query_sources(use_miniapp):
    return ("mini_task", "mini_man") if use_miniapp else ("task", "manual")


def query_result(query, rows, reuse=None):
    message = f"已保存 {len(rows)} 条限时优惠" if rows else "查询成功，未发现符合条件的限时优惠"
    if reuse:
        message = "复用近 30 天采集结果" if reuse == "history" else "命中近 10 分钟采集结果"
    return {"queryId": query.id, "rowCount": len(rows), "rows": rows, "cached": bool(reuse),
            "reuse": reuse, "capturedAt": query.created_at.isoformat(), "message": message}


async def collect(origin, destination, flight_date, mf_only=True, task_id=None,
                  min_delay=30, max_delay=60, stopped=None, progress=None, manual=False, rest=RequestRest(),
                  repeat_collection=False, fresh_login=False):
    from core.db import SessionLocal
    if manual and gate.lock.locked():
        raise CollectionStopped("厦航已有查询正在等待或执行，请稍后查看任务进度", "busy")
    async with gate.lock:
        if stopped and stopped():
            raise CollectionStopped("已停止；已完成的数据保留", "cancelled")
        use_miniapp = miniapp.selected()
        if task_id is None or not repeat_collection:
            window = timedelta(minutes=10) if task_id is None else timedelta(days=30)
            with SessionLocal() as db:
                recent = db.query(XiamenQuery).filter_by(dpt=origin, arr=destination, flight_date=flight_date,
                                                        mf_only=int(mf_only)).filter(
                    XiamenQuery.source.in_(query_sources(use_miniapp)),
                    XiamenQuery.created_at >= now_cn() - window,
                ).order_by(XiamenQuery.created_at.desc(), XiamenQuery.id.desc()).first()
                if recent:
                    rows = [r.payload for r in db.query(XiamenOffer).filter_by(query_id=recent.id).all()]
                    return query_result(recent, rows, "history" if task_id is not None else "cache")
        session = read_setting(SESSION_KEY)
        if use_miniapp and not miniapp.configured():
            raise CollectionStopped("请先保存小程序采集凭据", "session")
        if not use_miniapp and not browser_client.enabled() and (not session.get("cookie") or not session.get("uds")):
            raise CollectionStopped("请先配置厦航 Cookie 和 uds", "session")
        headers = {"Accept": "application/json, text/plain, */*", "Accept-Language": "zh-CN",
                   "Origin": "https://www.xiamenair.com", "Referer": "https://www.xiamenair.com/",
                   "channel": "PCWEB", "plat": "WEBSITE", "curLanguage": "zh",
                   "device": session.get("device", "45a0c29c983707ed4849da86091a3103"),
                   "Cookie": session.get("cookie", ""), "uds": session.get("uds", ""),
                   "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0"}
        async def operation():
            if use_miniapp:
                return await miniapp.shopping(origin, destination, flight_date)
            if browser_client.enabled():
                try:
                    return await browser_client.shopping(origin, destination, flight_date)
                except httpx.TransportError as exc:
                    if task_id is None:
                        raise
                    raise CollectionStopped(f"采集端连接失败（{type(exc).__name__}）", "network") from None
            async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
                return await client.post(URL, headers=headers, json=request_body(origin, destination, flight_date))
        recovery_message = ""
        try:
            data = await gate.send(operation, min_delay, max_delay, stopped, progress, rest)
        except CollectionStopped as exc:
            if exc.kind not in ("session", "startup_login", "query_page") or not browser_client.enabled():
                raise
            from services.xiamenair import local_browser
            endpoint = "local" if local_browser.selected() else "server"
            state = gate.state()
            resuming_login = (task_id is not None and state.get("blocked") and state.get("errorKind") == "session"
                              and (state.get("loginRetryEndpoint") == endpoint or
                                   str(exc) in ("上次自动登录未成功，请在连接设置检查后手动测试",
                                                "仍未收到官网会员状态确认，请在浏览器检查后手动登录")))
            old_page_failure = (task_id is not None and state.get("blocked") and
                                str(exc).startswith("厦航拒绝查询：请求凭据 uds 缺失（HTTP 200，业务码 956100）"))
            if exc.kind == "session" and not resuming_login and not old_page_failure and not str(exc).startswith("厦航要求重新认证"):
                raise
            if state.get("cooldownUntil", 0) > gate.clock():
                raise CollectionStopped("厦航采集仍在冷却，请等待冷却结束", "cooldown") from None
            if stopped and stopped():
                raise CollectionStopped("已停止；已完成的数据保留", "cancelled")
            if progress:
                progress("正在自动登录厦航，登录后继续当前查询")
            try:
                options = {"manual": False}
                if fresh_login or (task_id is not None and not resuming_login) or exc.kind in ("startup_login", "query_page"):
                    options["freshPage"] = True
                login = await browser_client.call("/login", options)
            except Exception:
                login = {"success": False, "reasonKind": "unavailable", "message": "自动登录服务暂时不可用"}
            # A valid session can redirect past the login form without emitting
            # the member API response. Only a matching shopping result advances the task.
            probe = task_id is not None and not login.get("success") and login.get("reasonKind") in (
                "form_missing", "unconfirmed_after_submit", "confirmation_missing")
            if not login.get("success") and not probe:
                message = login.get("message", "自动登录未成功，请进入连接设置检查")
                delay, reason = login.get("retryAfter"), login.get("reasonKind")
                if (login.get("retryable") is True and type(delay) is int and 0 < delay <= 900
                        and reason in ("transient_before_submit", "form_missing", "unconfirmed_after_submit", "cooldown")):
                    gate.fail(gate.state(), "session", message, login_endpoint=endpoint)
                    if task_id is not None:
                        raise LoginRetry(message, delay, reason) from None
                    raise CollectionStopped(message, "session") from None
                if reason in ("confirmation_missing", "unavailable") or message == "上次自动登录未成功，请在连接设置检查后手动测试":
                    gate.fail(gate.state(), "session", message, login_endpoint=endpoint)
                    raise CollectionStopped(message, "login_retry") from None
                gate.fail(gate.state(), "session", message)
                raise CollectionStopped(message, "session") from None
            state = gate.state()
            state.pop("loginRetryEndpoint", None)
            state.update(blocked=False, reason="", errorKind="")
            gate.save(state)
            if probe:
                recovery_message = "未收到会员确认，已在新页面查到当前航线结果"
                action = "未确认登录，正在新页面试查当前航线和日期"
            else:
                recovery_message = str(exc) if exc.kind == "query_page" else "自动登录后已重新查询"
                action = "登录成功，正在重查当前航线和日期"
            if progress:
                progress(action)
            # The retry still passes the shared interval, count and stop checks.
            try:
                after_login = (lambda text: progress(action + "。" + text)) if progress else None
                data = await gate.send(operation, min_delay, max_delay, stopped, after_login, rest)
            except CollectionStopped as retry_error:
                if retry_error.kind == "query_page" or (
                        retry_error.kind == "session" and str(retry_error).startswith("厦航要求重新认证")):
                    if retry_error.kind == "session":
                        state = gate.state()
                        state.update(blocked=False, reason="", errorKind="")
                        gate.save(state)
                    outcome = "未收到会员确认，新页面试查也未成功" if probe else "会员登录已验证成功，但查询仍失败"
                    raise CollectionStopped(f"{outcome}。{retry_error}", "query_retry") from None
                if retry_error.kind == "session":
                    gate.fail(gate.state(), "session", str(retry_error))
                raise
        try:
            rows = parse_offers(data, mf_only, flight_date)
        except ResponseFormatError as e:
            gate.fail(gate.state(), "schema", str(e))
            raise CollectionStopped(str(e), "schema") from e
        with SessionLocal() as db:
            query = XiamenQuery(dpt=origin, arr=destination, flight_date=flight_date, task_id=task_id,
                                mf_only=int(mf_only), source=("mini_task" if task_id else "mini_man") if use_miniapp else ("task" if task_id else "manual"),
                                row_count=len(rows), created_at=now_cn())
            db.add(query)
            db.flush()
            for row in rows:
                db.add(XiamenOffer(query_id=query.id, flight_date=flight_date, dpt=row["dpt"], arr=row["arr"],
                                   flight_numbers=row["flightNo"], total_amount=row["totalAmount"],
                                   base_amount=row["baseAmount"], currency=row["currency"], all_mf=int(row["allMf"]),
                                   payload=row, created_at=query.created_at))
            db.commit()
            result = query_result(query, rows)
            if recovery_message:
                result["pageRetryMessage"] = recovery_message
            return result
