import json
import os
import sys
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
desktop = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(desktop), str(desktop.parent / "browser-worker")]

from PyQt5.QtWidgets import QApplication, QSpinBox
from management import ManagementPanel, ROOT
from task_panel import TaskPanel


class TaskPanelTests(unittest.TestCase):
    def until(self, condition):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for task control")

    def test_selected_task_run_progress_and_stop_share_admin_session(self):
        self.app = QApplication.instance() or QApplication([])
        requests = []
        retry_hours = {1: 2, 2: 2}
        statuses = {1: "idle", 2: "blocked"}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def route(self):
                requests.append((self.command, self.path, self.headers.get("Authorization")))
                if self.path == ROOT + "/tasks":
                    body = {"data": [{"id": i, "name": str(i), "status": s, "failureRetryHours": retry_hours[i]}
                                     for i, s in statuses.items()]}
                elif self.command == "PUT" and self.path == ROOT + "/tasks/2/failure-retry":
                    retry_hours[2] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["hours"]
                    body = {"success": True}
                elif self.command == "GET":
                    body = {"data": [{"status": "blocked", "completed": 94, "total": 357,
                                      "offerCount": 24, "message": "等待恢复"}]}
                else:
                    action = self.path.rsplit("/", 1)[-1]
                    statuses[2] = "running" if action == "run" else "stopping"
                    body = {"success": True, "message": "已提交"}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())
            do_GET = do_POST = do_PUT = route

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            manager = ManagementPanel()
            manager.timer.stop()
            manager.set_server(f"http://127.0.0.1:{server.server_port}")
            panel = TaskPanel(manager)
            try:
                self.assertFalse(panel.run.isEnabled())
                manager.token = "example"
                panel.show()
                self.until(lambda: not manager.pending and panel.selector.count() == 2)
                panel.selector.setCurrentIndex(1)
                self.until(lambda: not manager.pending and "94/357" in panel.progress.text())
                def edit_hours(dialog, form):
                    dialog.findChild(QSpinBox).setValue(3)
                    return True
                with patch.object(manager, "accept_form", edit_hours):
                    panel.retry.click()
                self.until(lambda: not manager.pending and panel.tasks[2]["failureRetryHours"] == 3)
                panel.run.click()
                self.until(lambda: not manager.pending and panel.stop.isEnabled())
                self.assertEqual(panel.selector.currentData(), 2)
                self.assertFalse(panel.run.isEnabled())
                panel.stop.click()
                self.until(lambda: not manager.pending and panel.state.text() == "正在停止")
                self.assertFalse(panel.stop.isEnabled())
                self.assertEqual([p for m, p, _ in requests if m == "POST"],
                                 [ROOT + "/tasks/2/run", ROOT + "/tasks/2/stop"])
                self.assertTrue(all(h == "Bearer example" for _, _, h in requests))
                manager.reset()
                self.assertEqual(panel.selector.count(), 0)
                self.assertFalse(panel.run.isEnabled())
            finally:
                panel.close()
                manager.close()
                server.shutdown()
