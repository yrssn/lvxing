"""Desktop controls for the existing FastAPI administrator and browser APIs."""
from threading import Thread

import httpx
from PyQt5.QtCore import Qt, QRegularExpression, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices, QRegularExpressionValidator
from PyQt5.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from local_client import normalize_server


ROOT = "/api/xiamenair"
ENDPOINTS = {"local": "本地浏览器", "server": "服务器", "miniapp": "小程序"}


class ApiError(Exception):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def request(client, method, path, body=None, endpoint=None):
    headers = {"X-Xiamen-Endpoint": endpoint} if endpoint else {}
    response = client.request(method, path, json=body, headers=headers)
    if not response.is_success:
        try:
            detail = response.json().get("detail")
        except (AttributeError, ValueError):
            detail = None
        # Validation error lists may contain input values such as credentials.
        message = detail if isinstance(detail, str) else f"服务器返回 HTTP {response.status_code}"
        raise ApiError(message, response.status_code)
    value = response.json()
    if not isinstance(value, dict):
        raise ApiError("服务器响应格式不正确，请检查服务器网址")
    return value


def snapshot(client):
    relay = request(client, "GET", ROOT + "/local/settings")
    mode = relay.get("mode")
    browser = {}
    if mode in ("local", "server") and (mode != "local" or relay.get("online")):
        browser = request(client, "GET", ROOT + "/browser", endpoint=mode)["data"]
    return relay, browser


def for_current(client, mode, suffix, body):
    current = request(client, "GET", ROOT + "/local/settings").get("mode")
    if current != mode:
        raise ApiError("当前采集端已切换，请确认新的采集端后再操作")
    return request(client, "POST", ROOT + "/browser/" + suffix, body, endpoint=mode)


def make_button(text, action, layout):
    widget = QPushButton(text)
    widget.clicked.connect(action)
    layout.addWidget(widget)
    return widget


def label(text=""):
    widget = QLabel(text)
    widget.setWordWrap(True)
    widget.setTextFormat(Qt.PlainText)
    return widget


def password_box():
    widget = QLineEdit()
    widget.setEchoMode(QLineEdit.Password)
    return widget


def confirmation_dialog(parent, title, message, affirmative):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    layout = QVBoxLayout(dialog)
    info = label(message)
    info.setTextInteractionFlags(Qt.TextSelectableByMouse)
    layout.addWidget(info)
    buttons = QDialogButtonBox(QDialogButtonBox.Yes | QDialogButtonBox.Cancel)
    buttons.button(QDialogButtonBox.Yes).setText(affirmative)
    cancel = buttons.button(QDialogButtonBox.Cancel)
    cancel.setText("取消")
    cancel.setDefault(True)
    cancel.setFocus()
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    return dialog


def confirm_action(parent, title, message, affirmative):
    dialog = confirmation_dialog(parent, title, message, affirmative)
    try:
        return dialog.exec_() == QDialog.Accepted
    finally:
        dialog.deleteLater()


class ManagementPanel(QWidget):
    pairKeyReady = pyqtSignal(str)
    stateChanged = pyqtSignal()
    _finished = pyqtSignal(int, object, object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.remote_port = 6080
        self.server = self.token = self.username = ""
        self.epoch = 0
        self.pending = False
        self.relay, self.browser = {}, {}
        self.sms_seen = None
        self.dialog = None
        layout = QVBoxLayout(self)
        session = QHBoxLayout()
        self.session_label = label("请先填写服务器网址")
        session.addWidget(self.session_label, 1)
        self.auth_button = make_button("管理员登录", self.sign_in, session)
        layout.addLayout(session)

        group = QGroupBox("采集端")
        contents = QVBoxLayout(group)
        self.current = label()
        contents.addWidget(self.current)
        buttons = QHBoxLayout()
        self.local_button = make_button("启用本地", lambda: self.switch("local"), buttons)
        self.server_button = make_button("启用服务器", lambda: self.switch("server"), buttons)
        self.pair_button = make_button("生成配对密钥", self.pair, buttons)
        contents.addLayout(buttons)
        layout.addWidget(group)

        browser_group = QGroupBox("厦航浏览器")
        browser_layout = QVBoxLayout(browser_group)
        self.browser_info = label()
        browser_layout.addWidget(self.browser_info)
        login_row = QHBoxLayout()
        self.login_button = make_button("登录厦航", self.air_login, login_row)
        self.sms_button = make_button("填写短信验证码", self.sms_login, login_row)
        self.refresh_button = make_button("刷新状态", self.refresh, login_row)
        browser_layout.addLayout(login_row)
        ops = QHBoxLayout()
        self.maintenance_button = make_button("进入登录维护", lambda: self.maintenance(True), ops)
        self.handback_button = make_button("交还采集", lambda: self.maintenance(False), ops)
        self.remote_button = make_button("打开远程浏览器", self.open_remote, ops)
        browser_layout.addLayout(ops)
        layout.addWidget(browser_group)
        self.message = label()
        layout.addWidget(self.message)
        layout.addStretch()
        self._finished.connect(self._complete)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(5000)
        self.paint_state()

    def set_server(self, url):
        try:
            url = normalize_server(url)
        except ValueError:
            url = ""
        if url != self.server:
            self.server = url
            self.reset()

    def reset(self):
        self.epoch += 1
        self.token = self.username = ""
        self.sms_seen = None
        self.relay, self.browser = {}, {}
        self.pending = False
        self.message.clear()
        if self.dialog:
            self.dialog.reject()
        self.paint_state()

    def paint_state(self):
        mode = self.relay.get("mode")
        name = ENDPOINTS.get(mode, "待获取")
        connected = bool(self.token)
        ready = connected and not self.pending
        eligible = ready and mode in ("server", "local") and bool(self.browser.get("available"))
        sms = self.browser.get("sms") or {}
        waiting = sms.get("waiting", False)
        status = ("采集中" if self.browser.get("busy") else "登录维护中"
                  if self.browser.get("maintenance") else "已交还采集")
        if not self.browser.get("available"):
            status = ("当前使用小程序接口" if mode == "miniapp" else "浏览器未就绪")
        self.session_label.setText(
            f"管理员 {self.username}" if connected else
            "请使用系统管理员账号登录" if self.server else "请先填写有效的服务器网址")
        self.auth_button.setText("退出管理员" if connected else "管理员登录")
        self.auth_button.setEnabled(bool(self.server) and not self.pending)
        self.current.setText(f"当前采集端　{name}    本地执行端　{'在线' if self.relay.get('online') else '离线'}"
                             if self.relay else "登录后显示当前采集端")
        self.local_button.setEnabled(ready and mode != "local" and bool(self.relay.get("online")))
        self.server_button.setEnabled(ready and mode != "server" and bool(mode))
        self.pair_button.setEnabled(ready and bool(self.relay))
        self.pair_button.setText("重新配对" if self.relay.get("paired") else "生成配对密钥")
        self.browser_info.setText(" · ".join(filter(None, [status, self.browser.get("lastError")])) if self.relay else "")
        self.refresh_button.setEnabled(ready)
        self.login_button.setEnabled(eligible and not waiting)
        self.sms_button.setEnabled(eligible and waiting and bool(sms.get("challengeId")) and sms.get("attemptsLeft", 3) > 0)
        self.handback_button.setEnabled(eligible and bool(self.browser.get("maintenance")) and not waiting)
        self.maintenance_button.setEnabled(eligible and not self.browser.get("maintenance"))
        self.remote_button.setEnabled(connected and mode == "server" and self.browser.get("enabled", False))
        self.stateChanged.emit()

    def submit(self, fn, success, progress="", on_error=None):
        if self.pending or not self.server:
            return
        self.pending = True
        if progress:
            self.message.setText(progress)
        self.paint_state()
        epoch, server, token = self.epoch, self.server, self.token
        def work():
            result, error = None, None
            try:
                headers = {"Authorization": "Bearer " + token} if token else {}
                with httpx.Client(base_url=server, headers=headers, follow_redirects=False,
                                  trust_env=False, timeout=httpx.Timeout(250, connect=12)) as client:
                    result = fn(client)
            except ApiError as exc:
                error = exc
            except httpx.RequestError as exc:
                error = ApiError(f"连接失败（{type(exc).__name__}）。使用本机转发地址时，请先点击顶部「连接服务器（SSH）」。")
            except (KeyError, ValueError, TypeError):
                error = ApiError("服务器响应不完整，请确认连接的是管理系统")
            except Exception:
                error = ApiError("请求未完成，请刷新状态后再试")
            try:
                self._finished.emit(epoch, result, error, (success, on_error))
            except RuntimeError:
                pass  # Window was closed during an outstanding request.
        Thread(target=work, daemon=True).start()

    def _complete(self, epoch, result, error, callbacks):
        if epoch != self.epoch:
            return
        self.pending = False
        success, on_error = callbacks
        if error:
            if error.status in (401, 403) and self.token:
                self.reset()
            self.message.setText(str(error))
            if on_error:
                on_error(str(error))
        else:
            success(result)
        self.paint_state()

    def refresh(self):
        if self.token and not self.pending and not self.dialog:
            self.submit(snapshot, self._update_snapshot)

    def _update_snapshot(self, data):
        self.relay, self.browser = data
        self.paint_state()
        key = (self.relay.get("mode"), (self.browser.get("sms") or {}).get("challengeId"))
        if self.sms_button.isEnabled() and key != self.sms_seen:
            self.sms_seen = key
            self.sms_login()

    def form(self, title):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        form = QFormLayout(dialog)
        return dialog, form

    def accept_form(self, dialog, form):
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确定")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        self.dialog = dialog
        try:
            return dialog.exec_() == QDialog.Accepted
        finally:
            self.dialog = None
            dialog.deleteLater()

    def sign_in(self):
        if self.token:
            self.reset()
            return
        dialog, form = self.form("系统管理员登录")
        user, password = QLineEdit(), password_box()
        form.addRow(label(self.server))
        form.addRow("管理员账号", user)
        form.addRow("管理员密码", password)
        if not self.accept_form(dialog, form):
            return
        username, secret = user.text().strip(), password.text()
        if not username or not secret:
            self.message.setText("请填写管理员账号和密码")
            return
        def ok(result):
            data = result.get("data") or {}
            if not data.get("isAdmin") or not data.get("token"):
                self.message.setText("此账号没有管理权限")
                return
            self.token, self.username = data["token"], username
            self.message.setText("已登录管理系统")
            self.refresh()
        self.submit(lambda c: request(c, "POST", "/api/auth/login", {"username": username, "password": secret}), ok, "正在验证管理员账号…")

    def switch(self, mode):
        self.submit(lambda c: request(c, "POST", ROOT + "/local/mode", {"mode": mode}),
                    lambda _: self.done("已切换到" + ENDPOINTS[mode]))

    def pair(self):
        if self.relay.get("paired") and not confirm_action(
                self, "重新配对", "重新生成将使现有本地执行端的密钥失效，继续？", "重新配对"):
            return
        def paired(result):
            key = result.get("key")
            if not key:
                self.message.setText("服务器未返回连接密钥")
                return
            self.pairKeyReady.emit(key)
            self.done("连接密钥已填入本地连接页")
        self.submit(lambda c: request(c, "POST", ROOT + "/local/pair", {}), paired)

    def done(self, message):
        self.message.setText(message)
        self.refresh()

    def browser_action(self, mode, suffix, body, progress, fallback):
        self.submit(lambda c: for_current(c, mode, suffix, body),
                    lambda data: self.done(data.get("message") or fallback), progress)

    def air_login(self):
        mode = self.relay.get("mode")
        cfg = self.browser.get("autoLogin") or {}
        dialog, form = self.form(f"{ENDPOINTS[mode]}登录厦航")
        form.addRow(label("登录会暂停执行中和排队的厦航任务。完成后可在「采集任务」继续。"))
        if cfg.get("configured"):
            form.addRow(label("已保存账号 " + str(cfg.get("accountHint") or "•••") + "，留空可直接使用。"))
        account, password = QLineEdit(), password_box()
        form.addRow("厦航会员账号", account)
        form.addRow("会员密码", password)
        consent = QCheckBox("同意官网会员手册和隐私通知，授权保存并使用新账号")
        form.addRow(consent)
        if not self.accept_form(dialog, form):
            return
        user, secret = account.text().strip(), password.text()
        if user or secret:
            if not (user and secret and consent.isChecked()):
                self.message.setText("使用新账号时，请填写完整账号密码并确认授权")
                return
            body = dict(account=user, password=secret, consent=True, enabled=bool(cfg.get("enabled")))
        elif not cfg.get("configured"):
            self.message.setText("当前采集端尚未保存会员账号，请填写账号和密码")
            return
        else:
            body = {}
        self.browser_action(mode, "login", body, "正在处理厦航登录…", "请刷新登录状态")

    def sms_login(self):
        sms = self.browser.get("sms") or {}
        challenge, mode = sms.get("challengeId"), self.relay.get("mode")
        if not challenge or not sms.get("waiting") or self.dialog:
            return
        dialog, form = self.form(f"{ENDPOINTS[mode]}短信验证")
        code = password_box()
        code.setMaxLength(8)
        code.setValidator(QRegularExpressionValidator(QRegularExpression("[0-9]{4,8}"), code))
        form.addRow(label("厦航已发送短信，请输入绑定手机收到的验证码。"))
        form.addRow("验证码", code)
        if not self.accept_form(dialog, form):
            return
        if not code.hasAcceptableInput():
            self.message.setText("验证码须为 4–8 位数字，可点击“填写短信验证码”重试")
            return
        self.browser_action(mode, "login/sms", {"challengeId": challenge, "code": code.text()},
                            "正在验证短信…", "请刷新登录状态")

    def maintenance(self, value):
        self.browser_action(self.relay.get("mode"), "mode", {"maintenance": value},
                            "正在切换浏览器状态…", "已进入登录维护" if value else "已交还采集")

    def open_remote(self):
        QDesktopServices.openUrl(QUrl(f"http://127.0.0.1:{self.remote_port}/vnc.html"))
        self.message.setText(f"远程桌面使用本机端口 {self.remote_port}。采集助手顶部可建立 SSH 连接。")
