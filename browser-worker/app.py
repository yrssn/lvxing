"""One visible browser, one persistent profile, no exported cookies or UDS."""
import asyncio
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, timedelta
from urllib.parse import urlparse, urlencode

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

HOME = "https://www.xiamenair.com/zh-cn/"
SHOPPING_HOST = "csapi-2a.xiamenair.com"
lock = asyncio.Lock()
context = None
maintenance = True  # Restart always requires explicit operator handover.
last_error = ""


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
            os.environ.get("BROWSER_PROFILE", "/data/profile"), headless=False,
            no_viewport=True, locale="zh-CN",
            args=["--window-position=20,20", "--window-size=1360,900"],
            timezone_id="Asia/Shanghai", accept_downloads=False,
        )
        # Only the active, rate-limited query may send shopping requests.
        # Login/account endpoints remain available in the remote desktop.
        await context.route("**/offer/api/v3/offer/shopping*", lambda route: route.abort())
        page = context.pages[0] if context.pages else await context.new_page()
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
            "busy": lock.locked(), "lastError": last_error}


class Mode(BaseModel):
    maintenance: bool


@app.post("/mode")
async def mode(body: Mode):
    global maintenance, last_error
    if lock.locked():
        raise HTTPException(409, "采集中，请先停止任务并等待当前请求结束")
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
    global maintenance, last_error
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
            if not matches_request(response.request, body) or future.done():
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
        context.on("response", received)
        context.on("requestfailed", failed)
        await context.route(pattern, guard)
        try:
            async with asyncio.timeout(100):
                await submit(page, body)
                result = await future
            if result.get("error"):
                maintenance = True
                last_error = result["message"]
                return result
            if result["status"] != 200 or result["data"].get("success") is not True:
                maintenance = True
                last_error = "官网返回错误，请进入远程浏览器检查登录或验证要求"
            else:
                last_error = ""
                for tab in list(context.pages):
                    if tab not in before:
                        await tab.close()
            return result
        except TimeoutError:
            maintenance = True
            if sent:
                last_error = "官网查询请求已发出，但在时限内未完成响应，请检查服务器网络和资源占用"
            elif rejected:
                last_error = "官网发出了查询，但参数与任务不匹配，已拦截；请检查航线、日期或页面参数变化"
            else:
                last_error = "页面未在时限内发出查询请求，请检查网页加载、登录、验证码和服务器资源占用"
            return {"error": "browser", "message": last_error}
        except asyncio.CancelledError:
            maintenance = True
            last_error = "查询被中断，请检查浏览器后重新交还采集"
            raise
        except Exception as exc:
            maintenance = True
            last_error = f"浏览器操作失败（{type(exc).__name__}），请进入维护模式检查"
            return {"error": "browser", "message": last_error}
        finally:
            context.remove_listener("response", received)
            context.remove_listener("requestfailed", failed)
            await context.unroute(pattern, guard)
            for job in list(readers):
                job.cancel()
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)
