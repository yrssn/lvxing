from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr

from core import auth
from services.xiamenair import local_browser, miniapp
from services.xiamenair.collector import read_setting, write_setting


class PrivateInputRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()
        async def handler(request):
            try:
                return await original(request)
            except RequestValidationError:
                # FastAPI's default validation error includes the submitted input.
                raise HTTPException(422, "小程序凭据格式不正确，请检查必填项和长度") from None
        return handler


router = APIRouter(prefix="/api/xiamenair/miniapp", tags=["miniapp"], route_class=PrivateInputRoute)


class CredentialsIn(BaseModel):
    accessToken: SecretStr = Field(min_length=1, max_length=4096)
    uds: SecretStr = Field(min_length=1, max_length=4096)
    device: SecretStr = Field(min_length=1, max_length=4096)
    userAgent: str = Field(min_length=1, max_length=2048)
    referer: str = Field(default="https://servicewechat.com/wxf1c98c0261d2bcf5/775/page-frame.html", max_length=512)
    av: str = Field(default="7.0.0", min_length=1, max_length=40)
    os: str = Field(default="ios", min_length=1, max_length=40)


@router.get("/settings")
async def settings(user=Depends(auth.require_admin)):
    cfg = read_setting(miniapp.KEY)
    return {"configured": bool(cfg.get("encrypted")), "updatedAt": cfg.get("updatedAt", "")}


@router.put("/settings")
async def save(body: CredentialsIn, user=Depends(auth.require_admin)):
    local_browser.idle()
    values = body.model_dump()
    values = {k: (v.get_secret_value() if isinstance(v, SecretStr) else v).strip() for k, v in values.items()}
    if any(not v or any(ord(c) < 32 or ord(c) > 126 for c in v) for v in values.values()):
        raise HTTPException(400, "请求头只能包含非空 ASCII 文本，不能有换行")
    if not values["referer"].startswith("https://servicewechat.com/wxf1c98c0261d2bcf5/"):
        raise HTTPException(400, "请填写厦航小程序的 Referer")
    miniapp.store_credentials(values)
    return {"success": True}


@router.delete("/settings")
async def remove(user=Depends(auth.require_admin)):
    local_browser.idle()
    if miniapp.selected():
        raise HTTPException(409, "请先切换到其他采集端")
    write_setting(miniapp.KEY, {})
    return {"success": True}
