"""One visible browser, one persistent profile, no exported cookies or UDS."""
import asyncio
import os
import re
import secrets
import base64
import hashlib
import json
import math
import time
from pathlib import Path
from contextlib import asynccontextmanager, nullcontext
from datetime import date, timedelta
from urllib.parse import urlparse, urlencode

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, SecretStr

HOME = "https://www.xiamenair.com/zh-cn/"
SHOPPING_HOST = "csapi-2a.xiamenair.com"
TRANSIENT_NETWORK_ERRORS = {
    "net::ERR_CONNECTION_CLOSED",
    "net::ERR_CONNECTION_RESET",
    "net::ERR_NETWORK_CHANGED",
}
lock = asyncio.Lock()
context = None
AUTO_LOGIN_INTERVAL = 900
MANUAL_LOGIN_INTERVAL = 60
IDLE_LOGIN_CLICK_SECONDS = 10
RETRYABLE_LOGIN_FAILURES = {"transient_before_submit", "unconfirmed_after_submit", "form_missing"}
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
                "needsAttention": bool(value.get("needsAttention")),
                "reasonKind": value.get("loginFailureKind", ""),
                "message": value.get("loginFailureMessage", ""),
                "retryAfter": auto_login_delay(value) if value.get("loginFailureKind") in RETRYABLE_LOGIN_FAILURES else 0}
    except Exception:
        return {"enabled": False, "configured": False, "needsAttention": True,
                "message": "自动登录配置无法解密，请重新填写账号密码并保存"}


class LoginConfig(BaseModel):
    enabled: bool = False
    account: str = Field(default="", max_length=128)
    password: SecretStr = SecretStr("")
    consent: bool = False
    clear: bool = False


def auto_login_delay(value):
    return max(0, math.ceil(value.get("lastAttempt", 0) + AUTO_LOGIN_INTERVAL - time.time()))


def failed_login(kind, message, retry_after=None):
    return {"success": False, "message": message, "reasonKind": kind,
            "retryable": retry_after is not None, "retryAfter": retry_after or 0}


def clear_login_failure(value):
    value["needsAttention"] = False
    value.pop("loginFailureKind", None)
    value.pop("loginFailureMessage", None)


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
        value = {"enabled": body.enabled, "account": account, "password": password,
                 "consent": body.consent, "needsAttention": False, "lastAttempt": old.get("lastAttempt", 0)}
        if account == old.get("account") and password == old.get("password"):
            for key in ("needsAttention", "loginFailureKind", "loginFailureMessage"):
                if key in old:
                    value[key] = old[key]
        store_credentials(value)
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
                and await page.get_by_placeholder("请输入验证码", exact=True).locator("visible=true").count() == 1)
    except Exception:
        return False


async def visible_login_issue(page):
    """Read only displayed messages and return fixed, credential-free text."""
    try:
        text = await page.locator("body").inner_text(timeout=1500)
        issues = (
            (("密码错误", "密码不正确", "用户名或密码", "账号或密码"), "credentials", "官网提示账号或密码错误，请修改后再登录"),
            (("验证码错误", "验证码不正确", "验证码已过期", "验证码失效"), "sms_invalid", "官网提示验证码错误或过期，请检查验证码"),
            (("账号已锁定", "账户锁定", "尝试次数过多", "操作过于频繁"), "restricted", "官网限制了当前登录尝试，请稍后处理"),
            (("拖动滑块", "滑动验证", "点击验证", "图形验证"), "captcha", "官网要求图形验证，请在浏览器完成后恢复"),
            (("页面停留过久", "页面已过期"), "expired", "官网登录页面已过期"),
        )
        for patterns, kind, message in issues:
            if any(pattern in text for pattern in patterns):
                return kind, message
        if await has_sms_challenge(page):
            return "sms_required", "等待新设备短信验证，请在系统中填写验证码"
        if await page.get_by_placeholder("请输入验证码", exact=True).locator("visible=true").count():
            return "captcha", "官网要求额外验证，请查看登录页面"
    except Exception:
        pass
    return None


async def classify_login_failure(page):
    # perform_login may have selected a different, already-open login tab.
    pages = list(reversed(context.pages)) if context is not None else []
    expired = None
    for candidate in [page] + [p for p in pages if p != page and is_login_url(p.url)]:
        issue = await visible_login_issue(candidate)
        if issue:
            kind, message = issue
            if kind == "expired":
                expired = message
            else:
                return ("sms_required" if kind == "sms_required" else "manual"), message
    if login_state.get("kind") and login_state.get("status") in ("failed", "sms_required"):
        kind = login_state["kind"]
        return (kind if kind in RETRYABLE_LOGIN_FAILURES or kind == "sms_required" else "manual"), login_state["message"]
    if expired:
        return ("unconfirmed_after_submit" if login_state.get("submitted") else "transient_before_submit"), expired
    return "manual", "未收到官网登录成功确认，请检查登录页面和网络"


async def login_failure_reason(page):
    return (await classify_login_failure(page))[1]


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


class LoginFormError(Exception):
    """A fixed message suitable for display. Never include raw DOM text."""
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


AGREEMENT_CONTROL = 'input[type="checkbox"], [role="checkbox"]'
# Map a checkbox to the visible terms paragraph. Avoid matching another checkbox
# just because both controls are somewhere inside the same login panel.
AGREEMENT_LABEL = r"""el => {
    const matches = node => {
        if (!node || !node.getClientRects().length) return false;
        const text = node.innerText || '';
        return /同意/.test(text) && /会员手册|隐私通知|隐私政策/.test(text);
    };
    const labelled = (el.getAttribute('aria-labelledby') || '').split(/\s+/)
        .map(id => document.getElementById(id)).filter(Boolean);
    for (const label of [...(el.labels || []), ...labelled])
        if (matches(label)) return label;
    if (/同意/.test(el.getAttribute('aria-label') || '') &&
        /会员手册|隐私通知|隐私政策/.test(el.getAttribute('aria-label'))) return el;
    for (let node = el; node && !node.matches('form,body,html'); node = node.parentElement) {
        if (node.querySelectorAll('input[type=checkbox],[role=checkbox]').length > 1 ||
            node.querySelector('input[type=password]')) break;
        if (matches(node)) return node;
    }
    return null;
}"""


async def confirm_login_agreement(panel, consent):
    controls = panel.locator(AGREEMENT_CONTROL)
    matches = []
    for control in await controls.element_handles():
        label = (await control.evaluate_handle(AGREEMENT_LABEL)).as_element()
        if label is not None:
            matches.append((control, label))
    if len(matches) != 1:
        raise LoginFormError("manual", "无法唯一识别官网会员协议选框，请检查当前登录表单")
    control, label = matches[0]
    if await control.is_checked():
        return
    if not consent:
        raise LoginFormError("manual", "尚未授权勾选官网会员协议")
    try:
        if await control.is_visible():
            await control.check(timeout=1800)
    except Exception:
        pass
    # Styled inputs may be hidden or covered. Click the visible label only
    # after checking that the first action hasn't already selected it.
    if not await control.is_checked():
        try:
            await label.click(timeout=1800)
        except Exception:
            pass
    if not await control.is_checked():
        raise LoginFormError("transient_before_submit", "会员协议未确认勾选，本次未提交登录")


@asynccontextmanager
async def member_verified(page):
    """Listen only to this login page and its own popup, on official API origins."""
    verified = asyncio.Event()
    readers = set()

    async def inspect(response):
        try:
            data = await response.json()
            result = data.get("result")
            if data.get("code") == 0 and isinstance(result, dict) and isinstance(result.get("queryFfpStatusDTO"), dict):
                verified.set()
        except Exception:
            pass

    def received(response):
        if is_member_response(response):
            job = asyncio.create_task(inspect(response))
            readers.add(job)
            job.add_done_callback(readers.discard)

    listened = [page]
    def popup(child):
        listened.append(child)
        child.on("response", received)
    page.on("popup", popup)
    page.on("response", received)
    try:
        yield verified
    finally:
        page.remove_listener("popup", popup)
        for observed in listened:
            observed.remove_listener("response", received)
        for job in list(readers):
            job.cancel()
        if readers:
            await asyncio.gather(*readers, return_exceptions=True)


async def verify_existing_login(page):
    # Operator may still be using a verification or SMS page. Keep it intact.
    async def blocked():
        for candidate in page.context.pages:
            if is_login_url(candidate.url):
                issue = await visible_login_issue(candidate)
                if issue and issue[0] != "expired":
                    return True
        return False
    try:
        async with asyncio.timeout(25):
            if await blocked():
                return False
            probe = await page.context.new_page()
            try:
                async with member_verified(probe) as verified:
                    await probe.goto(HOME, wait_until="commit", timeout=15000)
                    await asyncio.wait_for(verified.wait(), timeout=8)
                    return not await blocked()
            finally:
                await probe.close()
    except Exception:
        return False


ACCOUNT_SELECTOR = 'input[placeholder="请输入白鹭卡号/证件号码/手机号"]:visible'


async def submit_panel(field):
    """Closest common ancestor containing the password / submit action."""
    panel = field.locator("xpath=ancestor::*[.//button[normalize-space(.)='登录'] "
                          "or .//input[@type='submit' and @value='登录'] "
                          "or .//*[normalize-space(text())='登录']][1]")
    if await panel.count() != 1:
        raise LoginFormError("manual", "未找到会员登录表单，请检查官网页面")
    return panel


async def find_member_page(page, verified):
    if not is_login_url(page.url):
        await page.goto(LOGIN_URL, wait_until="commit", timeout=25000)
    for _ in range(32):
        if verified.is_set():
            return None
        if is_login_url(page.url):
            if await page.locator(ACCOUNT_SELECTOR).count() == 1:
                return page
            # The phone tab can be selected initially; switch before waiting on
            # the password field, which is hidden until the member tab is active.
            tab = page.get_by_text("会员登录", exact=True).locator("visible=true")
            if await tab.count() == 1:
                await tab.click(timeout=3000)
                await page.locator(ACCOUNT_SELECTOR).wait_for(timeout=4000)
                return page
        await asyncio.sleep(0.35)
    issue = await visible_login_issue(page)
    if issue and issue[0] != "expired":
        raise LoginFormError(*issue)
    raise LoginFormError("form_missing", "未加载出官网会员登录表单，本次未提交")


@asynccontextmanager
async def watch_login_click(page, button):
    """Only offer a second click while the original form is still idle."""
    active = asyncio.Event()
    def mark_active(_):
        active.set()

    def requested(request):
        try:
            if request.frame.page != page:
                return  # The home tab can be polling while the login tab is idle.
        except Exception:
            pass  # A request without an attributable frame might be this login.
        active.set()

    # A form submit or a loading indicator can precede the network request.
    form = await button.evaluate_handle("""button => {
        const doc = button.ownerDocument;
        const panel = button.closest('form') || button.parentElement;
        const busy = () => button.matches(':disabled, [aria-disabled=true]') ||
            !!button.closest('[aria-busy=true]') || !!panel.querySelector('[aria-busy=true]');
        let started = busy();
        const submitted = () => { started = true; };
        doc.addEventListener('submit', submitted, true);
        const observer = new MutationObserver(records => {
            if (busy() || records.some(r => r.oldValue === 'true' ||
                (r.target === button && r.attributeName === 'disabled'))) started = true;
        });
        observer.observe(panel, {subtree: true, attributes: true, attributeOldValue: true,
            attributeFilter: ['disabled', 'aria-disabled', 'aria-busy']});
        return {
            idle: () => button.isConnected && !started && !busy(),
            close: () => { observer.disconnect(); doc.removeEventListener('submit', submitted, true); }
        };
    }""")
    listeners = [(page.context, "request", requested), (page.context, "page", mark_active),
                 *((page, event, mark_active) for event in ("framenavigated", "close", "crash", "websocket"))]
    for emitter, event, callback in listeners:
        emitter.on(event, callback)
    async def idle():
        return (not active.is_set() and is_login_url(page.url) and
                await form.evaluate("state => state.idle()") and not active.is_set())
    try:
        yield idle
    finally:
        for emitter, event, callback in listeners:
            emitter.remove_listener(event, callback)
        try:
            await form.evaluate("state => state.close()")
            await form.dispose()
        except Exception:
            pass  # Navigation or a closed tab already discarded the listener.


async def perform_login(page, account, password, sms_code=None, *, consent=False, refresh_form=False, fresh_page=False):
    global login_state
    submitted = False
    retry_page = None
    def fail(kind, message):
        global login_state
        login_state = {"status": "sms_required" if kind == "sms_required" else "failed",
                       "kind": kind, "message": message, "submitted": submitted}
        return False
    try:
        async with asyncio.timeout(85):
            issue = None
            if sms_code is None:
                if consent is not True:
                    return fail("manual", "请先确认官网会员协议并授权登录")
                official = [p for p in reversed(page.context.pages) if is_login_url(p.url)]
                if official:
                    page = official[0]
                    for candidate in official:
                        issue = await visible_login_issue(candidate)
                        if issue and (issue[0] in ("sms_required", "sms_invalid", "captcha", "restricted")
                                      or ((refresh_form or fresh_page) and issue[0] == "credentials")):
                            return fail(*issue)
                    for candidate in official:
                        if await candidate.locator(ACCOUNT_SELECTOR).count() == 1:
                            page = candidate
                            break
                    issue = await visible_login_issue(page)
                if fresh_page:
                    retry_page = await page.context.new_page()
                    page, issue = retry_page, None
            elif not await has_sms_challenge(page):
                return fail("manual", "短信验证页面已变化，请刷新登录状态")
            async with member_verified(page) as verified:
                if sms_code is None:
                    if is_login_url(page.url) and (refresh_form or (issue and issue[0] == "expired")):
                        await page.goto(LOGIN_URL, wait_until="commit", timeout=25000)
                    target = await find_member_page(page, verified)
                    if target is None:
                        return True
                    page = target
                # Element handles bind to this document; a redirect cannot
                # cause a locator to fill a new document with the same fields.
                if not is_login_url(page.url):
                    return fail("manual", "未识别厦航会员登录页面，已停止填写")
                account_field = page.locator(ACCOUNT_SELECTOR)
                active_field = account_field if sms_code is None else page.locator('input[placeholder="请输入验证码"]:visible')
                if await active_field.count() != 1:
                    return fail("manual", "无法唯一识别当前会员验证表单")
                panel = await submit_panel(active_field)
                password_field = panel.locator('input[type="password"]:visible')
                sms_field = panel.locator('input[placeholder="请输入验证码"]:visible')
                if sms_code is None and await sms_field.count():
                    return fail(*((await visible_login_issue(page)) or ("manual", "当前页面要求验证，请人工处理")))
                if sms_code is None and await password_field.count() != 1:
                    return fail("manual", "未识别官网会员登录密码栏")
                submit = panel.get_by_role("button", name="登录", exact=True)
                if not await submit.count():
                    submit = panel.get_by_text("登录", exact=True).locator("visible=true")
                if await submit.count() != 1:
                    return fail("manual", "无法唯一识别官网表单的登录按钮")
                button = await submit.element_handle()
                if sms_code is None:
                    login_id = await account_field.element_handle()
                    secret = await password_field.element_handle()
                else:
                    secret = await sms_field.element_handle(timeout=3000)
                if not is_login_url(page.url):
                    return fail("manual", "官网登录页面已变化，请检查页面")
                if sms_code is None:
                    await login_id.fill(account, timeout=4000)
                await secret.fill(password if sms_code is None else sms_code, timeout=4000)
                if sms_code is None or await panel.locator(AGREEMENT_CONTROL).count():
                    await confirm_login_agreement(panel, consent)
                if not is_login_url(page.url):
                    return fail("manual", "官网登录页面已变化，请检查页面")
                await button.click(trial=True, timeout=3000)
                issue = await visible_login_issue(page)
                if issue and (issue[0] in ("expired", "restricted", "captcha") or
                              (sms_code is None and issue[0] in ("sms_required", "sms_invalid"))):
                    return fail("transient_before_submit" if issue[0] == "expired" else issue[0], issue[1])
                watcher = watch_login_click(page, button) if sms_code is None else nullcontext(None)
                async with watcher as idle:
                    submitted = True  # A timeout during click may follow dispatch.
                    await button.click(timeout=5000)
                    retry_at = time.monotonic() + IDLE_LOGIN_CLICK_SECONDS if idle else None
                    for _ in range(70):
                        if verified.is_set():
                            return True
                        issue = await visible_login_issue(page)
                        if issue:
                            kind, message = issue
                            if sms_code is None or kind != "sms_required":
                                return fail("unconfirmed_after_submit" if kind == "expired" else kind, message)
                        if retry_at is not None and time.monotonic() >= retry_at:
                            retry_at = None
                            if (await idle() and await button.is_visible() and await button.is_enabled()
                                    and await login_id.is_editable() and await secret.is_editable()
                                    and await login_id.input_value() == account and await secret.input_value() == password):
                                await confirm_login_agreement(panel, consent)
                                await button.click(trial=True, timeout=3000)
                                if not verified.is_set() and not await visible_login_issue(page) and await idle():
                                    login_state = {"status": "logging_in", "message": "第一次点击后表单没有响应，正在再次点击登录"}
                                    await button.click(timeout=5000)
                        await asyncio.sleep(0.5)
                return fail("unconfirmed_after_submit", "已提交登录，尚未收到官网会员状态确认")
    except LoginFormError as exc:
        if submitted and exc.kind == "transient_before_submit":
            return fail("unconfirmed_after_submit", "已尝试登录，会员协议状态有变化，等待官网会员确认")
        return fail(exc.kind, str(exc))
    except Exception as exc:
        if submitted:
            return fail("unconfirmed_after_submit", "已尝试提交登录，尚未收到官网会员状态确认")
        if (isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__ or
                any(code in str(exc) for code in TRANSIENT_NETWORK_ERRORS)):
            return fail("transient_before_submit", "登录页面加载或操作超时，本次未提交登录")
        return fail("manual", "登录表单操作失败，本次未提交，请检查官网页面")
    finally:
        # Leave an interactive challenge open for the operator.
        if retry_page is not None and (login_state.get("status") == "logging_in"
                                       or login_state.get("kind") in RETRYABLE_LOGIN_FAILURES):
            try:
                await retry_page.close()
            except Exception:
                pass


async def login_once(manual=False, fresh_page=False):
    global last_error, login_state, query_state
    if lock.locked():
        raise HTTPException(409, "请等待当前操作结束")
    if (await sms_status()).get("waiting"):
        return failed_login("sms_required", "官网正在等待新设备短信验证，请直接在系统填写验证码，不要重新发起登录")
    async with lock:
        try:
            value = load_credentials()
            if (not manual and not value.get("enabled")) or not value.get("consent") or not value.get("password"):
                return failed_login("configuration", "请先保存会员账号密码并确认登录授权；自动重登还需打开自动登录开关")
            legacy_uncertain = value.get("needsAttention") and value.get("loginFailureKind") in (None, "", "interrupted")
            if (value.get("loginFailureKind") == "manual" and value.get("loginFailureMessage") ==
                    "仍未收到官网会员状态确认，请在浏览器检查后手动登录"):
                value["loginFailureKind"] = "confirmation_missing"
            retry_confirmation = fresh_page and value.get("loginFailureKind") == "confirmation_missing"
            if value.get("needsAttention") and not manual and not legacy_uncertain and not retry_confirmation:
                return failed_login(value.get("loginFailureKind", "manual"),
                                    value.get("loginFailureMessage", "上次自动登录未成功，请在连接设置检查后手动测试"))
            delay = (max(0, math.ceil(value.get("lastAttempt", 0) + MANUAL_LOGIN_INTERVAL - time.time()))
                     if manual else auto_login_delay(value))
            if delay and not (legacy_uncertain and not manual):
                # A worker restart can leave a valid browser session. A read-only
                # check in a new tab does not submit the password or reset its timer.
                if (not manual and fresh_page and context is not None and context.pages
                        and await verify_existing_login(context.pages[0])):
                    clear_login_failure(value)
                    store_credentials(value)
                    last_error = ""
                    login_state = {"status": "verified", "message": "新页面已确认官网登录有效", "verifiedAt": int(time.time())}
                    return {"success": True, "message": login_state["message"]}
                return failed_login("cooldown", f"登录尝试间隔不足，{delay} 秒后可重试", None if manual else delay)
            if context is None or not context.pages:
                return failed_login("unavailable", "浏览器尚未就绪")
            verify_only = not manual and (legacy_uncertain or (
                not fresh_page and value.get("loginFailureKind") == "unconfirmed_after_submit"))
            refresh_form = not manual and value.get("loginFailureKind") == "transient_before_submit"
            value.update(lastAttempt=time.time(), needsAttention=True, loginFailureKind="interrupted",
                         loginFailureMessage="上次登录操作未正常结束，请检查后手动登录")
            store_credentials(value)  # Crash/restart must not cause a password retry loop.
            login_state = {"status": "logging_in", "message": "正在复核会员状态" if verify_only else "正在验证官网登录"}
            query_state = {"success": False}
            page = context.pages[0]
            if verify_only:
                ok = await verify_existing_login(page)
            else:
                ok = await perform_login(page, value["account"], value["password"],
                                         consent=value["consent"], refresh_form=refresh_form, fresh_page=fresh_page or refresh_form)
            if ok:
                clear_login_failure(value)
                message = "最近一次官网登录验证成功"
                try:
                    store_credentials(value)
                except Exception:
                    message = "官网登录验证成功，本机未能保存此次登录状态"
                last_error = ""
                login_state = {"status": "verified", "message": message, "verifiedAt": int(time.time())}
                return {"success": True, "message": login_state["message"]}
            if verify_only:
                login_state = {"status": "failed", "kind": "unconfirmed_after_submit",
                               "message": "未收到官网会员状态确认"}
            kind, last_error = await classify_login_failure(page)
            if verify_only and kind in RETRYABLE_LOGIN_FAILURES:
                kind, last_error = "confirmation_missing", "新页面复核未收到官网会员状态确认"
            retryable = kind in RETRYABLE_LOGIN_FAILURES
            value.update(needsAttention=not retryable, loginFailureKind=kind, loginFailureMessage=last_error)
            store_credentials(value)
            login_state = {"status": "sms_required" if kind == "sms_required" else "failed",
                           "reasonKind": kind, "message": last_error}
            return failed_login(kind, last_error, auto_login_delay(value) if retryable else None)
        except Exception:
            last_error = "自动登录配置或浏览器不可用，请检查配置及远程页面"
            login_state = {"status": "failed", "message": last_error}
        return failed_login("unavailable", last_error)


def authorized(authorization: str = Header(default="")):
    token = os.environ.get("BROWSER_WORKER_TOKEN", "")
    if not token or not secrets.compare_digest(authorization, "Bearer " + token):
        raise HTTPException(401, "Unauthorized")


@asynccontextmanager
async def lifespan(app):
    global context, lock, last_error, login_state, query_state, pending_sms
    from playwright.async_api import async_playwright
    # A desktop reconnect may create a new loop and browser in the same process.
    lock = asyncio.Lock()
    last_error, pending_sms = "", None
    login_state = {"status": "unknown", "message": "尚未验证登录"}
    query_state = {"success": False}
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            os.environ.get("BROWSER_PROFILE", "/data/profile"), headless=os.environ.get("BROWSER_HEADLESS", "0") == "1",
            executable_path=os.environ.get("BROWSER_EXECUTABLE_PATH") or None,
            no_viewport=True, locale="zh-CN",
            args=["--window-position=20,20", "--window-size=1360,900"],
            timezone_id="Asia/Shanghai", accept_downloads=False,
        )
        try:
            # Only the active, rate-limited query may send shopping requests.
            await context.route("**/offer/api/v3/offer/shopping*", lambda route: route.abort())
            page = context.pages[0] if context.pages else await context.new_page()
            if os.environ.get("BROWSER_HEADLESS", "0") != "1":
                await restore_windows()
            try:
                await page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
            except Exception:
                pass  # Remote desktop remains usable for network/login repair.
            yield
        finally:
            try:
                await context.close()
            finally:
                context, pending_sms = None, None


app = FastAPI(lifespan=lifespan, dependencies=[Depends(authorized)])
app.post("/login/config")(save_login_config)


class SmsRequest(BaseModel):
    challengeId: str = Field(max_length=128)
    code: SecretStr


@app.post("/login/sms")
async def submit_sms(body: SmsRequest):
    global last_error, pending_sms, login_state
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
        try:
            consent = load_credentials().get("consent") is True
        except Exception:
            consent = False
        if await perform_login(page, "", "", sms_code=code, consent=consent):
            pending_sms = None
            try:
                value = load_credentials()
                if value:
                    clear_login_failure(value)
                    store_credentials(value)
            except Exception:
                pass  # Actual login success must not be discarded for a config IO error.
            last_error = ""
            login_state = {"status": "verified", "message": "最近一次登录验证成功；尚未启动采集", "verifiedAt": int(time.time())}
            return {"success": True, "message": "短信验证及官网登录验证成功，可回任务页继续执行；定时任务需手动启用"}
        last_error = await login_failure_reason(page)
        login_state = {"status": "sms_required", "message": last_error}
        return {"success": False, "message": last_error}


class LoginRequest(BaseModel):
    manual: bool = False
    freshPage: bool = False


@app.post("/login")
async def login(body: LoginRequest):
    return await login_once(body.manual, fresh_page=body.freshPage)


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


def startup_login_pending():
    return login_state.get("status") == "unknown" and public_credentials()["enabled"]


@app.get("/status")
async def status():
    return {"available": context is not None, "maintenance": False,
            "startupLogin": startup_login_pending(),
            "busy": lock.locked(), "lastError": last_error, "autoLogin": public_credentials(),
            "sms": await sms_status(), "login": login_state, "query": query_state}


class Mode(BaseModel):
    maintenance: bool


@app.post("/mode")
async def mode(body: Mode):
    global last_error
    if lock.locked():
        raise HTTPException(409, "采集中，请先停止任务并等待当前请求结束")
    if body.maintenance:
        raise HTTPException(410, "请直接停止任务后操作浏览器")
    if (await sms_status()).get("waiting"):
        raise HTTPException(409, "请先完成新设备短信验证")
    async with lock:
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
    global last_error, query_state
    # Include preparing and releasing tabs in the budget. Both transports
    # (110s local, 115s server) must receive the result before they time out.
    try:
        async with asyncio.timeout(105):
            return await run_query(body)
    except TimeoutError:
        query_state = {"success": False}
        last_error = "浏览器处理本次查询超过 105 秒，请求已结束"
        return {"error": "network", "message": last_error}


async def run_query(body: Query):
    global last_error, query_state
    if (await sms_status()).get("waiting"):
        return {"error": "verification", "message": "请先完成短信验证"}
    if startup_login_pending():
        return {"error": "startup_login", "message": "浏览器已启动，正在准备自动登录"}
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
                code = re.search(r"net::ERR_[A-Z0-9_]+", failure)
                reason = code.group(0) if code else "网络请求失败"
                message = f"官网查询请求已发出但失败（{reason}）"
                if reason in TRANSIENT_NETWORK_ERRORS:
                    future.set_result({"error": "transient_network", "message": message})
                elif reason in ("net::ERR_TIMED_OUT", "net::ERR_FAILED", "net::ERR_CONNECTION_TIMED_OUT"):
                    future.set_result({"error": "network", "message": message})
                else:
                    future.set_result({"error": "browser", "message": message + "，请检查采集端到官网的网络"})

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
        try:
            await context.route(pattern, guard)
            async with asyncio.timeout(100):
                await submit(page, body)
                result = await future
            if result.get("error"):
                query_state = {"success": False}
                last_error = result["message"]
                return result
            if (result["status"] != 200 or result["data"].get("success") is not True
                    or result["data"].get("code") != 0):
                query_state = {"success": False}
                data = result["data"]
                # Only the isolated missing-page-credential response can be retried.
                # Leave challenges, rate limits and unfamiliar failures for inspection.
                if (result["status"] == 200 and str(data.get("code")) == "956100"
                        and str(data.get("tip")).strip().lower() == "uds-empty"
                        and not result.get("retryAfter")):
                    has_uds = bool(sent_request.headers.get("uds", "").strip())
                    header_status = "浏览器请求头中有 uds" if has_uds else "浏览器请求头中未见 uds"
                    last_error = f"官网返回 uds 缺失（956100），{header_status}，下次查询将使用新页面"
                    await page.close()
                    return {"error": "query_page", "message": last_error}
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
            if sent:
                last_error = "官网查询请求已发出，但在时限内未完成响应，请检查服务器网络和资源占用"
                return {"error": "network", "message": last_error}
            elif rejected:
                last_error = "官网发出了查询，但参数与任务不匹配，已拦截；请检查航线、日期或页面参数变化"
            else:
                last_error = "页面未在时限内发出查询请求，请检查网页加载、登录、验证码和服务器资源占用"
            return {"error": "browser", "message": last_error}
        except asyncio.CancelledError:
            query_state = {"success": False}
            last_error = "查询被中断，可从当前记录继续"
            raise
        except Exception as exc:
            query_state = {"success": False}
            last_error = f"浏览器操作失败（{type(exc).__name__}），请检查浏览器状态"
            return {"error": "browser", "message": last_error}
        finally:
            page.remove_listener("framenavigated", navigated)
            context.remove_listener("response", received)
            context.remove_listener("requestfailed", failed)
            for job in list(readers):
                job.cancel()
            await asyncio.wait_for(context.unroute(pattern, guard), timeout=3)
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)
