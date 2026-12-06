"""In-process desktop lifecycle and relay protocol, with no external connections."""
import asyncio
from contextlib import asynccontextmanager, ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as worker
import local_client as client


class DesktopSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.reported = asyncio.Event()
        self.requests = []
        self.ping_status = 200
        self.command = {"id": "one", "path": "/status", "body": None}
        self.browser = AsyncMock()
        self.browser.pages = [AsyncMock(url="about:blank")]
        self.launch = AsyncMock(return_value=self.browser)

        @asynccontextmanager
        async def playwright():
            yield Mock(chromium=Mock(launch_persistent_context=self.launch))

        def dispatch(req):
            self.requests.append(req)
            if req.url.path.endswith("/ping"):
                return httpx.Response(self.ping_status, json={"success": True})
            if req.url.path.endswith("/poll"):
                commands = [self.command] if self.command else []
                self.command = None
                return httpx.Response(200, json={"commands": commands})
            self.reported.set()
            return httpx.Response(200, json={"success": True})

        real_client = httpx.AsyncClient
        def make_http_client(**kwargs):
            if "transport" not in kwargs:
                kwargs["transport"] = httpx.MockTransport(dispatch)
            return real_client(**kwargs)

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(httpx, "AsyncClient", side_effect=make_http_client))
        stack.enter_context(patch("playwright.async_api.async_playwright", playwright))
        stack.enter_context(patch.object(client, "_browser_path", return_value="sample-browser"))

    async def test_connect_poll_and_cancel_releases_browser_and_resets_session(self):
        worker.pending_sms = {"id": "stale"}
        worker.query_state = {"success": True}
        events = []
        job = asyncio.create_task(client.connect("https://example.test", "test-key", data_dir=self.data,
                                  notify=lambda state, msg: events.append((state, msg))))
        try:
            await asyncio.wait_for(self.reported.wait(), 2)
        finally:
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.assertEqual(events[-1][0], "connected")
        self.assertNotIn("test-key", str(events))
        self.assertTrue(self.launch.await_args.kwargs["headless"])
        self.assertEqual(Path(self.launch.await_args.args[0]), self.data / "profile")
        self.browser.close.assert_awaited_once()
        self.assertIsNone(worker.context)
        payload = json.loads(self.requests[-1].content)
        self.assertFalse(payload["data"]["maintenance"])
        self.assertFalse(payload["data"]["startupLogin"])
        self.assertFalse(payload["data"]["query"]["success"])
        self.assertEqual(client.saved_server(self.data), "https://example.test")

    async def test_key_never_reused_on_changed_server(self):
        (self.data / "connection.json").write_text('{"server":"https://old.test","key":"keepme"}', encoding="utf-8")
        with self.assertRaisesRegex(client.ClientError, "连接密钥"):
            await client.connect("https://different.test", "", data_dir=self.data)
        self.assertEqual(self.requests, [])
        self.assertIn("keepme", (self.data / "connection.json").read_text())

    async def test_bad_credentials_do_not_overwrite_old_pairing(self):
        self.ping_status = 401
        (self.data / "connection.json").write_text('{"server":"https://old.test","key":"keepme"}', encoding="utf-8")
        with self.assertRaisesRegex(client.ClientError, "密钥无效"):
            await client.connect("https://old.test", "incorrect", data_dir=self.data)
        self.assertIn("keepme", (self.data / "connection.json").read_text())
        self.launch.assert_not_awaited()

    async def test_same_local_port_does_not_send_key_to_new_ssh_target(self):
        url = "http://127.0.0.1:18080"
        client._save_settings(self.data, {"server": url, "key": "old-pair", "sshTarget": "first-host"})
        for target in ("second-host", ""):
            with self.assertRaisesRegex(client.ClientError, "连接密钥"):
                await client.connect(url, "", data_dir=self.data, ssh_target=target, reuse_unbound=True)
        self.assertEqual(self.requests, [])

    async def test_migration_of_loopback_key_requires_confirmed_target(self):
        url = "http://127.0.0.1:18080"
        client._save_settings(self.data, {"server": url, "key": "old-pair"})
        self.assertTrue(client.has_unbound_pairing(self.data, url))
        with self.assertRaisesRegex(client.ClientError, "连接密钥"):
            await client.connect(url, "", data_dir=self.data, ssh_target="first-host")
        self.assertEqual(self.requests, [])
        job = asyncio.create_task(client.connect(url, "", data_dir=self.data, ssh_target="first-host", reuse_unbound=True))
        try:
            await asyncio.wait_for(self.reported.wait(), 2)
        finally:
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.assertEqual(client._settings(self.data)["sshTarget"], "first-host")
        self.assertFalse(client.has_unbound_pairing(self.data, url))

    async def test_local_exe_data_dir_follows_legacy_checkout_or_user_appdata(self):
        program = self.data / "repo" / "local-gui" / "dist" / "client.exe"
        legacy = self.data / "repo" / "browser-worker" / ".local-browser"
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(program)), \
                patch.dict(os.environ, {"LOCALAPPDATA": str(self.data / "user-profile")}):
            self.assertEqual(client.default_data_dir(), self.data / "user-profile" / "LvxingLocalBrowser")
            legacy.mkdir(parents=True)
            (self.data / "repo" / "start-local-browser.ps1").touch()
            self.assertEqual(client.default_data_dir(), legacy)
