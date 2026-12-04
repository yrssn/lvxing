"""Outbound-only local worker relay. The existing collector owns pacing and storage."""
import asyncio
import hashlib
import secrets
import time

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
import auth

router = APIRouter(prefix="/api/xiamenair/local", tags=["local-browser"])
pending = {}
last_seen = 0
owner = ""
pairing_revision = 0
KEY = "xiamen_local_browser"


def config():
    from xiamenair import read_setting
    return read_setting(KEY)


def selected():
    return config().get("mode") == "local"


def online():
    return time.monotonic() - last_seen < 15 and bool(owner)


def idle():
    from xiamenair import gate, manual_login_active
    from xiamen_scheduler import _jobs
    if gate.lock.locked() or manual_login_active or pending or any(not job.done() for job in _jobs.values()):
        raise HTTPException(409, "请先停止任务，等待当前操作结束")


@router.get("/settings")
async def settings(user=Depends(auth.require_admin)):
    cfg = config()
    return {"mode": cfg.get("mode", "server"), "paired": bool(cfg.get("keyHash")), "online": online()}


@router.post("/pair")
async def pair(user=Depends(auth.require_admin)):
    global owner, last_seen, pairing_revision
    from xiamenair import write_setting
    if online() and any(item["path"] != "/status" and not item["future"].done() for item in pending.values()):
        raise HTTPException(409, "本机正在处理采集或登录操作，请等本次操作结束后再更换密钥")
    cfg = config()
    key = secrets.token_urlsafe(32)
    cfg["keyHash"] = hashlib.sha256(key.encode()).hexdigest()
    write_setting(KEY, cfg)
    pairing_revision += 1
    owner, last_seen = "", 0
    # A newly paired client must never receive the previous client's commands.
    for item in pending.values():
        if not item["future"].done():
            item["future"].set_exception(HTTPException(503, "连接密钥已更换，请使用新密钥连接本地采集端"))
    pending.clear()
    return {"key": key}


class Mode(BaseModel):
    mode: str


@router.post("/mode")
async def mode(body: Mode, user=Depends(auth.require_admin)):
    from xiamenair import write_setting
    idle()
    if body.mode not in ("local", "server", "miniapp"):
        raise HTTPException(400, "无效采集端")
    if body.mode == "local" and not online():
        raise HTTPException(409, "请先启动本地采集端")
    if body.mode == "miniapp":
        import miniapp
        if not miniapp.configured():
            raise HTTPException(409, "请先保存小程序凭据")
    cfg = config()
    cfg["mode"] = body.mode
    write_setting(KEY, cfg)
    return {"success": True}


async def authenticate(authorization: str = Header(default=""), x_worker_id: str = Header(default="")):
    global owner, last_seen
    revision = pairing_revision
    expected = (await asyncio.to_thread(config)).get("keyHash", "")
    token = authorization.removeprefix("Bearer ")
    if (revision != pairing_revision or not expected
            or not secrets.compare_digest(hashlib.sha256(token.encode()).hexdigest(), expected)):
        raise HTTPException(401, "连接密钥无效，请重新配对")
    if not x_worker_id or len(x_worker_id) > 128:
        raise HTTPException(400, "缺少执行端标识")
    if owner != x_worker_id and online():
        raise HTTPException(409, "已有本地执行端连接")
    owner, last_seen = x_worker_id, time.monotonic()


@router.get("/poll", dependencies=[Depends(authenticate)])
async def poll():
    commands = []
    for ident, item in list(pending.items()):
        if not item["sent"]:
            item["sent"] = True
            commands.append({"id": ident, "path": item["path"], "body": item["body"]})
    return {"commands": commands}


@router.get("/ping", dependencies=[Depends(authenticate)])
async def ping():
    return {"success": True}


class Result(BaseModel):
    status: int
    data: dict


@router.post("/result/{ident}", dependencies=[Depends(authenticate)])
async def result(ident: str, body: Result):
    item = pending.get(ident)
    if item and item["sent"] and not item["future"].done():
        item["future"].set_result(body)
    return {"success": True}


async def call(path, body=None):
    import httpx
    if not online():
        raise HTTPException(503, "本地采集端离线，请启动本机采集程序")
    ident = secrets.token_urlsafe(24)
    future = asyncio.get_running_loop().create_future()
    pending[ident] = {"path": path, "body": body, "future": future, "sent": False}
    try:
        reply = await asyncio.wait_for(future, 110)
        response = httpx.Response(reply.status, json=reply.data, request=httpx.Request("POST", "http://local-worker" + path))
        response.raise_for_status()
        return reply.data
    except asyncio.TimeoutError:
        raise HTTPException(504, "本地浏览器操作超时，请检查本机采集窗口")
    finally:
        pending.pop(ident, None)
