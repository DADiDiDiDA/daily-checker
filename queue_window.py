# -*- coding: utf-8 -*-
"""执行窗口：独立小窗，显示队列 / 槽位进度 / 调度日志。

- 单任务单槽，双任务左右分屏两个槽位；
- 进度 = 状态 + 已运行时长 + 调度日志（不采集任务 stdout/stderr）；
- 「显示已完成」开关（默认取 settings.show_completed，切换即写回配置）；
- 运行中关窗 → 确认后发出 stop_requested 并关闭；
- 窗口生命周期（创建 / --quit-after 自动关闭）由 app.py 控制。
"""

from __future__ import annotations

import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QScrollArea,
                               QSizePolicy, QVBoxLayout, QWidget)

from theme import THEME, icon_font_family, rgba, scoped, tint
from pages import retint_subtree
from widgets import Card, ElideLabel, ToggleSwitch

from queue_page import _ConfirmDialog, _TagBadge, _btn, _label

import core
import queue_engine as qe

STATUS_TEXT = {
    "pending": "等待执行",
    "running": "运行中",
    "done": "已完成",
    "failed": "失败",
    "timeout": "超时",
    "skipped": "已跳过",
}
KIND_TEXT = {qe.SCHED_FG: "前台", qe.SCHED_BG: "后台", qe.SCHED_SOLO: "单独运行"}
RUN_STATUS_TEXT = {"done": "全部完成", "failed": "有失败", "stopped": "已停止",
                   "running": "运行中", "": "—"}


class _EntryStatusBadge(QLabel):
    """任务状态徽标（按状态着色）。"""

    def __init__(self, text: str, status: str, parent=None):
        super().__init__(text, parent)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(11)
        f.setWeight(QFont.DemiBold)
        self.setFont(f)
        self.setFixedHeight(22)
        self.setAlignment(Qt.AlignCenter)
        self.set_status(text, status)

    def set_status(self, text: str, status: str) -> None:
        self.setText(text)
        p = THEME.p
        if status == "done":
            color, bg = p.success, rgba(p.success, 0.16)
        elif status in ("failed", "timeout"):
            color, bg = p.danger, rgba(p.danger, 0.16)
        elif status == "running":
            color, bg = p.accent, rgba(p.accent, 0.16)
        else:
            color, bg = p.text_muted, rgba(p.text, 0.07)
        scoped(self, f"background:{bg};color:{color};border-radius:8px;padding:0 8px;")


class SlotCard(Card):
    """一个运行槽位：任务名 / 前后台 / 状态 / 已运行时长 / 尝试次数 / 说明。"""

    def __init__(self, entry: dict, parent=None):
        super().__init__(parent, padding=0)
        self.entry = entry
        # 高度贴合内容（约 140px）：卡片不再纵向撑满整个窗口、中间空白一大块；
        # 多出来的高度留给下方调度日志
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.setMinimumHeight(140)
        body = QVBoxLayout()
        body.setContentsMargins(12, 10, 12, 10)
        body.setSpacing(8)
        self.lay.addLayout(body)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.name_lbl = ElideLabel(entry.get("name") or "未命名任务")
        fn = QFont("Microsoft YaHei UI")
        fn.setPixelSize(14)
        fn.setWeight(QFont.DemiBold)
        self.name_lbl.setFont(fn)
        self.name_lbl.setText(entry.get("name") or "未命名任务")
        self.name_lbl.setToolTip(entry.get("name") or "")
        self.name_lbl.setProperty("_fg_key", "text")
        tint(self.name_lbl, THEME.p.text)
        top.addWidget(self.name_lbl, 1)
        kind = entry.get("kind") or qe.SCHED_FG
        top.addWidget(_TagBadge(KIND_TEXT.get(kind, kind),
                                qe.KIND_SPECIAL if kind == qe.SCHED_FG
                                else (qe.KIND_EXCLUSIVE if kind == qe.SCHED_SOLO
                                      else qe.KIND_NORMAL)))
        top.addStretch(1)
        st = entry.get("status") or "running"
        self.status_badge = _EntryStatusBadge(STATUS_TEXT.get(st, st), st)
        top.addWidget(self.status_badge)
        body.addLayout(top)

        info = QHBoxLayout()
        info.setSpacing(10)
        self.time_lbl = _label("已运行 00:00", 12, "text_dim")
        info.addWidget(self.time_lbl)
        self.attempt_lbl = _label("", 11, "text_muted")
        info.addWidget(self.attempt_lbl)
        info.addStretch(1)
        body.addLayout(info)

        self.detail_lbl = _label("", 11, "text_muted", wrap=True)
        body.addWidget(self.detail_lbl)
        body.addStretch(1)

        path = entry.get("path") or ""
        cmd_txt = path + ((" " + entry.get("args")) if entry.get("args") else "")
        self.path_lbl = ElideLabel(cmd_txt)
        f = QFont("Consolas")
        f.setPixelSize(11)
        self.path_lbl.setFont(f)
        self.path_lbl.setText(cmd_txt)
        self.path_lbl.setToolTip(cmd_txt)
        self.path_lbl.setProperty("_fg_key", "text_dim")
        tint(self.path_lbl, THEME.p.text_dim)
        body.addWidget(self.path_lbl)
        self.update_entry(entry, 0)

    def update_entry(self, entry: dict, elapsed_sec: int = 0) -> None:
        self.entry = entry
        st = entry.get("status") or "pending"
        self.status_badge.set_status(STATUS_TEXT.get(st, st), st)
        att = int(entry.get("attempt") or 0)
        self.attempt_lbl.setText(("第 %d 次尝试" % att) if att else "")
        el = max(0, int(elapsed_sec or entry.get("elapsed_sec") or 0))
        prefix = "已运行" if st == "running" else "用时"
        self.time_lbl.setText("%s %02d:%02d" % (prefix, el // 60, el % 60))
        self.detail_lbl.setText(str(entry.get("detail") or ""))


class QueueExecWindow(QWidget):
    """队列执行窗口（独立顶层小窗，非模态）。"""

    stop_requested = Signal()
    closed = Signal()

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent, Qt.Window)
        self.cfg = cfg
        self.setWindowTitle("%s · 队列执行" % core.APP_NAME)
        self.setMinimumSize(680, 460)
        self.resize(900, 620)
        self._running = False
        self._entries: list = []
        self._run_id = ""
        self._trigger = ""
        self._run_status = ""
        self._slot_cards: dict = {}
        self._show_completed = bool(
            qe.queue_cfg(cfg)["settings"].get("show_completed", False))
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(1000)
        self.load_last_run()

    # ---------- 结构 ----------
    def _build_ui(self) -> None:
        self.setAttribute(Qt.WA_StyledBackground, True)
        scoped(self, f"background:{THEME.p.bg};color:{THEME.p.text};")
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 12)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(10)
        self.title_lbl = _label("队列执行", 15, "text", bold=True)
        head.addWidget(self.title_lbl)
        self.status_lbl = _label("", 12, "text_muted")
        head.addWidget(self.status_lbl)
        head.addStretch(1)
        head.addWidget(_label("显示已完成", 11, "text_muted"))
        self.sw_show = ToggleSwitch(self._show_completed)
        self.sw_show.toggled.connect(self._on_show_completed)
        head.addWidget(self.sw_show)
        self.btn_stop = _btn("■ 停止", danger=True)
        self.btn_stop.clicked.connect(self.stop_requested.emit)
        self.btn_stop.setVisible(False)
        head.addWidget(self.btn_stop)
        root.addLayout(head)

        # 槽位区（单任务单槽 / 双任务左右分屏）
        self.slots_wrap = QWidget()
        self.slots_wrap.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.slots_lay = QHBoxLayout(self.slots_wrap)
        self.slots_lay.setContentsMargins(0, 0, 0, 0)
        self.slots_lay.setSpacing(10)
        root.addWidget(self.slots_wrap)

        self.pending_lbl = _label("", 11, "text_muted", wrap=True)
        # WrapLabel 默认垂直 Minimum 会被布局拉高、把文字晾在中间并留下大段空白；
        # 固定高度后多余空间全部留给下方日志框
        self.pending_lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        root.addWidget(self.pending_lbl)

        # 已完成 / 失败列表（默认隐藏）
        self.done_holder = QWidget()
        self.done_lay = QVBoxLayout(self.done_holder)
        self.done_lay.setContentsMargins(0, 0, 0, 0)
        self.done_lay.setSpacing(4)
        self.done_scroll = QScrollArea()
        self.done_scroll.setWidgetResizable(True)
        self.done_scroll.setFrameShape(QFrame.NoFrame)
        self.done_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.done_scroll.setWidget(self.done_holder)
        self.done_scroll.setMaximumHeight(160)
        self.done_scroll.setVisible(False)
        root.addWidget(self.done_scroll)

        root.addWidget(_label("调度日志（不采集任务 stdout/stderr）", 11, "text_muted"))
        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(500)
        self.log_box.setFixedHeight(150)
        f = QFont("Consolas")
        f.setPixelSize(11)
        self.log_box.setFont(f)
        p = THEME.p
        self.log_box.setStyleSheet(
            f"QPlainTextEdit{{background:{rgba(p.text,0.05)};border:none;"
            f"border-radius:10px;color:{p.text_dim};padding:8px;}}")
        root.addWidget(self.log_box, 1)

    # ---------- 对外 ----------
    def begin_run(self, entries, run_id: str = "", trigger: str = "") -> None:
        """开始一轮新的执行：清空日志、重建槽位。"""
        self._entries = [dict(e) for e in (entries or [])]
        self._run_id = run_id or ""
        self._trigger = trigger or ""
        self._run_status = "running"
        self._running = True
        self.log_box.clear()
        self._rebuild()
        self._update_summary_status()

    def apply_event(self, ev: dict) -> None:
        kind = ev.get("kind")
        if kind == "run_start":
            self.begin_run(ev.get("entries") or [], ev.get("run_id") or "",
                           ev.get("trigger") or "")
        elif kind == "log":
            self.append_log(ev.get("line") or "")
        elif kind == "entry":
            e = ev.get("entry") or {}
            iid = e.get("item_id")
            for i, old in enumerate(self._entries):
                if old.get("item_id") == iid:
                    self._entries[i] = dict(e)
                    break
            else:
                self._entries.append(dict(e))
            self._rebuild()
            self._update_summary_status()
        elif kind == "run_done":
            self._running = False
            self._run_status = ev.get("status") or ""
            lr = ev.get("last_run") or {}
            if lr.get("entries"):
                self._entries = [dict(e) for e in lr.get("entries")]
            self._rebuild()
            self._update_summary_status(done=True)

    def set_running(self, running: bool) -> None:
        self._running = bool(running)
        self.btn_stop.setVisible(self._running)
        self.btn_stop.setEnabled(self._running)

    def set_status(self, text: str) -> None:
        self.status_lbl.setText(text)

    def append_log(self, line: str) -> None:
        if not line:
            return
        self.log_box.appendPlainText(line)
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def load_last_run(self) -> None:
        """打开窗口时回看上次执行结果（持久化在 queue_state.json 的 last_run）。"""
        st = qe.load_queue_state()
        lr = st.get("last_run")
        self._entries = []
        self._running = False
        self._run_status = ""
        if isinstance(lr, dict):
            self._entries = []
            for e in (lr.get("entries") or []):
                d = dict(e)
                # 上次进程崩溃/断电导致停在 running/pending：按中断收尾展示，
                # 不能继续显示「运行中」并让计时无限增长
                if d.get("status") == "running":
                    d["status"] = "failed"
                    d["detail"] = "上次运行中断（进程未正常结束）"
                elif d.get("status") == "pending" and not d.get("detail"):
                    d["status"] = "failed"
                    d["detail"] = "未执行（上次运行中断）"
                self._entries.append(d)
            self._run_id = lr.get("run_id") or ""
            self._trigger = lr.get("trigger") or ""
            self._run_status = lr.get("status") or ""
            if self._run_status == "running":
                self._run_status = "failed"
            self.status_lbl.setText(
                "上次执行（%s）· %s" % (lr.get("started_at") or "—",
                                       RUN_STATUS_TEXT.get(self._run_status, self._run_status)))
        else:
            self.status_lbl.setText("尚未执行过队列")
        self._rebuild()
        self._load_log_tail()

    def refresh_theme(self) -> None:
        scoped(self, f"background:{THEME.p.bg};color:{THEME.p.text};")
        retint_subtree(self)
        p = THEME.p
        self.btn_stop.setStyleSheet(
            f"QPushButton{{background:{rgba(p.danger,0.14)};color:{p.danger};border:none;"
            f"border-radius:8px;padding:0 14px;}}"
            f"QPushButton:hover{{background:{rgba(p.danger,0.24)};color:#FFFFFF;}}")
        self.sw_show.update()
        self.log_box.setStyleSheet(
            f"QPlainTextEdit{{background:{rgba(p.text,0.05)};border:none;"
            f"border-radius:10px;color:{p.text_dim};padding:8px;}}")
        self._rebuild()
        self._update_summary_status()

    # ---------- 内部刷新 ----------
    def _clear(self, lay) -> None:
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                # 先隐藏再销毁：deleteLater 要等事件循环才真正删除，期间旧占位标签
                # 仍按旧几何可见，会叠在新卡片中间露出半个字
                w.hide()
                w.deleteLater()

    def _rebuild(self) -> None:
        self._clear(self.slots_lay)
        self._slot_cards = {}
        running = [e for e in self._entries if e.get("status") == "running"]
        for e in running[:2]:
            card = SlotCard(e)
            self._slot_cards[e.get("item_id") or ""] = card
            self.slots_lay.addWidget(card, 1)
        if not running:
            if not self._entries:
                ph = _label("没有可执行任务" if not self._running else "等待开始…",
                            13, "text_muted")
            elif self._running:
                ph = _label("等待启动下一个任务…", 13, "text_muted")
            else:
                n_done = sum(1 for e in self._entries if e.get("status") == "done")
                n_bad = sum(1 for e in self._entries
                            if e.get("status") in ("failed", "timeout"))
                ph = _label("队列已结束：完成 %d，失败/超时 %d，共 %d 项"
                            % (n_done, n_bad, len(self._entries)), 13, "text_dim")
            self.slots_lay.addWidget(ph, 1, Qt.AlignCenter)

        pend = [e.get("name") or "?" for e in self._entries if e.get("status") == "pending"]
        self.pending_lbl.setText(
            ("等待中（%d）：%s" % (len(pend), "、".join(pend))) if pend else "")
        self.pending_lbl.setVisible(bool(pend))

        self._rebuild_done()
        self.btn_stop.setVisible(self._running)
        self.btn_stop.setEnabled(self._running)

    def _rebuild_done(self) -> None:
        self._clear(self.done_lay)
        finished = [e for e in self._entries
                    if e.get("status") in ("done", "failed", "timeout", "skipped")]
        show = bool(self._show_completed) and bool(finished)
        self.done_scroll.setVisible(show)
        if not show:
            return
        for e in finished:
            st = e.get("status") or "pending"
            row = QWidget()
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 4, 8, 4)
            rl.setSpacing(8)
            rl.addWidget(_EntryStatusBadge(STATUS_TEXT.get(st, st), st))
            rl.addWidget(_label(e.get("name") or "未命名任务", 12, "text"))
            kind = e.get("kind") or qe.SCHED_FG
            rl.addWidget(_label(KIND_TEXT.get(kind, kind), 10, "text_muted"))
            el = int(e.get("elapsed_sec") or 0)
            rl.addWidget(_label("用时 %02d:%02d" % (el // 60, el % 60), 11, "text_muted"))
            rl.addWidget(_label(str(e.get("detail") or ""), 11, "text_muted"), 1)
            self.done_lay.addWidget(row)
        self.done_lay.addStretch(1)

    def _update_summary_status(self, done: bool = False) -> None:
        n = len(self._entries)
        n_done = sum(1 for e in self._entries if e.get("status") == "done")
        n_bad = sum(1 for e in self._entries
                    if e.get("status") in ("failed", "timeout"))
        n_run = sum(1 for e in self._entries if e.get("status") == "running")
        if self._running and not done:
            self.status_lbl.setText(
                "运行中 · 共 %d 项 · 运行 %d · 完成 %d · 失败 %d"
                % (n, n_run, n_done, n_bad))
            return
        state = RUN_STATUS_TEXT.get(self._run_status, self._run_status or "—")
        self.status_lbl.setText("%s · 共 %d 项 · 完成 %d · 失败/超时 %d"
                                % (state, n, n_done, n_bad))

    def _tick(self) -> None:
        if not self._slot_cards:
            return
        now = time.time()
        for e in self._entries:
            if e.get("status") != "running":
                continue
            card = self._slot_cards.get(e.get("item_id") or "")
            if card is None:
                continue
            started = qe.parse_time(e.get("started_at"))
            elapsed = int(now - started) if started else int(e.get("elapsed_sec") or 0)
            card.update_entry(e, max(0, elapsed))

    def _on_show_completed(self, on: bool) -> None:
        self._show_completed = bool(on)
        s = qe.queue_cfg(self.cfg)["settings"]
        if bool(s.get("show_completed")) != self._show_completed:
            s["show_completed"] = self._show_completed
            try:
                core.save_config(self.cfg)
            except Exception:
                pass
        self._rebuild_done()

    def _load_log_tail(self) -> None:
        """打开窗口时载入当天调度日志末尾，便于回看上次执行。"""
        p = qe.log.today_file()
        try:
            import os
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-120:]
                self.log_box.setPlainText("".join(lines).rstrip())
                sb = self.log_box.verticalScrollBar()
                sb.setValue(sb.maximum())
        except OSError:
            pass

    # ---------- 关窗 ----------
    def closeEvent(self, e) -> None:
        if self._running:
            dlg = _ConfirmDialog(
                self, "队列正在运行",
                "关闭执行窗口将停止正在运行的任务（未执行的任务记为失败，不自动重跑）。确定关闭并停止？")
            if not dlg.exec():
                e.ignore()
                return
            self.stop_requested.emit()
        self.closed.emit()
        super().closeEvent(e)
