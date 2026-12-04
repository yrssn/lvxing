"""Exercise the desktop controls without an airline account or a visible browser."""
import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication, QLineEdit
import main
import tunnel_panel


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        with patch.object(main.local_client, "default_data_dir", return_value=Path(self.temp.name)):
            self.ui = main.Window()
        self.addCleanup(self.ui.close)

    def until(self, predicate):
        end = time.monotonic() + 6
        while not predicate() and time.monotonic() < end:
            self.qt.processEvents()
            time.sleep(.01)
        self.assertTrue(predicate())

    def test_headless_then_visible_and_stop(self):
        modes = []
        async def simulate(server, key, *, headless, notify, **options):
            modes.append(headless)
            notify("connected", "测试已连接")
            await asyncio.Future()
        self.ui.server.setText("http://127.0.0.1:18080")
        with patch.object(main.local_client, "connect", simulate):
            for mode in (self.ui.background, self.ui.visible):
                mode.setChecked(True)
                self.ui.start_button.click()
                self.until(lambda: self.ui.state.text() == "已连接")
                self.ui.stop_button.click()
                self.until(lambda: self.ui.thread is None)
        self.assertEqual(modes, [True, False])

    def test_tunnel_gui_confirms_host_checks_health_and_releases_session(self):
        class Health(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200 if self.path == "/api/health" else 404)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

        with ThreadingHTTPServer(("127.0.0.1", 0), Health) as app:
            Thread(target=app.serve_forever, daemon=True).start()
            try:
                with patch.object(tunnel_panel, "SshTunnel") as engine_type:
                    tunnel = self.ui.tunnel
                    engine = engine_type.return_value
                    engine.local_port, engine.vnc_local_port = app.server_port, 18081
                    engine.server_fingerprint = "SHA256:test"
                    def start(**options):
                        confirm = engine_type.call_args.args[1]
                        if not confirm("test-host", "ssh-test", engine.server_fingerprint):
                            raise tunnel_panel.TunnelError("未确认")
                    engine.start.side_effect = start
                    def trust():
                        if tunnel.trust_box:
                            tunnel.trust_box.accept()
                    timer = QTimer(self.ui)
                    timer.timeout.connect(trust)
                    timer.start(10)
                    options = dict(host="test-host", username="test-user", port=22, remote_port=8080, local_port=18080)
                    tunnel.begin(options, "test-password")
                    self.until(lambda: bool(self.ui.ssh_target))
                    timer.stop()
                    self.assertEqual(self.ui.server.text(), f"http://127.0.0.1:{app.server_port}")
                    self.assertEqual(self.ui.manage.remote_port, 18081)
                    self.assertFalse(self.ui.server.isEnabled())
                    self.assertTrue(self.ui.tabs.isEnabled())
                    self.assertNotIn("test-password", (self.ui.data_dir / "ssh.ini").read_text())
                    self.ui.manage.token = "test-session"
                    tunnel.stop()
                    self.until(lambda: tunnel.thread is None)
                    engine.stop.assert_called_once()
                    self.assertTrue(self.ui.server.isEnabled())
                    self.assertEqual(self.ui.manage.token, "")
            finally:
                app.shutdown()

    def test_sms_dialog_uses_active_browser_and_exact_challenge(self):
        state = {"mode": "server", "waiting": False}
        submitted = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def route(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if self.path.endswith("/settings"):
                    reply = {"mode": state["mode"], "online": True}
                elif self.path.endswith("/sms"):
                    submitted.append((self.headers.get("X-Xiamen-Endpoint"), body))
                    state["waiting"] = False
                    reply = {"success": True, "message": "已验证"}
                else:
                    reply = {"data": {"enabled": True, "available": True,
                                      "sms": {"waiting": state["waiting"], "challengeId": state["mode"] + "-sample"}}}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(reply).encode())
            do_GET = do_POST = route

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                self.ui.server.setText(f"http://127.0.0.1:{server.server_port}")
                panel = self.ui.manage
                panel.token = "test-only"
                # QDialog runs its own event loop. Enter a dummy code once it appears.
                timer = QTimer(self.ui)
                def enter_sms():
                    if panel.dialog:
                        panel.dialog.findChild(QLineEdit).setText("123456")
                        panel.dialog.accept()
                timer.timeout.connect(enter_sms)
                timer.start(15)
                for mode in ("server", "local"):
                    state.update(mode=mode, waiting=True)
                    panel.refresh()
                    self.until(lambda: not panel.pending and not state["waiting"])
                timer.stop()
                self.assertEqual(submitted, [
                    (m, {"challengeId": m + "-sample", "code": "123456"}) for m in ("server", "local")
                ])
            finally:
                server.shutdown()


if __name__ == "__main__":
    unittest.main()
