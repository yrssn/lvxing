import importlib.util
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
import unittest
from unittest.mock import patch, AsyncMock
import asyncio
import tempfile
import json

spec = importlib.util.spec_from_file_location("worker", Path(__file__).parents[1] / "app.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.query = worker.Query(dpt="SHA", arr="MEL", flightDate="2026-12-04")
        self.body = {"itineraries": [{"departureDate": "2026-12-04", "origin": {"airport": {"code": "SHA"}},
                                     "destination": {"airport": {"code": "MEL"}}}],
                     "passengerCount": {"adult": 1, "child": 0, "infant": 0},
                     "shoppingPreference": {"pricingMode": "Money"}}
        self.request = SimpleNamespace(url="https://csapi-2a.xiamenair.com/offer/api/v3/offer/shopping",
                                       method="POST", post_data_json=self.body)

    def test_matching_response_requires_route_date_passengers_and_cash(self):
        self.assertTrue(worker.matches_request(self.request, self.query))
        for key, value in (("departureDate", "2026-12-05"), ("destination", {"airport": {"code": "NRT"}})):
            with patch.dict(self.body["itineraries"][0], {key: value}):
                self.assertFalse(worker.matches_request(self.request, self.query))
        with patch.dict(self.body["passengerCount"], {"child": 1}):
            self.assertFalse(worker.matches_request(self.request, self.query))
        self.body["shoppingPreference"]["pricingMode"] = "Points"
        self.assertFalse(worker.matches_request(self.request, self.query))

    def test_wrong_host_is_rejected(self):
        self.request.url = "https://example.com/offer/api/v3/offer/shopping"
        self.assertFalse(worker.matches_request(self.request, self.query))

    def test_booking_url_has_single_adult_and_exact_requested_date(self):
        url = urlparse(worker.booking_url(self.query))
        qs = parse_qs(url.query)
        self.assertEqual(url.hostname, "www.xiamenair.com")
        self.assertEqual(qs["orgDateArr[0]"], ["2026-12-04"])
        self.assertEqual(qs["orgCodeArr[0]"], ["SHA"])
        self.assertEqual(qs["dstCodeArr[0]"], ["MEL"])
        self.assertEqual(qs["adtNum"], ["1"])

    def test_auth_requires_configured_matching_secret(self):
        with patch.dict(worker.os.environ, {"BROWSER_WORKER_TOKEN": "test-secret"}):
            worker.authorized("Bearer test-secret")
            with self.assertRaises(worker.HTTPException):
                worker.authorized("Bearer wrong")


class MaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_restore_windows_normalizes_before_positioning_and_deduplicates_tabs(self):
        sessions = [SimpleNamespace(send=AsyncMock(side_effect=[{"windowId": 7}, {}, {}]), detach=AsyncMock()),
                    SimpleNamespace(send=AsyncMock(return_value={"windowId": 7}), detach=AsyncMock())]
        ctx = SimpleNamespace(pages=[object(), object()], new_cdp_session=AsyncMock(side_effect=sessions))
        with patch.object(worker, "context", ctx):
            self.assertEqual(await worker.restore_windows(), 1)
        calls = sessions[0].send.await_args_list
        self.assertEqual(calls[1].args[1]["bounds"], {"windowState": "normal"})
        self.assertEqual(calls[2].args[1]["bounds"], {"left": 20, "top": 20, "width": 1360, "height": 900})
        self.assertEqual(sessions[1].send.await_count, 1)
        for session in sessions:
            session.detach.assert_awaited_once()

    async def test_window_reset_rejects_active_query(self):
        busy = asyncio.Lock()
        await busy.acquire()
        with patch.object(worker, "lock", busy):
            with self.assertRaises(worker.HTTPException) as raised:
                await worker.reset_window()
            self.assertEqual(raised.exception.status_code, 409)

    async def test_navigation_does_not_wait_for_unrelated_page_scripts(self):
        page = SimpleNamespace(goto=AsyncMock())
        await worker.submit(page, worker.Query(dpt="SHA", arr="MEL", flightDate="2026-12-04"))
        self.assertEqual(page.goto.call_args.kwargs["wait_until"], "commit")

    async def test_failed_allowed_request_reports_network_error_and_cleans_listeners(self):
        fixture = WorkerTests()
        fixture.setUp()
        fixture.request.failure = "net::ERR_CONNECTION_RESET"
        listeners = {}
        guards = []
        page = SimpleNamespace(close=AsyncMock(), on=lambda *args: None, remove_listener=lambda *args: None)
        ctx = SimpleNamespace(pages=[], new_page=AsyncMock(return_value=page),
                              on=lambda name, cb: listeners.update({name: cb}),
                              remove_listener=lambda name, cb: listeners.pop(name),
                              unroute=AsyncMock())
        async def register(pattern, guard):
            guards.append(guard)
        ctx.route = register
        async def submit(page, query):
            route = SimpleNamespace(request=fixture.request, continue_=AsyncMock(), abort=AsyncMock())
            await guards[0](route)
            # An aborted retry must not terminate the original query.
            retry = SimpleNamespace(**vars(fixture.request))
            listeners["requestfailed"](retry)
            listeners["requestfailed"](fixture.request)
        with patch.object(worker, "context", ctx), patch.object(worker, "maintenance", False), \
             patch.object(worker, "lock", asyncio.Lock()), patch.object(worker, "submit", submit):
            result = await worker.query(fixture.query)
            self.assertIn("ERR_CONNECTION_RESET", result["message"])
            self.assertTrue(worker.maintenance)
            self.assertEqual(listeners, {})
            ctx.unroute.assert_awaited_once()

    async def test_query_success_supersedes_old_login_failure_without_claiming_member_login(self):
        fixture = WorkerTests()
        fixture.setUp()
        listeners, guards = {}, []
        page = SimpleNamespace(close=AsyncMock(), on=lambda *args: None, remove_listener=lambda *args: None)
        ctx = SimpleNamespace(pages=[], new_page=AsyncMock(return_value=page),
                              on=lambda name, cb: listeners.update({name: cb}),
                              remove_listener=lambda name, cb: listeners.pop(name), unroute=AsyncMock())
        async def register(pattern, guard):
            guards[:] = [guard]
        ctx.route = register
        payload = {"success": True, "result": {"odInfos": []}}
        async def submit(page, query):
            await guards[0](SimpleNamespace(request=fixture.request, continue_=AsyncMock(), abort=AsyncMock()))
            listeners['response'](SimpleNamespace(request=fixture.request, status=200, headers={}, json=AsyncMock(return_value=payload)))
        old_login = {"status": "failed", "message": "未收到登录确认"}
        with patch.object(worker, 'context', ctx), patch.object(worker, 'maintenance', False), \
             patch.object(worker, 'lock', asyncio.Lock()), patch.object(worker, 'submit', submit), \
             patch.object(worker, 'login_state', old_login), patch.object(worker, 'query_state', {}), \
             patch.object(worker, 'last_error', '旧登录错误'):
            await worker.query(fixture.query)
            self.assertTrue(worker.query_state['success'])
            self.assertEqual(worker.login_state, old_login)
            self.assertEqual(worker.last_error, '')
            payload['success'] = False
            await worker.query(fixture.query)
            self.assertFalse(worker.query_state['success'])
            self.assertTrue(worker.maintenance)

    async def test_maintenance_prevents_any_query(self):
        with patch.object(worker, "maintenance", True), patch.object(worker, "context", None):
            result = await worker.query(worker.Query(dpt="SHA", arr="MEL", flightDate="2026-12-04"))
            self.assertEqual(result["error"], "maintenance")

    async def test_busy_worker_cannot_be_taken_over(self):
        import asyncio
        lock = asyncio.Lock()
        await lock.acquire()
        with patch.object(worker, "lock", lock):
            with self.assertRaises(worker.HTTPException):
                await worker.mode(worker.Mode(maintenance=True))
        lock.release()


class AutoLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_login_works_with_automatic_retry_disabled(self):
        await self.save(enabled=False)
        with patch.object(worker, 'context', SimpleNamespace(pages=[object()])), \
             patch.object(worker, 'perform_login', AsyncMock(return_value=True)) as login, \
             patch.object(worker, 'lock', asyncio.Lock()):
            self.assertFalse((await worker.login_once(manual=False))['success'])
            self.assertTrue((await worker.login_once(manual=True))['success'])
            login.assert_awaited_once()

    async def test_login_failure_messages_do_not_echo_page_secrets(self):
        page = SimpleNamespace(locator=lambda *args: SimpleNamespace(inner_text=AsyncMock(return_value='账号或密码错误 private-password 123456789')))
        result = await worker.login_failure_reason(page)
        self.assertIn('账号或密码错误', result)
        self.assertNotIn('private-password', result)
        self.assertNotIn('123456789', result)
    async def test_sms_is_bound_to_existing_page_and_success_clears_pending(self):
        page = SimpleNamespace(evaluate=AsyncMock(return_value="challenge"))
        challenge = {"id": "challenge", "page": page, "attempts": 0, "nextAttempt": 0}
        with patch.object(worker, "pending_sms", challenge), patch.object(worker, "lock", asyncio.Lock()), \
             patch.object(worker, "has_sms_challenge", AsyncMock(return_value=True)), \
             patch.object(worker, "perform_login", AsyncMock(return_value=True)) as perform, \
             patch.object(worker, "maintenance", True):
            result = await worker.submit_sms(worker.SmsRequest(challengeId="challenge", code="123456"))
            self.assertTrue(result["success"])
            self.assertFalse(worker.maintenance)
            self.assertIsNone(worker.pending_sms)
            perform.assert_awaited_once_with(page, "", "", sms_code="123456")
            self.assertNotIn("123456", json.dumps(result))
            self.assertFalse(self.config.exists())

    async def test_sms_rejects_stale_page_and_limits_attempts(self):
        for marker, attempts, expected in [("new-document", 0, 409), ("challenge", 3, 429)]:
            page = SimpleNamespace(evaluate=AsyncMock(return_value=marker))
            challenge = {"id": "challenge", "page": page, "attempts": attempts, "nextAttempt": 0}
            with patch.object(worker, "pending_sms", challenge), patch.object(worker, "lock", asyncio.Lock()), \
                 patch.object(worker, "has_sms_challenge", AsyncMock(return_value=True)), \
                 patch.object(worker, "perform_login", AsyncMock()) as perform:
                with self.assertRaises(worker.HTTPException) as error:
                    await worker.submit_sms(worker.SmsRequest(challengeId="challenge", code="123456"))
                self.assertEqual(error.exception.status_code, expected)
                perform.assert_not_awaited()

    async def test_wrong_sms_preserves_page_and_maintenance_without_persisting_code(self):
        page = SimpleNamespace(evaluate=AsyncMock(return_value="challenge"))
        challenge = {"id": "challenge", "page": page, "attempts": 0, "nextAttempt": 0}
        with patch.object(worker, "pending_sms", challenge), patch.object(worker, "lock", asyncio.Lock()), \
             patch.object(worker, "has_sms_challenge", AsyncMock(return_value=True)), \
             patch.object(worker, "perform_login", AsyncMock(return_value=False)), patch.object(worker, "maintenance", False):
            result = await worker.submit_sms(worker.SmsRequest(challengeId="challenge", code="123456"))
            self.assertFalse(result["success"])
            self.assertTrue(worker.maintenance)
            self.assertIs(worker.pending_sms["page"], page)
            self.assertEqual(challenge["attempts"], 1)
            self.assertNotIn("code", challenge)
            self.assertFalse(self.config.exists())

    async def test_pending_sms_prevents_password_login_from_reloading_page(self):
        with patch.object(worker, "lock", asyncio.Lock()), patch.object(worker, "sms_status", AsyncMock(return_value={"waiting": True})), \
             patch.object(worker, "perform_login", AsyncMock()) as perform:
            self.assertFalse((await worker.login_once(manual=True))["success"])
            perform.assert_not_awaited()

    async def test_official_form_requires_member_response_and_stops_at_captcha(self):
        for captcha in (False, True):
            listeners = {}
            account = SimpleNamespace(is_visible=AsyncMock(return_value=True), fill=AsyncMock())
            password = SimpleNamespace(fill=AsyncMock())
            challenge = SimpleNamespace(is_visible=AsyncMock(return_value=captcha))
            checkbox = SimpleNamespace(check=AsyncMock())
            response = SimpleNamespace(url="https://csapi-2a.xiamenair.com/user/mem/info", status=200,
                                       json=AsyncMock(return_value={"code": 0, "result": {"queryFfpStatusDTO": {}}}))
            async def click(**kwargs):
                listeners['response'](response)
            button = SimpleNamespace(click=AsyncMock(side_effect=click))
            page = SimpleNamespace(url=worker.LOGIN_URL, goto=AsyncMock(), bring_to_front=AsyncMock(),
                on=lambda key, cb: listeners.update({key: cb}), remove_listener=lambda key, cb: listeners.pop(key),
                get_by_placeholder=lambda text, **kw: account if '白鹭' in text else password if text == '请输入密码' else challenge,
                get_by_text=lambda *args, **kw: SimpleNamespace(click=AsyncMock()),
                locator=lambda *args: checkbox, get_by_role=lambda *args, **kw: button)
            self.assertEqual(await worker.perform_login(page, "example-account", "example-password"), not captcha)
            self.assertEqual(button.click.await_count, 0 if captcha else 1)
            self.assertEqual(listeners, {})

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Path(self.directory.name) / "credentials.enc"
        self.environment = patch.dict(worker.os.environ, {
            "BROWSER_CREDENTIALS_FILE": str(self.config), "BROWSER_WORKER_TOKEN": "test-only-key"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    async def save(self, **kwargs):
        data = dict(enabled=True, account="123456789", password="test-password", consent=True)
        data.update(kwargs)
        return await worker.save_login_config(worker.LoginConfig(**data))

    async def test_credentials_encrypted_masked_preserved_and_deleted(self):
        result = await self.save()
        self.assertNotIn("test-password", self.config.read_text())
        self.assertNotIn("123456789", json.dumps(result))
        self.assertNotIn("password", result)
        await self.save(account="", password="")
        self.assertEqual(worker.load_credentials()["password"], "test-password")
        with self.assertRaises(worker.HTTPException):
            await self.save(account="different-account", password="")
        await worker.save_login_config(worker.LoginConfig(clear=True))
        self.assertFalse(self.config.exists())
        self.assertFalse(worker.public_credentials()["configured"])

    async def test_enable_requires_explicit_consent(self):
        with self.assertRaises(worker.HTTPException):
            await self.save(consent=False)
        self.assertFalse(self.config.exists())

    async def test_success_hands_back_and_rate_limits_next_attempt(self):
        await self.save()
        perform = AsyncMock(return_value=True)
        with patch.object(worker, "context", SimpleNamespace(pages=[object()])), \
             patch.object(worker, "perform_login", perform), patch.object(worker, "maintenance", True):
            self.assertTrue((await worker.login_once())["success"])
            self.assertFalse(worker.maintenance)
            self.assertFalse((await worker.login_once())["success"])
            perform.assert_awaited_once()

    async def test_failure_survives_restart_and_preserves_maintenance(self):
        await self.save()
        with patch.object(worker, "context", SimpleNamespace(pages=[object()])), \
             patch.object(worker, "perform_login", AsyncMock(return_value=False)) as perform, \
             patch.object(worker, "maintenance", False):
            self.assertFalse((await worker.login_once())["success"])
            self.assertTrue(worker.maintenance)
            self.assertTrue(worker.load_credentials()["needsAttention"])
            with patch.object(worker.time, "time", return_value=worker.time.time() + 3600):
                self.assertFalse((await worker.login_once())["success"])
            perform.assert_awaited_once()

    def test_only_official_https_origins_can_verify_login(self):
        self.assertTrue(worker.is_login_url(worker.LOGIN_URL))
        self.assertFalse(worker.is_login_url("https://ecipuia.xiamenair.com.evil.test/"))
        self.assertFalse(worker.is_login_url("http://ecipuia.xiamenair.com/"))
        self.assertTrue(worker.is_member_response(SimpleNamespace(url="https://csapi-2a.xiamenair.com/user/mem/info", status=200)))
        self.assertFalse(worker.is_member_response(SimpleNamespace(url="https://evil.test/user/mem/info", status=200)))

    def test_key_rotation_fails_closed_without_returning_secrets(self):
        worker.store_credentials({"account": "123456789", "password": "test-password", "enabled": True})
        with patch.dict(worker.os.environ, {"BROWSER_WORKER_TOKEN": "different-key"}):
            result = worker.public_credentials()
            self.assertFalse(result["enabled"])
            self.assertTrue(result["needsAttention"])
            self.assertNotIn("test-password", json.dumps(result))
