import importlib.util
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
import unittest
from unittest.mock import patch, AsyncMock
import asyncio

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
        page = SimpleNamespace(close=AsyncMock())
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
