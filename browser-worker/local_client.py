"""Outbound local browser client shared by the Windows desktop UI and CLI."""
import asyncio
from contextlib import contextmanager, suppress
import getpass
import json
import os
from pathlib import Path
import secrets
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx

ALLOWED = {"/status", "/mode", "/window/reset", "/login/config", "/login", "/login/sms", "/query"}


class ClientError(ValueError):
    """An actionable message safe to display to the user."""


def default_data_dir():
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent / ".local-browser"
    # A portable bundle inside an existing checkout can reuse the CLI login.
    for directory in Path(sys.executable).resolve().parents:
        legacy = directory / "browser-worker" / ".local-browser"
        if (directory / "start-local-browser.ps1").is_file() and legacy.is_dir():
            return legacy
    return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "LvxingLocalBrowser"


def normalize_server(server):
    server = server.strip().rstrip("/")
    try:
        parsed = urlsplit(server)
        if not parsed.hostname or parsed.port == 0:
            raise ValueError()
    except ValueError:
        raise ClientError("请填写完整服务器网址，例如 https://你的域名 或 http://127.0.0.1:18080") from None
    if (parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            or "\\" in server or any(c.isspace() or ord(c) < 32 for c in server)):
        raise ClientError("请填写服务器首页网址，不含账号、空白、参数或片段")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")):
        raise ClientError("请使用 HTTPS 服务器网址，或通过 SSH 转发到本机 localhost。")
    return server


def _settings(data_dir):
    try:
        cfg = json.loads((data_dir / "connection.json").read_text("utf-8"))
        if not isinstance(cfg, dict) or not all(isinstance(cfg.get(k, ""), str) for k in ("server", "key")):
            raise ValueError()
        return cfg
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        raise ClientError("无法读取连接配置，请检查数据目录中的 connection.json") from None


def saved_server(data_dir):
    return _settings(Path(data_dir)).get("server", "")


def has_unbound_pairing(data_dir, server):
    cfg = _settings(Path(data_dir))
    return bool(cfg.get("key") and not cfg.get("sshTarget") and cfg.get("server") == server)


def _save_settings(data_dir, cfg):
    path = data_dir / "connection.json"
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=data_dir, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            json.dump(cfg, stream)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _browser_path(explicit):
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise ClientError("找不到指定的浏览器，请检查 Chrome 或 Edge 程序路径。")
        return str(path.resolve())
    roots = ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
    for browser in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
        for name in roots:
            root = os.environ.get(name)
            if root and (path := Path(root) / browser).is_file():
                return str(path)
    return ""  # Playwright's installed Chromium, if available.


@contextmanager
def _worker_environment(data_dir, headless, executable):
    key_path = data_dir / "worker.key"
    try:
        with key_path.open("x", encoding="utf-8") as stream:
            stream.write(secrets.token_urlsafe(32))
    except FileExistsError:
        pass
    worker_key = key_path.read_text("utf-8").strip()
    if not worker_key:
        raise ClientError("本地 worker.key 为空，请恢复原数据目录或选择新目录。")
    values = {"BROWSER_WORKER_TOKEN": worker_key, "BROWSER_PROFILE": str(data_dir / "profile"),
              "BROWSER_CREDENTIALS_FILE": str(data_dir / "autologin.enc"),
              "BROWSER_HEADLESS": "1" if headless else "0", "BROWSER_EXECUTABLE_PATH": executable}
    previous = {name: os.environ.get(name) for name in values}
    os.environ.update(values)
    try:
        yield worker_key
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _check_auth(response):
    if response.status_code == 401:
        raise ClientError("连接密钥无效，请使用网页「本地采集」中的配对密钥。")
    if response.status_code == 409:
        raise ClientError("服务器已有本地采集端连接，请先退出旧程序，约 15 秒后重试。")
    response.raise_for_status()


async def _execute(command, local, remote, base, notify):
    path = command["path"]
    result_url = base + "/result/" + command["id"]
    if path == "/query":
        notify("activity", "已领取航班查询，正在本机浏览器执行。")
    try:
        if path not in ALLOWED:
            result = {"status": 400, "data": {"detail": "不支持的操作"}}
        else:
            response = await (local.get(path) if command["body"] is None else local.post(path, json=command["body"]))
            result = {"status": response.status_code, "data": response.json()}
    except asyncio.CancelledError:
        with suppress(httpx.HTTPError, TimeoutError):
            async with asyncio.timeout(2):
                await remote.post(result_url, json={"status": 503, "data": {"detail": "本地采集端已断开，当前操作中断"}})
        raise
    except Exception:
        result = {"status": 503, "data": {"detail": "本地浏览器执行失败，请检查本机采集端。"}}
    # Retry only the upload, never repeat the original airline request.
    for attempt in range(3):
        try:
            reply = await remote.post(result_url, json=result)
            reply.raise_for_status()
            if path == "/query":
                notify("activity", "查询结果已回传，详情见网页任务日志。")
            return
        except httpx.HTTPError:
            if attempt < 2:
                await asyncio.sleep(2)
    notify("activity", "结果上传失败，请检查服务器连接。此次操作不会自动重复。")


async def _poll(remote, local, base, notify):
    tasks = set()
    reconnecting = False
    try:
        while True:
            try:
                reply = await remote.get(base + "/poll")
                _check_auth(reply)
                commands = reply.json()["commands"]
                if not isinstance(commands, list):
                    raise ValueError()
                if reconnecting:
                    reconnecting = False
                    notify("connected", "已恢复服务器连接。")
                for cmd in commands:
                    if not isinstance(cmd, dict) or not all(k in cmd for k in ("id", "path", "body")):
                        raise ValueError()
                    if not isinstance(cmd["id"], str) or not isinstance(cmd["path"], str):
                        raise ValueError()
                    task = asyncio.create_task(_execute(cmd, local, remote, base, notify))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
            except httpx.HTTPError:
                if not reconnecting:
                    reconnecting = True
                    notify("reconnecting", "服务器连接中断，正在重连。")
            except ClientError:
                raise
            except (KeyError, TypeError, ValueError):
                raise ClientError("服务器响应格式不正确，请核对网址和部署版本。") from None
            await asyncio.sleep(1)
    finally:
        pending = list(tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def connect(server, key, *, data_dir=None, headless=True, browser_path=None, notify=lambda state, message: None,
                  worker_id=None, ssh_target="", reuse_unbound=False):
    """Run one session. Cancel and await this coroutine to close the browser and transports."""
    data_dir = Path(data_dir or default_data_dir()).resolve()
    server = normalize_server(server)
    cfg = _settings(data_dir)
    same_server = cfg.get("server", "").rstrip("/") == server
    previous_target = cfg.get("sshTarget", "")
    same_target = previous_target == ssh_target or (not previous_target and reuse_unbound)
    key = key.strip() or (cfg.get("key", "") if same_server and same_target else "")
    if not key or not key.isascii() or any(not 33 <= ord(c) <= 126 for c in key):
        raise ClientError("请填写此服务器的连接密钥。")
    executable = _browser_path(browser_path)
    headers = {"Authorization": "Bearer " + key, "X-Worker-ID": worker_id or secrets.token_urlsafe(24)}
    base = server + "/api/xiamenair/local"
    notify("connecting", "正在验证服务器连接。")
    try:
        async with httpx.AsyncClient(headers=headers, timeout=15, trust_env=False, follow_redirects=False) as remote:
            check = await remote.get(base + "/ping")
            _check_auth(check)
            try:
                if check.json().get("success") is not True:
                    raise ValueError()
            except (ValueError, AttributeError):
                raise ClientError("网址未返回本地采集服务，请填写系统服务器首页网址。") from None
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg.update(server=server, key=key, sshTarget=ssh_target)
            _save_settings(data_dir, cfg)
            notify("connecting", "连接已验证，正在启动本机专用浏览器。")
            import app as worker
            from playwright.async_api import Error as BrowserError
            with _worker_environment(data_dir, headless, executable) as worker_key:
                try:
                    async with worker.lifespan(worker.app):
                        transport = httpx.ASGITransport(app=worker.app)
                        async with httpx.AsyncClient(transport=transport, base_url="http://worker",
                                                     headers={"Authorization": "Bearer " + worker_key}) as local:
                            notify("connected", "后台无窗口浏览器已连接。" if headless else "可见登录浏览器已连接。")
                            await _poll(remote, local, base, notify)
                except BrowserError:
                    raise ClientError("浏览器未能启动或已关闭。请检查已安装的 Chrome/Edge，并退出占用此数据目录的采集程序。") from None
    except httpx.HTTPStatusError as exc:
        raise ClientError(f"服务器返回 HTTP {exc.response.status_code}，请核对网址和服务状态。") from None
    except httpx.HTTPError:
        raise ClientError("无法连接服务器，请检查网址、HTTPS 证书、网络或 SSH 隧道。") from None
    except OSError:
        raise ClientError("无法读写本机数据或启动依赖，请检查数据目录权限和浏览器安装。") from None


async def run():
    data_dir = default_data_dir()
    previous = saved_server(data_dir)
    server = input(f"服务器网址 [{previous}]: ").strip() or previous
    key = getpass.getpass("连接密钥（首次必填，留空保留）: ")
    await connect(server, key, data_dir=data_dir, headless=os.environ.get("BROWSER_HEADLESS", "1") == "1",
                  browser_path=os.environ.get("BROWSER_EXECUTABLE_PATH"), notify=lambda state, msg: print(msg))


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except ClientError as error:
        print(error)
        sys.exit(1)
