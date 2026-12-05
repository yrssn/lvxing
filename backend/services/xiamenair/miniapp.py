"""Experimental WeChat shopping transport; shares the existing pacing and parser."""
import base64
import hashlib
import json

import httpx
from cryptography.fernet import Fernet, InvalidToken

from core import auth

KEY = "xiamen_miniapp_credentials"


def selected():
    from services.xiamenair import local_browser
    return local_browser.config().get("mode") == "miniapp"


def cipher():
    # Domain-separated encryption key. JWT secret must survive server upgrades.
    key = hashlib.sha256((auth.get_jwt_secret() + ":xiamen-miniapp:v1").encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def credentials():
    from services.xiamenair.collector import read_setting, CollectionStopped
    value = read_setting(KEY).get("encrypted")
    if not value:
        return {}
    try:
        return json.loads(cipher().decrypt(value.encode()))
    except (InvalidToken, ValueError):
        raise CollectionStopped("小程序凭据无法读取，请重新保存", "session") from None


def configured():
    from services.xiamenair.collector import read_setting
    return bool(read_setting(KEY).get("encrypted"))


def store_credentials(values):
    from services.xiamenair.collector import write_setting, now_cn
    write_setting(KEY, {"encrypted": cipher().encrypt(json.dumps(values).encode()).decode(),
                        "updatedAt": now_cn().isoformat(timespec="seconds")})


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
    from services.xiamenair.collector import URL, CollectionStopped, now_cn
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
