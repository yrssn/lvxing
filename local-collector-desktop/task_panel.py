"""Operate existing Xiamen tasks using the desktop administrator session."""
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QComboBox, QFormLayout, QHBoxLayout, QSpinBox, QVBoxLayout, QWidget

from management import ROOT, label, make_button, request


STATUS = {"idle": "空闲", "queued": "排队中", "running": "采集中", "stopping": "正在停止",
          "success": "完成", "blocked": "已暂停", "cancelled": "已停止",
          "interrupted": "已中断", "failed": "失败"}


def task_snapshot(client, selected):
    tasks = request(client, "GET", ROOT + "/tasks")["data"]
    selected = next((row for row in tasks if row["id"] == selected), tasks[0] if tasks else None)
    logs = []
    if selected:
        logs = request(client, "GET", f"{ROOT}/tasks/{selected['id']}/logs?page=1")["data"]
    return tasks, selected, logs[0] if logs else None


class TaskPanel(QWidget):
    def __init__(self, management):
        super().__init__()
        self.management = management
        self.tasks = {}
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.selector = QComboBox()
        self.selector.setMinimumContentsLength(18)
        form.addRow("任务", self.selector)
        self.state = label()
        form.addRow("任务状态", self.state)
        self.progress = label()
        form.addRow("最近一次执行", self.progress)
        layout.addLayout(form)
        buttons = QHBoxLayout()
        self.run = make_button("执行 / 续跑", lambda: self.action("run"), buttons)
        self.stop = make_button("停止任务", lambda: self.action("stop"), buttons)
        self.retry = make_button("设置失败重试", self.configure_retry, buttons)
        self.reload = make_button("刷新", self.refresh, buttons)
        layout.addLayout(buttons)
        self.notice = label()
        layout.addWidget(self.notice)
        layout.addStretch()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.refresh)
        self.selector.currentIndexChanged.connect(self.selection_changed)
        self.management.stateChanged.connect(self.sync)
        self.sync()

    def sync(self):
        if not self.management.token:
            self.selector.clear()
            self.tasks.clear()
            self.state.setText("请先在「登录与远程管理」登录")
            self.progress.clear()
            self.notice.clear()
        ready = bool(self.management.token) and not self.management.pending
        row = self.tasks.get(self.selector.currentData(), {})
        status = row.get("status")
        self.selector.setEnabled(ready and bool(self.tasks))
        self.reload.setEnabled(ready)
        self.run.setEnabled(ready and bool(status) and status not in ("queued", "running", "stopping"))
        self.stop.setEnabled(ready and (status in ("queued", "running") or bool(row.get("retryLogId"))))
        self.stop.setText("取消重试" if row.get("retryLogId") else "停止任务")
        self.retry.setEnabled(ready and ("failureRetryMinutes" in row or "failureRetryHours" in row))

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start(0)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def selection_changed(self):
        self.progress.clear()
        self.notice.clear()
        row = self.tasks.get(self.selector.currentData(), {})
        self.state.setText(STATUS.get(row.get("status"), row.get("status", "")))
        self.sync()
        if self.isVisible() and self.management.token:
            self.timer.start(0)

    def refresh(self):
        if not self.isVisible() or not self.management.token:
            return
        # Browser status polling shares the same authenticated dispatcher.
        if self.management.pending or self.selector.view().isVisible():
            self.timer.start(350)
            return
        selected = self.selector.currentData()
        self.management.submit(lambda c: task_snapshot(c, selected), self.loaded, on_error=self.failed)

    def loaded(self, result):
        rows, selected, log = result
        options = [(row["id"], row["name"]) for row in rows]
        current = [(self.selector.itemData(i), self.selector.itemText(i)) for i in range(self.selector.count())]
        self.tasks = {row["id"]: row for row in rows}
        if options != current:
            self.selector.blockSignals(True)
            self.selector.clear()
            for task_id, name in options:
                self.selector.addItem(name, task_id)
            if selected:
                self.selector.setCurrentIndex(self.selector.findData(selected["id"]))
            self.selector.blockSignals(False)
        status = selected["status"] if selected else ""
        self.state.setText(STATUS.get(status, status) if selected else "暂无任务")
        if selected and selected.get("retryLogId"):
            self.state.setText("等待重试　" + selected["nextRunAt"].replace("T", " "))
        if log:
            self.progress.setText(
                f"{STATUS.get(log['status'], log['status'])}　{log['completed']}/{log['total']}　"
                f"{log['offerCount']} 条优惠\n{log.get('message') or ''}".strip())
        else:
            self.progress.setText("暂无执行记录" if selected else "")
        self.sync()
        if self.isVisible():
            self.timer.start(5000)

    def failed(self, message):
        self.notice.setText(message)
        if self.isVisible() and self.management.token:
            self.timer.start(5000)

    def configure_retry(self):
        self.timer.stop()
        task_id = self.selector.currentData()
        row = self.tasks.get(task_id, {})
        dialog, form = self.management.form("失败后重试")
        unit = "minutes" if "failureRetryMinutes" in row else "hours"
        wait = QSpinBox()
        wait.setRange(0, 43200 if unit == "minutes" else 720)
        wait.setValue(row.get("failureRetryMinutes", row.get("failureRetryHours", 2)))
        label_text = "分钟" if unit == "minutes" else "小时"
        form.addRow(f"重试间隔（{label_text}，0 关闭）", wait)
        if self.management.accept_form(dialog, form):
            delay = wait.value()
            self.management.submit(lambda c: request(c, "PUT", f"{ROOT}/tasks/{task_id}/failure-retry", {unit: delay}),
                                   lambda result: self.refresh(), on_error=self.failed)
        else:
            self.timer.start(5000)

    def action(self, action):
        selected = self.selector.currentData()
        if not selected or not self.management.token or self.management.pending:
            return
        self.timer.stop()
        def done(result):
            self.notice.setText(result.get("message") or "操作已提交")
            self.refresh()
        self.management.submit(lambda c: request(c, "POST", f"{ROOT}/tasks/{selected}/{action}"),
                               done, on_error=self.failed)
