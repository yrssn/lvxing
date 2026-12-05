from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel

from core import auth
from services.xiamenair import local_browser as relay

router = APIRouter(prefix="/api/xiamenair/local", tags=["local-browser"])


class Mode(BaseModel):
    mode: str


class Result(BaseModel):
    status: int
    data: dict


async def authenticate(authorization: str = Header(default=""), x_worker_id: str = Header(default="")):
    await relay.authenticate(authorization, x_worker_id)


@router.get("/settings")
async def settings(user=Depends(auth.require_admin)):
    cfg = relay.config()
    return {"mode": cfg.get("mode", "server"), "paired": bool(cfg.get("keyHash")), "online": relay.online()}


@router.post("/pair")
async def pair(user=Depends(auth.require_admin)):
    return relay.pair()


@router.post("/mode")
async def mode(body: Mode, user=Depends(auth.require_admin)):
    return relay.set_mode(body.mode)


@router.get("/poll", dependencies=[Depends(authenticate)])
async def poll():
    return relay.poll()


@router.get("/ping", dependencies=[Depends(authenticate)])
async def ping():
    return {"success": True}


@router.post("/result/{ident}", dependencies=[Depends(authenticate)])
async def result(ident: str, body: Result):
    return relay.resolve(ident, body.status, body.data)
