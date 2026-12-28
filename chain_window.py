# -*- coding: utf-8 -*-
"""链执行窗口：独立小窗，显示脚本链运行细节（v1.10.10；v1.10.24 紧凑化重做）。

- 顶栏一行：标题（链名）+ 状态摘要（运行中/第几步/用时）+ 停止；
- 步骤状态列表：每步一行（序号 + 状态徽标 + 名称 + 说明 + 计时），
  当前步骤整行强调底色，实时随事件刷新；
- 调度日志尾部（automation_logs 当天日志的实时 sink）；
- 「停止」按钮 → stop_requested 信号（app.py 转 stop_automation）；
- 窗口非模态；运行中关窗不停止链（只提示断点仍在）。
"""

from __future__ import annotations

import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPlainTextEdit,
                               QScrollArea, QVBoxLayout, QWidget)

from theme import THEME, rgba, scoped, tint
from pages import retint_subtree
from widgets import ElideLabel

from queue_page import _btn, _label
from automation_page import _Badge

import automation
import core

STEP_STATUS_TEXT = {
    "pending": "等待",
    "running": "运行中",
    "done": "已完成",
    "failed": "失败",
    "timeout": "超时·已继续",
    "skipped": "已跳过",
}

STEP_STATUS_KEY = {
    "pending": "text_muted",
    "running": "accent",
    "done": "success",
    "failed": "danger",
    "timeout": "warning",
    "skipped": "text_muted",
}

CHAIN_STATUS_TEXT = {
    "running": "运行中",
    "done": "完成",
    "failed": "有失败",
    "cancelled": "已停止",
    "": "—",
}


class _StepRow(QFrame):
    """执行窗口里的一个步骤行：序号 + 状态徽标 + 名称 + 说明（实时刷新）。"""

    def __init__(self, index: int, name: str, parent=None):
        super().__init__(parent)
        self.index = index
        self._status = "pending"
        self._t0 = 0.0            # running 起始墙钟（计时用）
        self._acc = 0             # 离开 running 时的已用秒（detail 里通常已有用时）
        self.setFixedHeight(28)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 0, 8, 0)
        lay.setSpacing(6)

        num = QLabel("%02d" % (index + 1))
        nf = QFont("Consolas")
        nf.setPixelSize(10)
        num.setFont(nf)
        num.setAlignment(Qt.AlignCenter)
        num.setFixedSize(22, 20)
        self._num = num
        lay.addWidget(num)

        self.badge = _Badge(STEP_STATUS_TEXT["pending"], "text_muted")
        lay.addWidget(self.badge)

        self.name_lbl = ElideLabel(name or "（未命名步骤）")
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(12)
        self.name_lbl.setFont(f)
        self.name_lbl.setToolTip(name or "")
        self.name_lbl.setMinimumWidth(120)
        self.name_lbl.setProperty("_fg_key", "text")
        lay.addWidget(self.name_lbl, 3)

        self.detail_lbl = ElideLabel("")
        df = QFont("Microsoft YaHei UI")
        df.setPixelSize(10)
        self.detail_lbl.setFont(df)
        self.detail_lbl.setProperty("_fg_key", "text_dim")
        tint(self.detail_lbl, THEME.p.text_dim)
        lay.addWidget(self.detail_lbl, 4)

        self.time_lbl = _label("", 10, "text_muted")
        self.time_lbl.setFixedWidth(52)
        self.time_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.time_lbl)

        self._apply_status()

    # ---- 状态刷新 ----
    def set_status(self, status: str, detail: str) -> None:
        prev = self._status
        self._status = status or "pending"
        if status == "running" and prev != "running":
            self._t0 = time.time()
        elif status != "running" and prev == "running":
            self._acc = max(self._acc, int(time.time() - self._t0))
        if status == "running":
            self.detail_lbl.setText("正在运行…")
            self.detail_lbl.setToolTip("")
        else:
            self.detail_lbl.setText(str(detail or ""))
            self.detail_lbl.setToolTip(str(detail or ""))
        self._apply_status()

    def _apply_status(self) -> None:
        key = STEP_STATUS_KEY.get(self._status, "text_muted")
        self.badge.setText(STEP_STATUS_TEXT.get(self._status, self._status))
        self.badge.setColorKey(key)
        p = THEME.p
        running = self._status == "running"
        # 整行底色：运行中强调、完成淡绿、失败淡红、其余透明
        if running:
            bg = rgba(p.accent, 0.10)
        elif self._status == "done":
            bg = rgba(p.success, 0.05)
        elif self._status in ("failed", "timeout"):
            bg = rgba(p.danger, 0.07)
        else:
            bg = "transparent"
        scoped(self, f"background:{bg};border-radius:7px;")
        scoped(self._num, "background:%s;color:%s;border-radius:6px;"
               % (rgba(p.accent if running else p.text, 0.14 if running else 0.08),
                  p.accent if running else p.text_muted))
        self.name_lbl.setProperty("_fg_key", "text" if running else "text_dim")
        tint(self.name_lbl, p.text if running else p.text_dim)
        f = self.name_lbl.font()
        f.setWeight(QFont.DemiBold if running else QFont.Normal)
        self.name_lbl.setFont(f)

    def tick(self) -> None:
        """running 行每秒刷新计时。"""
        if self._status != "running" or not self._t0:
            return
        el = max(0, int(time.time() - self._t0))
        self.time_lbl.setText("%02d:%02d" % (el // 60, el % 60))


class ChainExecWindow(QWidget):
    """链执行窗口（独立顶层小窗，非模态）。"""

    stop_requested = Signal()

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent, Qt.Window)
        self.cfg = cfg
        self.setWindowTitle("%s · 链执行" % core.APP_NAME)
        self.setMinimumSize(600, 420)
        self.resize(720, 580)
        self._chain_name = ""
        self._rows: list[_StepRow] = []
        self._running = False
        self._run_status = ""
        self._t0 = 0.0
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(1000)

    # ---------- 结构 ----------
    def _build_ui(self) -> None:
        self.setAttribute(Qt.WA_StyledBackground, True)
        scoped(self, f"background:{THEME.p.bg};color:{THEME.p.text};")
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.title_lbl = _label("链执行", 14, "text", bold=True)
        head.addWidget(self.title_lbl)
        self.status_lbl = _label("尚未运行", 11, "text_muted")
        head.addWidget(self.status_lbl, 1)
        self.btn_stop = _btn("■ 停止", danger=True)
        self.btn_stop.setFixedHeight(28)
        self.btn_stop.clicked.connect(self.stop_requested.emit)
        self.btn_stop.setVisible(False)
        head.addWidget(self.btn_stop)
        root.addLayout(head)

        # 步骤列表（软底色圆角面板 + 滚动）
        self._steps_panel = QFrame()
        p = THEME.p
        scoped(self._steps_panel, f"background:{rgba(p.text, 0.035)};"
                                  f"border:1px solid {rgba(p.border, 0.10)};"
                                  f"border-radius:9px;")
        panel_lay = QVBoxLayout(self._steps_panel)
        panel_lay.setContentsMargins(6, 6, 6, 6)
        panel_lay.setSpacing(0)
        self.steps_holder = QWidget()
        self.steps_lay = QVBoxLayout(self.steps_holder)
        self.steps_lay.setContentsMargins(0, 0, 2, 0)
        self.steps_lay.setSpacing(3)
        self.steps_scroll = QScrollArea()
        self.steps_scroll.setWidgetResizable(True)
        self.steps_scroll.setFrameShape(QFrame.NoFrame)
        self.steps_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.steps_scroll.setWidget(self.steps_holder)
        panel_lay.addWidget(self.steps_scroll)
        root.addWidget(self._steps_panel, 1)

        self.ph_lbl = _label("运行脚本链后，这里会实时显示每一步的状态与日志。",
                             12, "text_muted", wrap=True)
        self.ph_lbl.setAlignment(Qt.AlignCenter)
        root.addWidget(self.ph_lbl, 1)
        self._steps_panel.setVisible(False)

        root.addWidget(_label("运行日志（automation_logs 实时写入）", 10, "text_muted"))
        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(400)
        self.log_box.setFixedHeight(150)
        f = QFont("Consolas")
        f.setPixelSize(11)
        self.log_box.setFont(f)
        self.log_box.setStyleSheet(
            f"QPlainTextEdit{{background:{rgba(p.text,0.05)};border:none;"
            f"border-radius:8px;color:{p.text_dim};padding:7px;}}")
        root.addWidget(self.log_box)

    # ---------- 对外 ----------
    def begin_run(self, chain: dict, mode_hint: str = "") -> None:
        """开始一轮链执行：按步骤列表重建行。"""
        self._chain_name = str((chain or {}).get("name") or "未命名链")
        steps = [automation.ScriptStep.from_dict(d)
                 for d in (chain or {}).get("steps", [])]
        self.setWindowTitle("%s · 链执行 · %s" % (core.APP_NAME, self._chain_name))
        self.title_lbl.setText("链执行 · %s" % self._chain_name)
        self._clear_steps()
        for i, s in enumerate(steps):
            row = _StepRow(i, s.name or ("等待" if s.is_wait()
                                         else s.path or "（未命名）"))
            self.steps_lay.addWidget(row)
            self._rows.append(row)
        self.steps_lay.addStretch(1)
        has = bool(steps)
        self.ph_lbl.setVisible(not has)
        self._steps_panel.setVisible(has)
        self._running = True
        self._run_status = "running"
        self._t0 = time.time()
        self.btn_stop.setVisible(True)
        tail = ("（%s）" % mode_hint) if mode_hint else ""
        self.status_lbl.setText("运行中%s · 共 %d 步" % (tail, len(steps)))
        self.log_box.clear()

    def apply_event(self, ev: dict) -> None:
        kind = ev.get("kind")
        if kind == "log":
            self.append_log(ev.get("line") or "")
        elif kind == "step":
            i = int(ev.get("index", 0) or 0)
            if 0 <= i < len(self._rows):
                self._rows[i].set_status(str(ev.get("status") or "pending"),
                                         str(ev.get("detail") or ""))
            if ev.get("status") == "running":
                done = sum(1 for r in self._rows if r._status == "done")
                self.status_lbl.setText(
                    "运行中 · 第 %d/%d 步 · 已完成 %d"
                    % (i + 1, len(self._rows), done))
        elif kind == "pre_action":
            if ev.get("status") == "waiting":
                self.status_lbl.setText("启动前等待：%s" % (ev.get("detail") or ""))
        elif kind == "chain":
            st = str(ev.get("status") or "")
            if st and st != "running":
                self._run_status = st
                self._running = False
                self.btn_stop.setVisible(False)
                el = max(0, int(time.time() - self._t0)) if self._t0 else 0
                self.status_lbl.setText(
                    "%s · 用时 %02d:%02d" % (CHAIN_STATUS_TEXT.get(st, st),
                                             el // 60, el % 60))

    def append_log(self, line: str) -> None:
        if not line:
            return
        self.log_box.appendPlainText(line)
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def set_running(self, running: bool) -> None:
        self._running = bool(running)
        self.btn_stop.setVisible(self._running)
        if not running and self._run_status == "running":
            self._run_status = ""
            self.status_lbl.setText("已结束")

    # ---------- 内部 ----------
    def _clear_steps(self) -> None:
        while self.steps_lay.count():
            item = self.steps_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._rows = []

    def _tick(self) -> None:
        if not self._running:
            return
        for r in self._rows:
            r.tick()

    def refresh_theme(self) -> None:
        scoped(self, f"background:{THEME.p.bg};color:{THEME.p.text};")
        retint_subtree(self)
        p = THEME.p
        scoped(self._steps_panel, f"background:{rgba(p.text, 0.035)};"
                                  f"border:1px solid {rgba(p.border, 0.10)};"
                                  f"border-radius:9px;")
        self.btn_stop.setStyleSheet(
            f"QPushButton{{background:{rgba(p.danger,0.14)};color:{p.danger};border:none;"
            f"border-radius:7px;padding:0 11px;}}"
            f"QPushButton:hover{{background:{rgba(p.danger,0.24)};color:#FFFFFF;}}")
        self.log_box.setStyleSheet(
            f"QPlainTextEdit{{background:{rgba(p.text,0.05)};border:none;"
            f"border-radius:8px;color:{p.text_dim};padding:7px;}}")
        for r in self._rows:
            r._apply_status()

    def closeEvent(self, e) -> None:
        # 链在后台继续跑（断点持久化），关窗只收起界面，不打断运行
        self.set_running(self._running)
        super().closeEvent(e)
