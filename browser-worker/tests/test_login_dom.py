"""Exercise real DOM interactions on intercepted, in-memory official-page fixtures."""
import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as worker
import local_client

MEM = "https://csapi-2a.xiamenair.com/user/mem/info"
FORM = """<html><meta charset=utf-8><div id="phone"></div>
<button onclick="member.hidden=false">会员登录</button><section id="member" hidden>
<input placeholder="请输入白鹭卡号/证件号码/手机号"><input type=password placeholder="请输入密码">
<label><input id="promo" type="checkbox">接收消息</label>
<label id="agreement"><input id="agree" type="checkbox" hidden>我已阅读并同意《白鹭俱乐部会员手册》及《隐私通知》</label>
<button onclick="window.attempts++;fetch('MEM')">登录</button></section><script>window.attempts=0</script></html>""".replace("MEM", MEM)


class LoginDomTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright, Error
        stack = AsyncExitStack()
        self.addAsyncCleanup(stack.aclose)
        playwright = await stack.enter_async_context(async_playwright())
        try:
            browser = await playwright.chromium.launch(executable_path=local_client._browser_path(None) or None)
        except Error as exc:
            if "Executable doesn't exist" in str(exc):
                self.skipTest("Requires an installed Chromium, Chrome or Edge.")
            raise
        stack.push_async_callback(browser.close)
        self.ctx = await browser.new_context()
        self.form = FORM
        self.member_calls = 0
        self.login_gets = 0
        async def respond(route):
            if route.request.url == MEM:
                self.member_calls += 1
                await route.fulfill(content_type="application/json", headers={"Access-Control-Allow-Origin": "*"},
                                    body=json.dumps({"code":0,"result":{"queryFfpStatusDTO":{}}}))
            elif worker.is_login_url(route.request.url):
                self.login_gets += 1
                await route.fulfill(content_type="text/html; charset=utf-8", body=self.form)
            elif route.request.url == worker.HOME:
                await route.fulfill(content_type="text/html", body=f"<script>fetch('{MEM}')</script>")
            else:
                await route.abort()
        await self.ctx.route("**/*", respond)
        self.page = await self.ctx.new_page()

    async def test_member_tab_hidden_checkbox_and_same_context_readonly_verify(self):
        await self.page.goto(worker.LOGIN_URL)
        with patch.object(worker, "context", self.ctx):
            self.assertTrue(await worker.perform_login(self.page,"local","test",consent=True,refresh_form=True),
                            worker.login_state)
            self.assertEqual(self.login_gets, 2)
            self.assertEqual(await self.page.evaluate("window.attempts"), 1)
            self.assertTrue(await self.page.locator("#agree").is_checked())
            self.assertFalse(await self.page.locator("#promo").is_checked())
            self.assertTrue(await worker.verify_existing_login(self.page))
            self.assertEqual(self.member_calls,2)
            self.assertEqual(self.ctx.pages, [self.page])
            self.assertEqual(await self.page.evaluate("window.attempts"),1)

    async def test_no_form_and_no_member_response_is_inconclusive(self):
        self.form = "<p>您好</p><a>我的订单</a><a>注销</a>"
        with patch.object(worker, "context", self.ctx), patch.object(worker, "login_state", {"status": "logging_in"}):
            self.assertFalse(await worker.perform_login(self.page, "local", "test", consent=True, fresh_page=True))
            self.assertEqual((await worker.classify_login_failure(self.page))[0], "form_missing")
            self.assertEqual(self.ctx.pages, [self.page])
            self.assertEqual(self.member_calls, 0)

    async def test_challenge_in_another_tab_blocks_refresh_and_probe(self):
        await self.page.goto(worker.LOGIN_URL)
        popup = await self.ctx.new_page()
        self.form = FORM + "<p>请拖动滑块</p>"
        await popup.goto(worker.LOGIN_URL)
        with patch.object(worker, "context", self.ctx):
            self.assertFalse(await worker.perform_login(self.page,"local","test",consent=True,refresh_form=True))
            self.assertFalse(await worker.verify_existing_login(self.page))
        self.assertEqual(self.login_gets,2)
        self.assertEqual(self.member_calls,0)
        self.assertEqual(len(self.ctx.pages),2)

    async def test_delayed_login_submits_in_a_new_tab_in_the_same_context(self):
        await self.page.goto(worker.LOGIN_URL)
        with patch.object(worker, "context", self.ctx), patch.object(worker, "login_state", {"status": "logging_in"}):
            self.assertTrue(await worker.perform_login(self.page, "local", "test", consent=True, fresh_page=True))
        self.assertEqual(await self.page.evaluate("window.attempts"), 0)
        self.assertEqual(self.login_gets, 2)
        self.assertEqual(self.member_calls, 1)
        self.assertEqual(self.ctx.pages, [self.page])

    async def submit_with_handler(self, handler):
        self.form = FORM + f"""<script>
            document.querySelector('#member button').onclick = async () => {{
                window.attempts++;
                {handler}
            }};
        </script>"""
        await self.page.goto(worker.LOGIN_URL)
        with patch.object(worker, "context", self.ctx), patch.object(worker, "IDLE_LOGIN_CLICK_SECONDS", 0.5):
            return await worker.perform_login(self.page, "local", "test", consent=True)

    async def test_first_idle_click_gets_one_more_click(self):
        success = await self.submit_with_handler(f"""
            if (window.attempts === 2 && document.querySelector('#agree').checked)
                await fetch('{MEM}');
        """)
        self.assertTrue(success, worker.login_state)
        self.assertEqual(await self.page.evaluate("window.attempts"), 2)
        self.assertEqual(self.member_calls, 1)

    async def test_idle_login_button_is_never_clicked_a_third_time(self):
        success = await self.submit_with_handler("""
            if (window.attempts === 1)
                setTimeout(() => document.body.append('请拖动滑块'), 4000);
            if (window.attempts > 2) document.body.append('请拖动滑块');
        """)
        self.assertFalse(success)
        self.assertEqual(await self.page.evaluate("window.attempts"), 2)
        self.assertEqual(self.member_calls, 0)

    async def test_sent_password_request_waits_for_delayed_confirmation(self):
        posts = []
        async def accept(route):
            posts.append(route.request.method)
            await route.fulfill(status=200, body="ok")
        await self.ctx.route("**/fixture-auth", accept)
        success = await self.submit_with_handler(f"""
            await fetch('/fixture-auth', {{method: 'POST'}});
            setTimeout(() => fetch('{MEM}'), 2200);
        """)
        self.assertTrue(success, worker.login_state)
        self.assertEqual(await self.page.evaluate("window.attempts"), 1)
        self.assertEqual(posts, ["POST"])

    async def test_first_click_showing_verification_preserves_form(self):
        success = await self.submit_with_handler("document.body.append('请拖动滑块');")
        self.assertFalse(success)
        self.assertEqual(await self.page.evaluate("window.attempts"), 1)
        self.assertEqual(self.login_gets, 1)
        self.assertEqual(self.member_calls, 0)

    async def test_inert_agreement_cannot_submit(self):
        self.form = FORM.replace('type="checkbox" hidden','type="checkbox" onclick="event.preventDefault()" hidden')
        await self.page.goto(worker.LOGIN_URL)
        with patch.object(worker, "context", self.ctx):
            self.assertFalse(await worker.perform_login(self.page,"local","test",consent=True))
            self.assertEqual((await worker.classify_login_failure(self.page))[0], "transient_before_submit")
        self.assertEqual(await self.page.evaluate("window.attempts"),0)

    async def test_sms_only_form_on_original_page(self):
        self.form = ('<meta charset=utf-8><form onsubmit="return false"><p>新设备 已发送验证码</p>'
                     '<input placeholder="请输入验证码"><button>登录</button></form>'
                     f"<script>document.querySelector('button').onclick=()=>fetch('{MEM}')</script>")
        await self.page.goto(worker.LOGIN_URL)
        self.assertTrue(await worker.perform_login(self.page,"","",sms_code="123456"), worker.login_state)
        self.assertEqual(self.login_gets,1)
        self.assertEqual(self.member_calls,1)
