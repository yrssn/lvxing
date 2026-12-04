"""SSH connection controls for the Windows desktop assistant."""
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import httpx
from PyQt5.QtCore import QSettings, Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QSpinBox, QWidget,
)

from ssh_tunnel import SshTunnel, TunnelError
from management import confirmation_dialog


class TunnelDialog(QDialog):
    def __init__(self, settings, current_url, parent):
        super().__init__(parent)
        self.setWindowTitle("连接服务器（SSH）")
        layout = QFormLayout(self)
        self.host = QLineEdit(settings.value("host", "", str))
        if not self.host.text():
            try:
                hostname = urlsplit(current_url).hostname
            except ValueError:
                hostname = None
            if hostname and hostname not in ("localhost", "127.0.0.1", "::1"):
                self.host.setText(hostname)
        self.host.setPlaceholderText("服务器公网 IP 或域名")
        self.user = QLineEdit(settings.value("username", "", str))
        self.user.setPlaceholderText("登录这台服务器的 SSH 用户名")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        layout.addRow("服务器", self.host)
        layout.addRow("SSH 用户名", self.user)
        layout.addRow("SSH 密码 / 私钥口令", self.password)
        self.keyfile = QLineEdit(settings.value("key_filename", "", str))
        self.keyfile.setPlaceholderText("使用密钥登录时选择私钥文件")
        choose = QPushButton("选择文件")
        choose.clicked.connect(self.choose_key)
        key_row = QHBoxLayout()
        key_row.addWidget(self.keyfile)
        key_row.addWidget(choose)
        layout.addRow("SSH 私钥", key_row)
        self.ports = {}
        for name, title, default in (("port", "SSH 端口", 22), ("remote_port", "服务器网站端口", 8080),
                                     ("local_port", "本机转发端口", 18080)):
            field = QSpinBox()
            field.setRange(1, 65535)
            field.setValue(settings.value(name, default, int))
            self.ports[name] = field
            layout.addRow(title, field)
        self.error = QLabel()
        layout.addRow(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("连接")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def choose_key(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择服务器 SSH 私钥")
        if path:
            self.keyfile.setText(path)

    def accept(self):
        host = self.host.text().strip()
        if not host or not self.user.text().strip() or any(c.isspace() or c in "/@" for c in host):
            self.error.setText("请填写服务器 IP 或域名和 SSH 用户名")
            return
        super().accept()

    def options(self):
        return dict(host=self.host.text().strip(), username=self.user.text().strip(),
                    key_filename=self.keyfile.text().strip(), **{k: p.value() for k, p in self.ports.items()})


class TunnelThread(QThread):
    verify = pyqtSignal(str, str, str)
    ready = pyqtSignal(str, str, int)
    failed = pyqtSignal(str)

    def __init__(self, data_dir, options, password, parent):
        super().__init__(parent)
        self.options, self.password = dict(options), password
        self.stop_event, self.answer_event = Event(), Event()
        self.trusted = False
        self.engine = SshTunnel(Path(data_dir) / "ssh_known_hosts", self.confirm_key)

    def confirm_key(self, host, algorithm, fingerprint):
        self.verify.emit(host, algorithm, fingerprint)
        self.answer_event.wait()
        return self.trusted and not self.stop_event.is_set()

    def stop(self):
        self.stop_event.set()
        self.answer_event.set()

    def run(self):
        try:
            self.engine.start(**self.options, password=self.password or None, vnc_local_port=0)
            self.password = ""
            if self.stop_event.is_set():
                return
            url = f"http://127.0.0.1:{self.engine.local_port}"
            try:
                with httpx.Client(timeout=6, trust_env=False) as client:
                    response = client.get(url + "/api/health")
                if response.status_code != 200 or response.json().get("status") != "ok":
                    raise ValueError()
            except (httpx.HTTPError, ValueError, AttributeError):
                raise TunnelError(f"SSH 已连通，但未收到比价系统的健康响应。请核对服务器网站端口 {self.options['remote_port']} 和服务状态。") from None
            identity = f"{self.options['host'].lower()}:{self.options['port']}/{self.options['remote_port']}/{self.engine.server_fingerprint}"
            self.ready.emit(url, identity, self.engine.vnc_local_port)
            while not self.stop_event.wait(.5):
                if not self.engine.is_active():
                    raise TunnelError("SSH 连接已断开，请点击「连接服务器（SSH）」重新连接。")
        except TunnelError as exc:
            if not self.stop_event.is_set():
                self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(f"SSH 连接失败（{type(exc).__name__}），请检查服务器地址和登录方式。")
        finally:
            self.password = ""
            self.engine.stop()


class TunnelBar(QWidget):
    starting = pyqtSignal()
    connected = pyqtSignal(str, str, int)
    ended = pyqtSignal()

    def __init__(self, data_dir, server_edit, parent):
        super().__init__(parent)
        self.data_dir, self.server_edit = data_dir, server_edit
        self.settings = QSettings(str(Path(data_dir) / "ssh.ini"), QSettings.IniFormat)
        self.thread = None
        self.trust_box = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.button = QPushButton("连接服务器（SSH）")
        self.button.clicked.connect(self.toggle)
        layout.addWidget(self.button)
        self.state = QLabel("HTTPS 网址可直接使用")
        self.state.setTextFormat(Qt.PlainText)
        self.state.setWordWrap(True)
        layout.addWidget(self.state, 1)

    def toggle(self):
        if self.thread:
            self.stop()
            return
        dialog = TunnelDialog(self.settings, self.server_edit.text(), self)
        if dialog.exec_() == QDialog.Accepted:
            self.begin(dialog.options(), dialog.password.text())
        dialog.password.clear()
        dialog.deleteLater()

    def begin(self, options, password):
        self.thread = TunnelThread(self.data_dir, options, password, self)
        self.thread.verify.connect(self.ask_trust)
        self.thread.ready.connect(self.on_ready)
        self.thread.failed.connect(self.state.setText)
        self.thread.finished.connect(self.on_finished)
        self.state.setText("正在连接服务器…")
        self.button.setText("取消连接")
        self.starting.emit()
        self.thread.start()

    def ask_trust(self, host, algorithm, fingerprint):
        job = self.thread
        if not job or job.stop_event.is_set():
            return
        box = confirmation_dialog(self, "首次连接这台 SSH 服务器",
                                  f"{host}\n{algorithm}\n{fingerprint}\n\n请向服务器管理员核对指纹，再决定是否继续连接。",
                                  "信任并连接")
        self.trust_box = box
        def answered(result):
            job.trusted = result == QDialog.Accepted
            job.answer_event.set()
            self.trust_box = None
            box.deleteLater()
        box.finished.connect(answered)
        box.open()

    def on_ready(self, url, identity, vnc_port):
        if self.thread.stop_event.is_set():
            return
        for name, value in self.thread.options.items():
            self.settings.setValue(name, value)
        self.settings.sync()
        self.button.setText("断开 SSH")
        self.state.setText("SSH 已连接，比价系统可用")
        self.connected.emit(url, identity, vnc_port)

    def stop(self):
        if self.thread:
            self.thread.stop()
            self.button.setEnabled(False)
            self.state.setText("正在断开 SSH…")
        if self.trust_box:
            self.trust_box.reject()

    def on_finished(self):
        if self.thread.stop_event.is_set():
            self.state.setText("SSH 已断开")
        self.thread.deleteLater()
        self.thread = None
        self.button.setEnabled(True)
        self.button.setText("连接服务器（SSH）")
        self.ended.emit()
