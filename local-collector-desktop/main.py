"""Windows desktop entry point for the local collector and server management."""
import asyncio
import secrets
import sys
from datetime import datetime
from pathlib import Path
from threading import Event

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication, QButtonGroup, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QPushButton, QRadioButton, QTabWidget, QTextEdit,
    QVBoxLayout, QWidget,
)

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "browser-worker"))

import local_client
from management import ManagementPanel, confirm_action
from task_panel import TaskPanel
from tunnel_panel import TunnelBar


class CollectorThread(QThread):
    event = pyqtSignal(str, str)

    def __init__(self, server, key, data_dir, headless, worker_id, parent=None, **connection):
        super().__init__(parent)
        self.options = dict(data_dir=data_dir, headless=headless, worker_id=worker_id, **connection)
        self.server = server
        self.key = key
        self.stopping = Event()
        self.loop = self.task = None

    async def connect(self):
        self.loop = asyncio.get_running_loop()
        self.task = asyncio.current_task()
        if self.stopping.is_set():
            return
        try:
            await local_client.connect(self.server, self.key, notify=self.event.emit, **self.options)
        finally:
            self.key = ""
            self.task = self.loop = None

    def run(self):
        try:
            asyncio.run(self.connect())
        except asyncio.CancelledError:
            pass
        except local_client.ClientError as exc:
            self.event.emit("error", str(exc))
        except Exception as exc:
            self.event.emit("error", f"采集端启动失败（{type(exc).__name__}）。请检查服务器连接和本机浏览器。")

    def stop(self):
        self.stopping.set()
        loop, task = self.loop, self.task
        if loop and task:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # Worker finished between the UI click and signal delivery.


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("厦航采集助手")
        self.resize(680, 620)
        self.thread = None
        self.closing = False
        self.ssh_target = ""
        self.worker_id = secrets.token_urlsafe(24)
        self.data_dir = local_client.default_data_dir()
        self.setCentralWidget(QWidget())
        layout = QVBoxLayout(self.centralWidget())
        layout.setContentsMargins(20, 16, 20, 16)
        address = QFormLayout()
        self.server = QLineEdit()
        self.server.setPlaceholderText("https://服务器域名 或 http://127.0.0.1:18080")
        address.addRow("服务器网址", self.server)
        layout.addLayout(address)
        self.tunnel = TunnelBar(self.data_dir, self.server, self)
        layout.addWidget(self.tunnel)
        self.tunnel.starting.connect(self.ssh_starting)
        self.tunnel.connected.connect(self.ssh_ready)
        self.tunnel.ended.connect(self.ssh_ended)
        self.tabs = tabs = QTabWidget()
        layout.addWidget(tabs)
        local = QWidget()
        tabs.addTab(local, "本机采集")
        self.manage = ManagementPanel()
        tabs.addTab(self.manage, "登录与远程管理")
        tabs.addTab(TaskPanel(self.manage), "采集任务")
        panel = QVBoxLayout(local)
        panel.setSpacing(12)
        creds = QFormLayout()
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.Password)
        self.key.setPlaceholderText("首次填写配对密钥，再次连接同一服务器可留空")
        creds.addRow("连接密钥", self.key)
        panel.addLayout(creds)
        modes = QHBoxLayout()
        self.background = QRadioButton("后台采集（无头）")
        self.visible = QRadioButton("显示浏览器（有头）")
        self.mode_group = QButtonGroup(self)
        for mode in (self.background, self.visible):
            self.mode_group.addButton(mode)
            modes.addWidget(mode)
        self.background.setChecked(True)
        panel.addLayout(modes)
        tip = QLabel("连接后，到“登录与远程管理”启用本地采集、登录厦航并交还采集。需要手动处理图形验证时，请用有头模式。")
        tip.setWordWrap(True)
        panel.addWidget(tip)
        buttons = QHBoxLayout()
        self.start_button = QPushButton("连接本机采集端")
        self.stop_button = QPushButton("断开连接")
        self.stop_button.setEnabled(False)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        buttons.addStretch()
        panel.addLayout(buttons)
        self.state = QLabel("未连接")
        panel.addWidget(self.state)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.document().setMaximumBlockCount(200)
        panel.addWidget(self.log, 1)
        self.start_button.clicked.connect(self.start_local)
        self.stop_button.clicked.connect(self.stop_local)
        self.server.textChanged.connect(self.server_changed)
        self.manage.pairKeyReady.connect(self.key.setText)
        try:
            self.server.setText(local_client.saved_server(self.data_dir))
        except (OSError, ValueError):
            self.report("error", "未能读取已有连接配置，请重新填写服务器网址。")

    def server_changed(self, server):
        self.key.clear()
        self.manage.set_server(server)

    def ssh_starting(self):
        self.manage.reset()
        self.key.clear()
        self.server.setEnabled(False)
        self.tabs.setEnabled(False)

    def ssh_ready(self, url, identity, vnc_port):
        self.server.setText(url)
        self.ssh_target = identity
        self.manage.remote_port = vnc_port
        self.tabs.setEnabled(True)

    def ssh_ended(self):
        self.ssh_target = ""
        self.manage.remote_port = 6080
        self.manage.reset()
        self.key.clear()
        if self.thread:
            self.stop_local()
        self.server.setEnabled(not self.thread)
        self.tabs.setEnabled(True)
        if self.closing:
            self.close()

    def report(self, state, message):
        labels = {"connecting": "正在连接", "connected": "已连接",
                  "reconnecting": "正在重连", "error": "连接失败"}
        if state in labels:
            self.state.setText(labels[state])
        # insertPlainText prevents upstream markup from being rendered.
        cursor = self.log.textCursor()
        cursor.movePosition(cursor.End)
        cursor.insertText(f"{datetime.now():%H:%M:%S}  {message}\n")
        self.log.setTextCursor(cursor)

    def start_local(self):
        if self.thread:
            return
        server = self.server.text().strip()
        if not server:
            self.server.setFocus()
            self.report("error", "请先填写服务器网址。")
            return
        key = self.key.text().strip()
        reuse_unbound = False
        try:
            if self.ssh_target and not key and local_client.has_unbound_pairing(self.data_dir, server):
                host = self.tunnel.thread.options["host"]
                reuse_unbound = confirm_action(
                    self, "使用已保存的配对",
                    f"以前的配置只记录了本机转发地址。确认 {host} 是上次配对的比价系统，并使用已保存的密钥？",
                    "使用已保存的配对")
                if not reuse_unbound:
                    self.report("error", "请到「登录与远程管理」为这台服务器配对。")
                    return
        except (OSError, ValueError) as exc:
            self.report("error", str(exc))
            return
        self.thread = CollectorThread(server, key, self.data_dir, self.background.isChecked(),
                                      self.worker_id, self, ssh_target=self.ssh_target, reuse_unbound=reuse_unbound)
        self.thread.event.connect(self.report)
        self.thread.finished.connect(self.local_finished)
        for control in (self.start_button, self.server, self.key, self.background, self.visible):
            control.setEnabled(False)
        self.key.clear()
        self.stop_button.setEnabled(True)
        self.tunnel.button.setEnabled(False)
        self.state.setText("正在连接")
        self.thread.start()

    def stop_local(self):
        if self.thread and self.stop_button.isEnabled():
            self.stop_button.setEnabled(False)
            self.state.setText("正在断开连接")
            self.thread.stop()

    def local_finished(self):
        self.thread.deleteLater()
        self.thread = None
        for control in (self.start_button, self.key, self.background, self.visible):
            control.setEnabled(True)
        self.server.setEnabled(not self.tunnel.thread)
        self.tunnel.button.setEnabled(True)
        self.stop_button.setEnabled(False)
        if self.state.text() != "连接失败":
            self.state.setText("未连接")
        if self.closing:
            self.close()

    def closeEvent(self, event):
        self.closing = True
        if self.thread:
            self.stop_local()
            event.ignore()
            return
        if self.tunnel.thread:
            self.tunnel.stop()
            event.ignore()
            return
        super().closeEvent(event)


def main():
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    app = QApplication(sys.argv)
    app.setApplicationName("厦航采集助手")
    app.setStyle("Fusion")
    window = Window()
    window.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
