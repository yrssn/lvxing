"""One visible browser, one persistent profile, no exported cookies or UDS."""
import asyncio
import os
import re
import secrets
import base64
import hashlib
import json
import time
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import date, timedelta
from urllib.parse import urlparse, urlencode

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, SecretStr

HOME = "https://www.xiamenair.com/zh-cn/"
SHOPPING_HOST = "csapi-2a.xiamenair.com"
lock = asyncio.Lock()
context = None
maintenance = True  # Restart always requires explicit operator handover.
last_error = ""
login_state = {"status": "unknown", "message": "尚未验证登录"}
query_state = {"success": False}
pending_sms = None  # Page-bound, in-memory only. Never persist an SMS code.
LOGIN_URL = ("https://ecipuia.xiamenair.com/api/v1/oauth2/authorize?uia_type=st&lang=zh-cn"
             "&client_id=uiaweb_client&redirect_uri=https%3A%2F%2Fwww.xiamenair.com%2Fzh-cn%2Flogin-success.html")


def credentials_path():
    return Path(os.environ.get("BROWSER_CREDENTIALS_FILE", "/data/autologin.enc"))


def credentials_cipher():
    from cryptography.fernet import Fernet
    token = os.environ.get("BROWSER_WORKER_TOKEN", "")
    if not token:
        raise RuntimeError("Missing worker key")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest()))


def load_credentials():
    path = credentials_path()
    return json.loads(credentials_cipher().decrypt(path.read_bytes())) if path.exists() else {}


def store_credentials(value):
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(credentials_cipher().encrypt(json.dumps(value).encode()))
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def public_credentials():
    try:
        value = load_credentials()
        account = value.get("account", "")
        return {"enabled": bool(value.get("enabled")), "configured": bool(value.get("password")),
                "accountHint": account[:2] + "***" + account[-2:] if len(account) > 4 else "***" if account else "",
                "needsAttention": bool(value.get("needsAttention"))}
    except Exception:
        return {"enabled": False, "configured": False, "needsAttention": True,
                "message": "自动登录配置无法解密，请重新填写账号密码并保存"}


class LoginConfig(BaseModel):
    enabled: bool = False
    account: str = Field(default="", max_length=128)
    password: SecretStr = SecretStr("")
    consent: bool = False
    clear: bool = False


async def save_login_config(body: LoginConfig):
    if lock.locked():
        raise HTTPException(409, "请等待当前操作结束")
    async with lock:
        if body.clear:
            credentials_path().unlink(missing_ok=True)
            return public_credentials()
        try:
            old = load_credentials()
        except Exception:
            old = {}
        account = body.account.strip() or old.get("account", "")
        password = body.password.get_secret_value()
        if not password and account == old.get("account"):
            password = old.get("password", "")
        if body.enabled and (not account or not password or not body.consent):
            raise HTTPException(400, "启用前请填写账号密码并确认官网协议及自动登录授权")
        if len(password) > 512:
            raise HTTPException(400, "密码长度超出范围")
        store_credentials({"enabled": body.enabled, "account": account, "password": password,
                           "consent": body.consent, "needsAttention": False,
                           "lastAttempt": old.get("lastAttempt", 0)})
        return public_credentials()


def is_login_url(url):
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname == "ecipuia.xiamenair.com"


def is_member_response(response):
    parsed = urlparse(response.url)
    return (parsed.scheme == "https" and parsed.hostname in (
        "csapi.xiamenair.com", "csapi-2a.xiamenair.com", "csapi.xiamenair.cn", "csapi-2a.xiamenair.cn")
        and parsed.path.endswith("/user/mem/info") and response.status == 200)


async def has_sms_challenge(page):
    try:
        if not is_login_url(page.url):
            return False
        text = await page.locator("body").inner_text(timeout=2000)
        return ("新设备" in text and "已发送验证码" in text
                and await page.get_by_placeholder("请输入验证码", exact=True).is_visible())
    except Exception:
        return False


async def login_failure_reason(page):
    """Map visible failures to fixed messages; never return raw page text/credentials."""
    try:
        text = await page.locator("body").inner_text(timeout=2000)
        for patterns, message in [
            (("密码错误", "密码不正确", "用户名或密码", "账号或密码"), "官网提示账号或密码错误，请修改后再登录"),
            (("验证码错误", "验证码不正确", "验证码已过期", "验证码失效"), "官网提示验证码错误或过期，请检查短信验证码"),
            (("页面停留过久", "页面已过期"), "官网登录页面已过期，请重新发起登录"),
            (("账号已锁定", "账户锁定", "尝试次数过多", "操作过于频繁"), "官网限制了当前登录尝试，请稍后再试"),
            (("滑动", "拖动滑块", "点击验证"), "官网要求图形验证，请在远程浏览器完成后恢复"),
        ]:
            if any(pattern in text for pattern in patterns):
                return message
        if await page.get_by_placeholder("请输入验证码", exact=True).is_visible():
            return "官网要求额外验证，请查看远程浏览器；新设备短信验证可在系统中填写"
    except Exception:
        pass
    if login_state.get("status") == "failed":
        return login_state["message"]
    return "未收到官网登录成功确认，请检查远程浏览器及服务器网络"


async def sms_status():
    global pending_sms
    if context is None:
        pending_sms = None
        return {"waiting": False}
    if not lock.locked():
        found = None
        for page in list(context.pages):
            if await has_sms_challenge(page):
                found = page
                break
        if found is None:
            pending_sms = None
        else:
            try:
                marker = await found.evaluate("() => window.__lvxingSmsChallengeId || null")
                if not pending_sms or pending_sms["page"] is not found or marker != pending_sms["id"]:
                    challenge_id = secrets.token_urlsafe(24)
                    await found.evaluate("id => { window.__lvxingSmsChallengeId = id }", challenge_id)
                    pending_sms = {"page": found, "id": challenge_id, "attempts": 0, "nextAttempt": 0}
            except Exception:
                pending_sms = None
    if not pending_sms:
        return {"waiting": False}
    return {"waiting": True, "challengeId": pending_sms["id"],
            "attemptsLeft": max(0, 3 - pending_sms["attempts"])}


async def perform_login(page, account, password, sms_code=None):
    """Use the ordinary official form; only a successful member response verifies login."""
    global login_state
    verified = asyncio.Event()
    readers = set()

    async def inspect(response):
        if not is_member_response(response):
            return
        try:
            data = await response.json()
            result = data.get("result")
            if data.get("code") == 0 and isinstance(result, dict) and isinstance(result.get("queryFfpStatusDTO"), dict):
                verified.set()
        except Exception:
            pass

    def received(response):
        job = asyncio.create_task(inspect(response))
        readers.add(job)
        job.add_done_callback(readers.discard)

    page.on("response", received)
    try:
        async with asyncio.timeout(85):
            await page.bring_to_front()
            if sms_code is not None:
                # Continue the existing challenge. Do not navigate or resend SMS.
                if not await has_sms_challenge(page):
                    return False
                await page.get_by_placeholder("请输入验证码", exact=True).fill(sms_code, timeout=5000)
                await page.get_by_role("button", name="登录", exact=True).click(timeout=5000)
                await asyncio.wait_for(verified.wait(), timeout=40)
                return True
            await page.goto(LOGIN_URL, wait_until="commit", timeout=30000)
            form = page.get_by_placeholder("请输入白鹭卡号/证件号码/手机号", exact=True)
            for _ in range(40):
                if verified.is_set():
                    return True
                if is_login_url(page.url) and await form.is_visible():
                    break
                await asyncio.sleep(0.5)
            else:
                return False
            await page.get_by_text("会员登录", exact=True).click(timeout=5000)
            # Recheck trusted origin immediately before filling secrets.
            if not is_login_url(page.url):
                return False
            await form.fill(account, timeout=5000)
            await page.get_by_placeholder("请输入密码", exact=True).fill(password, timeout=5000)
            if await page.get_by_placeholder("请输入验证码", exact=True).is_visible():
                return False
            await page.locator('input[type="checkbox"]:visible').check(timeout=5000)
            await page.get_by_role("button", name="登录", exact=True).click(timeout=5000)
            # Never solve a challenge or submit twice. Leave failures visible in noVNC.
            for _ in range(80):
                if verified.is_set():
                    return True
                if await has_sms_challenge(page):
                    return False
                await asyncio.sleep(0.5)
            return False
    except Exception as exc:
        login_state = {"status": "failed", "message":
                       "登录页面或验证响应超时，请检查服务器网络后重试" if "Timeout" in type(exc).__name__
                       else "登录页面操作失败，请检查官网页面是否变化"}
        return False  # Never return Playwright errors: these can include filled values.
    finally:
        page.remove_listener("response", received)
        for job in list(readers):
            job.cancel()
        if readers:
            await asyncio.gather(*readers, return_exceptions=True)


async def login_once(manual=False):
    global maintenance, last_error, login_state, query_state
    if lock.locked():
        raise HTTPException(409, "请等待当前操作结束")
    if (await sms_status()).get("waiting"):
        return {"success": False, "message": "官网正在等待新设备短信验证，请直接在系统填写验证码，不要重新发起登录"}
    async with lock:
        try:
            value = load_credentials()
            if (not manual and not value.get("enabled")) or not value.get("consent") or not value.get("password"):
                return {"success": False, "message": "请先保存会员账号密码并确认登录授权；自动重登还需打开自动登录开关"}
            if value.get("needsAttention") and not manual:
                return {"success": False, "message": "上次自动登录未成功，请在连接设置检查后手动测试"}
            if time.time() - value.get("lastAttempt", 0) < (60 if manual else 900):
                return {"success": False, "message": "登录尝试间隔不足，请稍后再试或进入远程浏览器处理"}
            if context is None or not context.pages:
                return {"success": False, "message": "浏览器尚未就绪"}
            value.update(lastAttempt=time.time(), needsAttention=True)
            store_credentials(value)  # Crash/restart must not cause a password retry loop.
            maintenance = True
            login_state = {"status": "logging_in", "message": "正在提交账号密码并验证官网登录"}
            query_state = {"success": False}
            ok = await perform_login(context.pages[0], value["account"], value["password"])
            if ok:
                value["needsAttention"] = False
                store_credentials(value)
                maintenance, last_error = False, ""
                login_state = {"status": "verified", "message": "最近一次官网登录验证成功", "verifiedAt": int(time.time())}
                return {"success": True, "message": login_state["message"]}
            last_error = ("等待新设备短信验证，请到厦航连接设置填写手机收到的验证码"
                          if await has_sms_challenge(context.pages[0]) else
                          await login_failure_reason(context.pages[0]))
            login_state = {"status": "sms_required" if await has_sms_challenge(context.pages[0]) else "failed", "message": last_error}
        except Exception:
            maintenance = True
            last_error = "自动登录配置或浏览器不可用，请检查配置及远程页面"
            login_state = {"status": "failed", "message": last_error}
        return {"success": False, "message": last_error}


def authorized(authorization: str = Header(default="")):
    token = os.environ.get("BROWSER_WORKER_TOKEN", "")
    if not token or not secrets.compare_digest(authorization, "Bearer " + token):
        raise HTTPException(401, "Unauthorized")


@asynccontextmanager
async def lifespan(app):
    global context
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            os.environ.get("BROWSER_PROFILE", "/data/profile"), headless=os.environ.get("BROWSER_HEADLESS", "0") == "1",
            executable_path=os.environ.get("BROWSER_EXECUTABLE_PATH") or None,
            no_viewport=True, locale="zh-CN",
            args=["--window-position=20,20", "--window-size=1360,900"],
            timezone_id="Asia/Shanghai", accept_downloads=False,
        )
        # Only the active, rate-limited query may send shopping requests.
        # Login/account endpoints remain available in the remote desktop.
        await context.route("**/offer/api/v3/offer/shopping*", lambda route: route.abort())
        page = context.pages[0] if context.pages else await context.new_page()
        if os.environ.get("BROWSER_HEADLESS", "0") != "1":
            await restore_windows()
        try:
            await page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass  # Remote desktop remains usable for network/login repair.
        try:
            yield
        finally:
            await context.close()


app = FastAPI(lifespan=lifespan, dependencies=[Depends(authorized)])
app.post("/login/config")(save_login_config)


class SmsRequest(BaseModel):
    challengeId: str = Field(max_length=128)
    code: SecretStr


@app.post("/login/sms")
async def submit_sms(body: SmsRequest):
    global maintenance, last_error, pending_sms, login_state
    code = body.code.get_secret_value().strip()
    if not re.fullmatch(r"[0-9]{4,8}", code):
        raise HTTPException(400, "请输入 4–8 位数字短信验证码")
    if lock.locked():
        raise HTTPException(409, "请等待当前操作结束")
    async with lock:
        challenge = pending_sms
        if not challenge or not secrets.compare_digest(challenge["id"], body.challengeId):
            raise HTTPException(409, "验证页面已变化，请刷新浏览器状态")
        page = challenge["page"]
        try:
            valid = (await has_sms_challenge(page) and
                     await page.evaluate("() => window.__lvxingSmsChallengeId || null") == challenge["id"])
        except Exception:
            valid = False
        if not valid:
            pending_sms = None
            raise HTTPException(409, "验证页面已失效，请重新检查登录页面")
        if challenge["attempts"] >= 3 or time.time() < challenge["nextAttempt"]:
            raise HTTPException(429, "提交过于频繁或本页已尝试三次，请稍后在远程浏览器检查")
        challenge["attempts"] += 1
        challenge["nextAttempt"] = time.time() + 10
        maintenance = True
        if await perform_login(page, "", "", sms_code=code):
            pending_sms = None
            try:
                value = load_credentials()
                if value:
                    value["needsAttention"] = False
                    store_credentials(value)
            except Exception:
                pass  # Actual login success must not be discarded for a config IO error.
            maintenance, last_error = False, ""
            login_state = {"status": "verified", "message": "最近一次登录验证成功；尚未启动采集", "verifiedAt": int(time.time())}
            return {"success": True, "message": "短信验证及官网登录验证成功，可回任务页继续执行；定时任务需手动启用"}
        last_error = await login_failure_reason(page)
        login_state = {"status": "sms_required", "message": last_error}
        return {"success": False, "message": last_error}


class LoginRequest(BaseModel):
    manual: bool = False


@app.post("/login")
async def login(body: LoginRequest):
    return await login_once(body.manual)


async def restore_windows():
    """Keep the entire native window, including browser chrome, inside Xvfb."""
    seen = set()
    for page in list(context.pages):
        session = await context.new_cdp_session(page)
        try:
            info = await session.send("Browser.getWindowForTarget")
            window_id = info["windowId"]
            if window_id in seen:
                continue
            seen.add(window_id)
            await session.send("Browser.setWindowBounds", {
                "windowId": window_id, "bounds": {"windowState": "normal"}})
            await session.send("Browser.setWindowBounds", {
                "windowId": window_id, "bounds": {"left": 20, "top": 20, "width": 1360, "height": 900}})
        finally:
            await session.detach()
    return len(seen)


@app.post("/window/reset")
async def reset_window():
    if lock.locked():
        raise HTTPException(409, "采集中，请先停止任务并等待当前请求结束")
    async with lock:
        if context is None or not context.pages:
            raise HTTPException(503, "浏览器尚未就绪")
        count = await restore_windows()
        return {"success": True, "windows": count}


@app.get("/status")
async def status():
    return {"available": context is not None, "maintenance": maintenance,
            "busy": lock.locked(), "lastError": last_error, "autoLogin": public_credentials(),
            "sms": await sms_status(), "login": login_state, "query": query_state}


class Mode(BaseModel):
    maintenance: bool


@app.post("/mode")
async def mode(body: Mode):
    global maintenance, last_error
    if lock.locked():
        raise HTTPException(409, "采集中，请先停止任务并等待当前请求结束")
    if not body.maintenance and (await sms_status()).get("waiting"):
        raise HTTPException(409, "请先完成新设备短信验证，再交还采集")
    async with lock:
        maintenance = body.maintenance
        last_error = ""
    return await status()


class Query(BaseModel):
    dpt: str = Field(pattern=r"^[A-Z]{3}$")
    arr: str = Field(pattern=r"^[A-Z]{3}$")
    flightDate: date


def matches_request(request, query):
    """Never attach a neighbouring day's or another route's response to this query."""
    url = urlparse(request.url)
    if url.hostname != SHOPPING_HOST or url.path != "/offer/api/v3/offer/shopping" or request.method != "POST":
        return False
    try:
        body = request.post_data_json
        trips = body["itineraries"]
        pax = body["passengerCount"]
        return (len(trips) == 1 and trips[0]["departureDate"] == str(query.flightDate)
                and trips[0]["origin"]["airport"]["code"] == query.dpt
                and trips[0]["destination"]["airport"]["code"] == query.arr
                and pax == {"adult": 1, "child": 0, "infant": 0}
                and body["shoppingPreference"]["pricingMode"] == "Money")
    except (KeyError, TypeError, ValueError):
        return False


def booking_url(query):
    # Verified from the official homepage's single-adult cash search navigation.
    values = {"tripType": "OW", "orgCodeArr[0]": query.dpt, "dstCodeArr[0]": query.arr,
              "orgDateArr[0]": str(query.flightDate), "dstDate": "", "isInter": "true",
              "adtNum": "1", "chdNum": "0", "infNum": "0", "JFCabinFirst": "false",
              "acntCd": "", "mode": "Money", "partner": "false", "jcgm": "false",
              "paxType": "", "isPet": "false", "petType": "noseat"}
    return "https://www.xiamenair.com/zh-cn/nticket.html?" + urlencode(values)


async def submit(page, query):
    # The shopping response is our completion signal. An unrelated page script
    # may delay DOMContentLoaded even after the quote has already arrived.
    await page.goto(booking_url(query), wait_until="commit", timeout=45000)


@app.post("/query")
async def query(body: Query):
    global maintenance, last_error, query_state
    if maintenance:
        return {"error": "maintenance", "message": "浏览器处于登录维护模式，请完成登录后交还自动采集"}
    if lock.locked():
        raise HTTPException(409, "浏览器正在采集")
    if body.dpt == body.arr:
        raise HTTPException(400, "出发与到达不能相同")
    async with lock:
        # Preserve the login tab, discard results left from previous failures.
        for old in list(context.pages)[1:]:
            await old.close()
        future = asyncio.get_running_loop().create_future()
        readers = set()
        sent = False
        sent_request = None
        rejected = 0

        async def guard(route):
            nonlocal sent, sent_request, rejected
            if matches_request(route.request, body) and not sent:
                sent = True
                sent_request = route.request
                await route.continue_()
            else:
                rejected += 1
                await route.abort()  # Prevent page auto-retries or unrelated shopping requests.

        def failed(request):
            # Ignore our deliberate aborts, including the page's automatic retry.
            if request is sent_request and not future.done():
                failure = request.failure or "unknown"
                code = re.search(r"net::ERR_[A-Z_]+", failure)
                reason = code.group(0) if code else "网络请求失败"
                future.set_result({"error": "browser", "message":
                                   f"官网查询请求已发出但失败（{reason}），请检查服务器到官网的网络"})

        async def read(response):
            if response.request is not sent_request or not matches_request(response.request, body) or future.done():
                return
            try:
                data = await response.json()
                if not isinstance(data, dict):
                    data = {}
                if not future.done():
                    future.set_result({"status": response.status, "data": data,
                                       "retryAfter": response.headers.get("retry-after", "")})
            except Exception:
                if not future.done():
                    future.set_result({"status": response.status, "data": {}})

        def received(response):
            job = asyncio.create_task(read(response))
            readers.add(job)
            job.add_done_callback(readers.discard)

        pattern = "**/offer/api/v3/offer/shopping*"
        before = set(context.pages)
        page = await context.new_page()
        def navigated(frame):
            if frame == page.main_frame and is_login_url(frame.url) and not future.done():
                future.set_result({"error": "authentication", "message": "厦航要求重新认证：查询页已跳转会员登录"})

        page.on("framenavigated", navigated)
        context.on("response", received)
        context.on("requestfailed", failed)
        await context.route(pattern, guard)
        try:
            async with asyncio.timeout(100):
                await submit(page, body)
                result = await future
            if result.get("error"):
                query_state = {"success": False}
                maintenance = True
                last_error = result["message"]
                return result
            if result["status"] != 200 or result["data"].get("success") is not True:
                query_state = {"success": False}
                maintenance = True
                last_error = "官网返回错误，请进入远程浏览器检查登录或验证要求"
            else:
                last_error = ""
                query_state = {"success": True, "checkedAt": int(time.time()),
                               "message": "最近一次官网查询成功，可继续采集"}
                for tab in list(context.pages):
                    if tab not in before:
                        await tab.close()
            return result
        except TimeoutError:
            query_state = {"success": False}
            maintenance = True
            if sent:
                last_error = "官网查询请求已发出，但在时限内未完成响应，请检查服务器网络和资源占用"
            elif rejected:
                last_error = "官网发出了查询，但参数与任务不匹配，已拦截；请检查航线、日期或页面参数变化"
            else:
                last_error = "页面未在时限内发出查询请求，请检查网页加载、登录、验证码和服务器资源占用"
            return {"error": "browser", "message": last_error}
        except asyncio.CancelledError:
            query_state = {"success": False}
            maintenance = True
            last_error = "查询被中断，请检查浏览器后重新交还采集"
            raise
        except Exception as exc:
            query_state = {"success": False}
            maintenance = True
            last_error = f"浏览器操作失败（{type(exc).__name__}），请进入维护模式检查"
            return {"error": "browser", "message": last_error}
        finally:
            page.remove_listener("framenavigated", navigated)
            context.remove_listener("response", received)
            context.remove_listener("requestfailed", failed)
            await context.unroute(pattern, guard)
            for job in list(readers):
                job.cancel()
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)
