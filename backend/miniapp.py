"""Experimental WeChat shopping transport; shares the existing pacing and parser."""
import base64
import hashlib
import json

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr

import auth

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
KEY = "xiamen_miniapp_credentials"


def selected():
    import local_browser
    return local_browser.config().get("mode") == "miniapp"


def cipher():
    # Domain-separated encryption key. JWT secret must survive server upgrades.
    key = hashlib.sha256((auth.get_jwt_secret() + ":xiamen-miniapp:v1").encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def credentials():
    from xiamenair import read_setting, CollectionStopped
    value = read_setting(KEY).get("encrypted")
    if not value:
        return {}
    try:
        return json.loads(cipher().decrypt(value.encode()))
    except (InvalidToken, ValueError):
        raise CollectionStopped("小程序凭据无法读取，请重新保存", "session") from None


def configured():
    from xiamenair import read_setting
    return bool(read_setting(KEY).get("encrypted"))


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
    from xiamenair import read_setting
    cfg = read_setting(KEY)
    return {"configured": bool(cfg.get("encrypted")), "updatedAt": cfg.get("updatedAt", "")}


@router.put("/settings")
async def save(body: CredentialsIn, user=Depends(auth.require_admin)):
    import local_browser
    from xiamenair import write_setting, now_cn
    local_browser.idle()
    values = body.model_dump()
    values = {k: (v.get_secret_value() if isinstance(v, SecretStr) else v).strip() for k, v in values.items()}
    if any(not v or any(ord(c) < 32 or ord(c) > 126 for c in v) for v in values.values()):
        raise HTTPException(400, "请求头只能包含非空 ASCII 文本，不能有换行")
    if not values["referer"].startswith("https://servicewechat.com/wxf1c98c0261d2bcf5/"):
        raise HTTPException(400, "请填写厦航小程序的 Referer")
    write_setting(KEY, {"encrypted": cipher().encrypt(json.dumps(values).encode()).decode(),
                        "updatedAt": now_cn().isoformat(timespec="seconds")})
    return {"success": True}


@router.delete("/settings")
async def remove(user=Depends(auth.require_admin)):
    import local_browser
    from xiamenair import write_setting
    local_browser.idle()
    if selected():
        raise HTTPException(409, "请先切换到其他采集端")
    write_setting(KEY, {})
    return {"success": True}


def request_body(origin, destination, flight_date):
    # Captured flight-list request (distinct from detail pricing with segments).
    return {
        "shoppingPreference": {"pricingMode": "Money", "wantSoldOut": True,
            "connectionPreference": {"maxConnectionQuantity": -1},
            "flightPreference": {"cabinCombineMode": "Cabin", "lowestFare": True,
                "productPreferences": [{"productType": "Flight"}]}},
        "cabinClasses": ["Economy", "Business", "First"],
        "passengerCount": {"adult": 1, "child": 0, "infant": 0},
        "itineraries": [{"departureDate": str(flight_date), "origin": {"airport": {"code": origin}},
                         "destination": {"airport": {"code": destination}}}],
    }


async def shopping(origin, destination, flight_date):
    from xiamenair import URL, CollectionStopped, now_cn
    cfg = credentials()
    if not cfg:
        raise CollectionStopped("请在小程序采集页保存本次抓包凭据", "session")
    headers = {"plat": "WECHAT_MINIPROG", "channel": "WECHAT_MINIPROG",
               "Mini-Program": "wxf1c98c0261d2bcf5", "accessToken": cfg["accessToken"],
               "access_token": cfg["accessToken"], "uds": cfg["uds"], "device": cfg["device"],
               "av": cfg["av"], "os": cfg["os"], "User-Agent": cfg["userAgent"],
               "Referer": cfg["referer"], "Timestamp": now_cn().strftime("%H:%M:%S.%f")[:-3],
               "xweb_xhr": "1", "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=45, follow_redirects=False, trust_env=False) as client:
        return await client.post(URL, params={"preBusiness": "0", "type": "I"}, headers=headers,
                                 json=request_body(origin, destination, flight_date))
