"""Private browser-worker transport. Credentials never reach the frontend."""
import os
import time
import httpx
from fastapi import HTTPException


def enabled():
    from services.xiamenair import local_browser
    if local_browser.config().get("mode") == "miniapp":
        return False
    if local_browser.selected():
        return True
    return os.getenv("XIAMEN_COLLECTOR", "http") == "browser"


async def call(path, body=None):
    from services.xiamenair import local_browser
    if local_browser.selected():
        return await local_browser.call(path, body)
    token = os.getenv("BROWSER_WORKER_TOKEN", "")
    if not token:
        raise RuntimeError("BROWSER_WORKER_TOKEN is missing")
    async with httpx.AsyncClient(timeout=115, trust_env=False) as client:
        url = os.getenv("BROWSER_WORKER_URL", "http://browser:8090").rstrip("/") + path
        headers = {"Authorization": "Bearer " + token}
        response = await (client.get(url, headers=headers) if body is None
                          else client.post(url, headers=headers, json=body))
        response.raise_for_status()
        return response.json()


async def shopping(origin, destination, flight_date):
    from services.xiamenair.collector import CollectionStopped, retry_after_seconds
    try:
        result = await call("/query", {"dpt": origin, "arr": destination, "flightDate": str(flight_date)})
    except (httpx.HTTPStatusError, HTTPException) as exc:
        if isinstance(exc, httpx.HTTPStatusError):
            status, headers = exc.response.status_code, exc.response.headers
        else:
            status, headers = exc.status_code, exc.headers or {}
        message = f"浏览器采集服务返回 HTTP {status}"
        if status == 409:
            message += "，浏览器正在处理其他操作"
        if status in (408, 409, 429) or 500 <= status < 600:
            raise CollectionStopped(message, "network", retry_after_seconds(headers.get("retry-after"), time.time())) from None
        raise CollectionStopped(message + "，请检查采集服务配置", "configuration") from None
    if result.get("error"):
        kind = {"authentication": "session", "transient_network": "transient_network", "network": "network",
                "startup_login": "startup_login", "query_page": "query_page"}.get(result["error"], "browser")
        raise CollectionStopped(result.get("message", "浏览器需要人工检查"), kind)
    return httpx.Response(result["status"], json=result["data"],
                          headers={"retry-after": result.get("retryAfter", "")})
