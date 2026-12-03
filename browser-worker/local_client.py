"""Run the existing browser worker locally; connect outbound to the server."""
import asyncio
import getpass
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit

import httpx

DATA = Path(__file__).resolve().parent / ".local-browser"
ALLOWED = {"/status", "/mode", "/window/reset", "/login/config", "/login", "/login/sms", "/query"}


async def run():
    # Local runs default to headless even when launched without the PS1 wrapper.
    # The wrapper explicitly sets 0 for manual login with -ShowBrowser.
    os.environ.setdefault("BROWSER_HEADLESS", "1")
    DATA.mkdir(exist_ok=True)
    settings = DATA / "connection.json"
    cfg = json.loads(settings.read_text("utf-8")) if settings.exists() else {}
    server = input(f"服务器网址 [{cfg.get('server', '')}]: ").strip() or cfg.get("server", "")
    parsed = urlsplit(server)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")):
        raise SystemExit("请使用 HTTPS 服务器网址，或通过 SSH 转发到本机 localhost。")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise SystemExit("请填写服务器首页网址，不含账号、参数或片段")
    key = getpass.getpass("连接密钥（首次必填，留空保留）: ") or cfg.get("key", "")
    if not key:
        raise SystemExit("缺少连接密钥")
    cfg.update(server=server.rstrip("/"), key=key)
    settings.write_text(json.dumps(cfg), encoding="utf-8")
    worker_key_file = DATA / "worker.key"
    if not worker_key_file.exists():
        worker_key_file.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    worker_key = worker_key_file.read_text("utf-8")
    os.environ["BROWSER_WORKER_TOKEN"] = worker_key
    os.environ["BROWSER_PROFILE"] = str(DATA / "profile")
    os.environ["BROWSER_CREDENTIALS_FILE"] = str(DATA / "autologin.enc")
    import app as worker
    headers = {"Authorization": "Bearer " + key, "X-Worker-ID": secrets.token_urlsafe(24)}
    base = cfg["server"] + "/api/xiamenair/local"
    tasks = set()
    async with httpx.AsyncClient(headers=headers, timeout=15, trust_env=False, follow_redirects=False) as remote:
        check = await remote.get(base + "/ping")
        check.raise_for_status()
        async with worker.lifespan(worker.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=worker.app), base_url="http://worker", headers={"Authorization": "Bearer " + worker_key}, timeout=105) as local:
                async def execute(command):
                    try:
                        if command["path"] not in ALLOWED:
                            return
                        response = await (local.get(command["path"]) if command["body"] is None else local.post(command["path"], json=command["body"]))
                        result = {"status": response.status_code, "data": response.json()}
                    except Exception:
                        result = {"status": 503, "data": {"detail": "本地浏览器执行失败，请检查本机窗口"}}
                    # Retry delivery only, never repeat an airline request.
                    for _ in range(3):
                        try:
                            reply = await remote.post(base + "/result/" + command["id"], json=result)
                            reply.raise_for_status()
                            return
                        except httpx.HTTPError:
                            await asyncio.sleep(2)
                    print("结果上传失败；本次操作不会自动重复，请检查服务器连接。")
                print("本地采集端已启动（" + ("后台无窗口" if os.environ.get('BROWSER_HEADLESS') == '1' else "可见窗口") + "）。在系统的“本地采集”页签启用；Ctrl+C 退出。")
                try:
                    while True:
                        try:
                            response = await remote.get(base + "/poll")
                            response.raise_for_status()
                            for command in response.json()["commands"]:
                                task = asyncio.create_task(execute(command))
                                tasks.add(task)
                                task.add_done_callback(tasks.discard)
                        except httpx.HTTPStatusError as exc:
                            if exc.response.status_code in (401, 409):
                                print("连接密钥失效或另一执行端已连接，请重新启动并配对。")
                                break
                            print("服务器暂不可用，等待重连。")
                        except httpx.HTTPError:
                            print("连接中断，等待重连。")
                        await asyncio.sleep(1)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except httpx.HTTPError:
        print("无法连接服务器，请检查网址、连接密钥和网络。")
