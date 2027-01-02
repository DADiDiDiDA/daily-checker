# -*- coding: utf-8 -*-
"""执行窗口：独立小窗，显示队列 / 槽位进度 / 待执行计划 / 调度日志。

v1.10.24 紧凑化重做（与队列执行页同一视觉语言）：
- 顶栏一行：标题 + 状态摘要 + 「显示已完成」开关 + 停止；
- 运行槽位：单任务单槽 / 双任务左右分屏，卡片高度收紧（名称/状态 + 时间/说明 + 路径）；
- 待执行计划列表（实时）：序号 + 类型 + 名称 + 说明，运行中新增/到刷新点的任务
  会立刻出现在这里（QueueRunner 热加入事件 kind="plan" 整体刷新）；
- 已完成 / 失败列表（「显示已完成」开关，默认取 settings.show_completed）；
- 调度日志（只记调度与生命周期，不采集任务 stdout/stderr）；
- 运行中关窗 → 确认后 stop_requested；窗口生命周期由 app.py 控制。
"""

from __future__ import annotations

import re
import time

from PySide6.QtCore import Qt, QRectF, QTimer, Signal
from PySide6.QtGui import QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QScrollArea,
                               QSizePolicy, QVBoxLayout, QWidget)

from theme import THEME, card_color, qc, rgba, scoped, tint
from pages import retint_subtree
from widgets import Card, ElideLabel, ToggleSwitch

from queue_page import _ConfirmDialog, _btn, _label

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
_STATUS_KEY = {"done": "success", "failed": "danger", "timeout": "danger",
               "running": "accent", "pending": "text_muted", "skipped": "text_muted"}

# 运行态说明「运行中（第 N 次尝试）」：与右上状态胶囊 / 尝试次数重复，展示时剔除
_RE_RUN_DETAIL = re.compile(r"运行中（第\s*\d+\s*次尝试）")



def _kind_badge(text: str, kind: str) -> QLabel:
    """紧凑类型徽标（前台/后台/单独运行），高度 18。"""
    lbl = QLabel(text)
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(10)
    lbl.setFont(f)
    lbl.setFixedHeight(18)
    lbl.setAlignment(Qt.AlignCenter)
    p = THEME.p
    if kind == qe.SCHED_FG:
        bg, fg = rgba(p.accent, 0.16), p.accent
    elif kind == qe.SCHED_SOLO:
        bg, fg = rgba(p.warning, 0.18), p.warning
    elif kind == qe.SCHED_BG:
        bg, fg = rgba(p.tag_bg, 0.16), p.tag_bg
    else:
        bg, fg = rgba(p.text, 0.08), p.text_dim
    scoped(lbl, f"background:{bg};color:{fg};border-radius:6px;padding:0 6px;")
    return lbl


class _EntryStatusBadge(QLabel):
    """任务状态徽标（按状态着色）。"""

    def __init__(self, text: str, status: str, parent=None):
        super().__init__(text, parent)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(10)
        f.setWeight(QFont.DemiBold)
        self.setFont(f)
        self.setFixedHeight(20)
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
        scoped(self, f"background:{bg};color:{color};border-radius:7px;padding:0 7px;")


class SlotCard(Card):
    """一个运行槽位：任务名 / 类型 / 状态 / 已运行时长 / 尝试次数 / 说明 / 路径。"""

    def __init__(self, entry: dict, parent=None):
        super().__init__(parent, padding=0)
        self.entry = entry
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        body = QVBoxLayout()
        body.setContentsMargins(14, 10, 14, 10)
        body.setSpacing(5)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.addLayout(body)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        self.name_lbl = ElideLabel(str(entry.get("name") or "未命名任务"))
        fn = QFont("Microsoft YaHei UI")
        fn.setPixelSize(13)
        fn.setWeight(QFont.DemiBold)
        self.name_lbl.setFont(fn)
        self.name_lbl.setToolTip(str(entry.get("name") or ""))
        self.name_lbl.setProperty("_fg_key", "text")
        tint(self.name_lbl, THEME.p.text)
        row1.addWidget(self.name_lbl, 1)
        kind = entry.get("kind") or qe.SCHED_FG
        row1.addWidget(_kind_badge(KIND_TEXT.get(kind, kind), kind))
        self.attempt_lbl = _label("", 10, "text_muted")
        row1.addWidget(self.attempt_lbl)
        st = entry.get("status") or "running"
        self.status_badge = _EntryStatusBadge(STATUS_TEXT.get(st, st), st)
        row1.addWidget(self.status_badge)
        body.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.time_lbl = _label("已运行 00:00", 11, "text_dim")
        row2.addWidget(self.time_lbl)
        self.detail_lbl = ElideLabel("")
        fd = QFont("Microsoft YaHei UI")
        fd.setPixelSize(11)
        self.detail_lbl.setFont(fd)
        self.detail_lbl.setProperty("_fg_key", "text_muted")
        tint(self.detail_lbl, THEME.p.text_muted)
        row2.addWidget(self.detail_lbl, 1)
        body.addLayout(row2)

        path = entry.get("path") or ""
        cmd_txt = path + ((" " + entry.get("args")) if entry.get("args") else "")
        self.path_lbl = ElideLabel(cmd_txt)
        f = QFont("Consolas")
        f.setPixelSize(10)
        self.path_lbl.setFont(f)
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
        detail = str(entry.get("detail") or "")
        # 第二行去掉重复的「运行中（第 N 次尝试）」：右上已有状态胶囊 + 尝试次数
        detail = _RE_RUN_DETAIL.sub("", detail).strip("；; ·\u3000 ")  # noqa: B005
        self.detail_lbl.setText(detail)
        self.detail_lbl.setToolTip(detail)

    def paintEvent(self, e) -> None:
        """运行槽位卡：左边条按运行状态着色（运行蓝 / 完成绿 / 失败红）。"""
        p = THEME.p
        st = str((self.entry or {}).get("status") or "running")
        bar_col = (p.success if st == "done" else
                   p.danger if st in ("failed", "timeout") else
                   p.text_muted if st in ("pending", "skipped") else p.accent)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        rad = self.radius()
        path = QPainterPath()
        path.addRoundedRect(rect, rad, rad)
        painter.fillPath(path, card_color(p, hover=False))
        painter.setPen(QPen(qc(bar_col, 0.38), 1))
        painter.drawPath(path)
        bar = QRectF(1.5, 10.0, 3.0, max(4.0, rect.height() - 20.0))
        bp = QPainterPath()
        bp.addRoundedRect(bar, 1.5, 1.5)
        painter.fillPath(bp, qc(bar_col, 0.90))
        painter.end()


class _PlanRow(QFrame):
    """待执行 / 已完成列表里的紧凑行：序号 + 类型 + 名称 + 说明 + 状态/用时。"""

    def __init__(self, index: int, kind: str, name: str, detail: str = "",
                 status_text: str = "", status_key: str = "text_muted",
                 time_txt: str = "", parent=None):
        super().__init__(parent)
        self.setFixedHeight(26)
        p = THEME.p
        scoped(self, f"background:{rgba(p.text, 0.045)};border-radius:7px;")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 0, 8, 0)
        lay.setSpacing(6)

        num = QLabel("%02d" % (index + 1))
        nf = QFont("Consolas")
        nf.setPixelSize(10)
        num.setFont(nf)
        num.setFixedWidth(20)
        num.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        num.setProperty("_fg_key", "text_muted")
        tint(num, p.text_muted)
        lay.addWidget(num)

        kk = kind or qe.SCHED_FG
        lay.addWidget(_kind_badge(KIND_TEXT.get(kk, kk), kk))

        self.name_lbl = ElideLabel(name or "未命名任务")
        fn = QFont("Microsoft YaHei UI")
        fn.setPixelSize(12)
        self.name_lbl.setFont(fn)
        self.name_lbl.setProperty("_fg_key", "text")
        tint(self.name_lbl, p.text)
        self.name_lbl.setToolTip(name or "")
        self.name_lbl.setMinimumWidth(110)
        lay.addWidget(self.name_lbl, 3)

        self.detail_lbl = ElideLabel(detail or "")
        fd = QFont("Microsoft YaHei UI")
        fd.setPixelSize(10)
        self.detail_lbl.setFont(fd)
        self.detail_lbl.setProperty("_fg_key", "text_muted")
        tint(self.detail_lbl, p.text_muted)
        self.detail_lbl.setToolTip(detail or "")
        lay.addWidget(self.detail_lbl, 4)

        if time_txt:
            tl = _label(time_txt, 10, "text_muted")
            tl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            lay.addWidget(tl)
        self.status_lbl = _label(status_text or "", 10, status_key)
        self.status_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.status_lbl.setMinimumWidth(42)
        lay.addWidget(self.status_lbl)


class QueueExecWindow(QWidget):
    """队列执行窗口（独立顶层小窗，非模态）。"""

    stop_requested = Signal()
    closed = Signal()

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent, Qt.Window)
        self.cfg = cfg
        self.setWindowTitle("%s · 队列执行" % core.APP_NAME)
        self.setMinimumSize(660, 430)
        self.resize(860, 560)
        self._running = False
        self._entries: list = []
        self._run_id = ""
        self._trigger = ""
        self._run_status = ""
        self._slot_cards: dict = {}
        # v1.10.25：无立即可执行任务、但当天还有刷新点未到时的原地等待状态
        self._waiting = False
        self._wait_items: list = []
        self._wait_until = 0.0
        self._wait_label = ""
        self._wait_ph = None
        self._show_completed = bool(
            qe.queue_cfg(cfg)["settings"].get("show_completed", False))
        # v1.10.35：待执行行的「N 秒后重跑」倒计时逐秒刷新（行对象 + 对应条目）
        self._pend_rows: list = []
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
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # 顶栏：强调色条 + 标题 + 状态胶囊 + 显示已完成 + 停止（紧凑一行）
        head = QHBoxLayout()
        head.setSpacing(10)
        self._head_bar = QFrame()
        self._head_bar.setFixedSize(4, 18)
        head.addWidget(self._head_bar)
        self.title_lbl = _label("队列执行", 15, "text", bold=True)
        head.addWidget(self.title_lbl)
        self.status_lbl = _label("", 11, "text_dim")
        self.status_lbl.setObjectName("queueStatusPill")
        head.addWidget(self.status_lbl, 1)
        head.addWidget(_label("显示已完成", 10, "text_muted"))
        self.sw_show = ToggleSwitch(self._show_completed)
        self.sw_show.toggled.connect(self._on_show_completed)
        head.addWidget(self.sw_show)
        self.btn_stop = _btn("■ 停止", danger=True)
        self.btn_stop.setFixedHeight(28)
        self.btn_stop.setMinimumWidth(78)
        self.btn_stop.clicked.connect(self.stop_requested.emit)
        self.btn_stop.setVisible(False)
        head.addWidget(self.btn_stop)
        root.addLayout(head)
        self._hsep = QFrame()
        self._hsep.setFixedHeight(1)
        root.addWidget(self._hsep)

        # 运行槽位（单任务单槽 / 双任务左右分屏）——视觉主体
        self.slots_wrap = QWidget()
        self.slots_wrap.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.slots_lay = QHBoxLayout(self.slots_wrap)
        self.slots_lay.setContentsMargins(0, 0, 0, 0)
        self.slots_lay.setSpacing(8)
        root.addWidget(self.slots_wrap)

        # 待执行计划（面板分组：实时刷新）
        self.pend_panel = QFrame()
        pp_lay = QVBoxLayout(self.pend_panel)
        pp_lay.setContentsMargins(12, 9, 12, 10)
        pp_lay.setSpacing(6)
        self.pending_lbl = _label("", 11, "text_dim", bold=True)
        self.pending_lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        pp_lay.addWidget(self.pending_lbl)
        self._pend_scroll, self._pend_holder, self._pend_lay = self._make_list(86)
        pp_lay.addWidget(self._pend_scroll)
        self.pend_panel.setVisible(False)
        root.addWidget(self.pend_panel)

        # 已完成 / 失败列表（默认隐藏）
        self.done_panel = QFrame()
        dp_lay = QVBoxLayout(self.done_panel)
        dp_lay.setContentsMargins(12, 9, 12, 10)
        dp_lay.setSpacing(6)
        dp_lay.addWidget(_label("已完成 / 失败", 11, "text_dim", bold=True))
        self.done_holder = QWidget()
        self.done_lay = QVBoxLayout(self.done_holder)
        self.done_lay.setContentsMargins(0, 0, 0, 0)
        self.done_lay.setSpacing(3)
        self.done_scroll = QScrollArea()
        self.done_scroll.setWidgetResizable(True)
        self.done_scroll.setFrameShape(QFrame.NoFrame)
        self.done_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.done_scroll.setWidget(self.done_holder)
        self.done_scroll.setFixedHeight(86)
        self.done_scroll.setVisible(False)
        dp_lay.addWidget(self.done_scroll)
        self.done_panel.setVisible(False)
        root.addWidget(self.done_panel)

        # 调度日志（凹陷面板，与上方卡片区分层次）
        self.log_panel = QFrame()
        lp_lay = QVBoxLayout(self.log_panel)
        lp_lay.setContentsMargins(14, 10, 14, 12)
        lp_lay.setSpacing(7)
        lh = QHBoxLayout()
        lh.setSpacing(6)
        dot = QLabel("●")
        fdot = QFont("Microsoft YaHei UI")
        fdot.setPixelSize(8)
        dot.setFont(fdot)
        dot.setProperty("_fg_key", "accent")
        tint(dot, THEME.p.accent)
        lh.addWidget(dot)
        self.log_caption = _label("调度日志", 10, "text_dim", bold=True)
        self.log_caption.setToolTip("记录调度与生命周期事件；失败 / 超时 / 被停止的任务"
                                    "会保留最后 20 行输出（成功任务不采集）")
        lh.addWidget(self.log_caption)
        lh.addWidget(_label("仅调度与生命周期 · 失败任务保留输出末尾 20 行",
                            10, "text_muted"), 1)
        lp_lay.addLayout(lh)
        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(500)
        f = QFont("Consolas")
        f.setPixelSize(11)
        self.log_box.setFont(f)
        self.log_box.setStyleSheet("QPlainTextEdit{background:transparent;border:none;"
                                   "padding:0px;}")
        lp_lay.addWidget(self.log_box, 1)
        root.addWidget(self.log_panel, 1)
        self._style_hierarchy()

    def _style_hierarchy(self) -> None:
        """主题/层级样式：顶栏条、状态胶囊、分区面板（v1.10.36）。"""
        p = THEME.p
        scoped(self, f"background:{p.bg};color:{p.text};")
        scoped(self._head_bar, f"background:{p.accent};border-radius:2px;")
        scoped(self._hsep, f"background:{rgba(p.border, 0.12)};")
        self.status_lbl.setStyleSheet(
            f"QLabel{{background:{rgba(p.text, 0.055)};border-radius:9px;"
            f"padding:2px 9px;color:{p.text_dim};}}")
        panel_decl = (f"background:{rgba(p.text, 0.028)};"
                      f"border:1px solid {rgba(p.border, 0.09)};border-radius:10px;")
        for w in (self.pend_panel, self.done_panel):
            scoped(w, panel_decl)
        scoped(self.log_panel,
               f"background:{rgba(p.text, 0.045)};"
               f"border:1px solid {rgba(p.border, 0.10)};border-radius:10px;")
        self.log_box.setStyleSheet(
            f"QPlainTextEdit{{background:transparent;border:none;padding:0px;"
            f"color:{p.text_dim};}}")

    def _make_list(self, height: int):
        holder = QWidget()
        lay = QVBoxLayout(holder)
        lay.setContentsMargins(0, 0, 2, 0)
        lay.setSpacing(3)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sc.setWidget(holder)
        sc.setFixedHeight(height)
        sc.setVisible(False)
        return sc, holder, lay

    # ---------- 对外 ----------
    def begin_run(self, entries, run_id: str = "", trigger: str = "") -> None:
        """开始一轮新的执行：清空日志、重建槽位。"""
        self._entries = [dict(e) for e in (entries or [])]
        self._run_id = run_id or ""
        self._trigger = trigger or ""
        self._run_status = "running"
        self._running = True
        self._waiting = False
        self._wait_items = []
        self._wait_until = 0.0
        self._wait_label = ""
        self._wait_ph = None
        self.log_box.clear()
        self._rebuild()
        self._update_summary_status()

    # ---------- 等待刷新点（v1.10.25） ----------
    @staticmethod
    def _fmt_countdown(sec) -> str:
        sec = max(0, int(sec))
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        return "%02d:%02d:%02d" % (h, m, s) if h else "%02d:%02d" % (m, s)

    def _wait_deadline_text(self) -> str:
        if not self._wait_until:
            return "—"
        return time.strftime("%H:%M", time.localtime(self._wait_until))

    def _wait_remaining_text(self) -> str:
        if not self._wait_until:
            return "00:00"
        return self._fmt_countdown(self._wait_until - time.time())

    def _wait_placeholder_text(self) -> str:
        n = len(self._wait_items)
        tail = (" · " + self._wait_label) if self._wait_label else ""
        return ("等待刷新点 %s · 剩余 %s · %d 项任务到点后自动执行%s"
                % (self._wait_deadline_text(), self._wait_remaining_text(), n, tail))

    def begin_wait(self, waits: list, label: str = "") -> None:
        """进入等待刷新点状态：不执行任务，到最近刷新点后由主窗口重新评估。"""
        self._entries = []
        self._run_id = ""
        self._trigger = ""
        self._run_status = "waiting"
        self._running = True
        self._waiting = True
        self._wait_items = [dict(w) for w in (waits or []) if isinstance(w, dict)]
        self._wait_until = min(
            [float(w.get("next_ts") or 0) for w in self._wait_items] or [0.0])
        self._wait_label = label or ""
        self.log_box.clear()
        self._rebuild()
        self._update_summary_status()

    def update_wait(self, waits: list, label: str | None = None) -> None:
        """等待期间任务/刷新点变化：刷新等待列表与最近到点时间。"""
        self._wait_items = [dict(w) for w in (waits or []) if isinstance(w, dict)]
        self._wait_until = min(
            [float(w.get("next_ts") or 0) for w in self._wait_items] or [0.0])
        if label is not None:
            self._wait_label = label
        self._waiting = bool(self._wait_items)
        self._running = self._waiting
        self._rebuild()
        self._update_summary_status()

    def end_wait(self, text: str = "") -> None:
        """退出等待状态（取消等待 / 到点后没有可执行任务）。"""
        self._waiting = False
        self._wait_items = []
        self._wait_until = 0.0
        self._wait_label = ""
        self._running = False
        self._run_status = "stopped"
        self._rebuild()
        if text:
            self.status_lbl.setText(text)
        else:
            self._update_summary_status()

    def apply_event(self, ev: dict) -> None:
        kind = ev.get("kind")
        if kind == "run_start":
            self.begin_run(ev.get("entries") or [], ev.get("run_id") or "",
                           ev.get("trigger") or "")
        elif kind == "log":
            self.append_log(ev.get("line") or "")
        elif kind == "plan":
            # 运行中加入任务（v1.10.24）：整份执行列表更新
            ents = ev.get("entries") or []
            if ents:
                self._entries = [dict(e) for e in ents]
                self._rebuild()
                self._update_summary_status()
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
            self._waiting = False
            self._wait_items = []
            self._wait_until = 0.0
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

    def _line_html(self, line: str) -> str:
        """调度日志轻着色：失败 / 超时红、完成绿、运行蓝，其余正文原样。"""
        import html as _html
        p = THEME.p
        esc = _html.escape(line)
        low = esc.lower()
        if any(w in low for w in ("失败", "超时", "error", "failed", "timeout")):
            col, bold = p.danger, "600;"
        elif "完成" in esc or "done" in low or "成功" in esc:
            col, bold = p.success, "400;"
        elif "启动" in esc or "运行" in esc or "开始" in esc:
            col, bold = p.accent, "400;"
        else:
            return esc
        return "<span style='color:%s;font-weight:%s'>%s</span>" % (col, bold, esc)

    def append_log(self, line: str) -> None:
        if not line:
            return
        self.log_box.appendHtml(self._line_html(str(line)))
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def load_last_run(self) -> None:
        """打开窗口时回看上次执行结果（持久化在 queue_state.json 的 last_run）。"""
        st = qe.load_queue_state()
        lr = st.get("last_run")
        self._entries = []
        self._running = False
        self._run_status = ""
        self._waiting = False
        self._wait_items = []
        self._wait_until = 0.0
        self._wait_label = ""
        self._wait_ph = None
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
        self._style_hierarchy()
        retint_subtree(self)
        p = THEME.p
        self.btn_stop.setStyleSheet(
            f"QPushButton{{background:{rgba(p.danger,0.14)};color:{p.danger};border:none;"
            f"border-radius:7px;padding:0 11px;}}"
            f"QPushButton:hover{{background:{rgba(p.danger,0.24)};color:#FFFFFF;}}")
        self.sw_show.update()
        self._rebuild()
        self._update_summary_status()

    # ---------- 内部刷新 ----------
    @staticmethod
    def _clear(lay) -> None:
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                # 先隐藏再销毁：deleteLater 要等事件循环才真正删除，期间旧占位标签
                # 仍按旧几何可见，会叠在新卡片中间露出半个字
                w.hide()
                w.deleteLater()

    def _rebuild(self) -> None:
        self._rebuild_slots()
        self._rebuild_pending()
        self._rebuild_done()
        self.btn_stop.setVisible(self._running)
        self.btn_stop.setEnabled(self._running)

    def _rebuild_slots(self) -> None:
        self._clear(self.slots_lay)
        self._slot_cards = {}
        self._wait_ph = None
        if self._waiting:
            self._wait_ph = _label(self._wait_placeholder_text(), 12, "text_dim",
                                   wrap=True)
            self._wait_ph.setAlignment(Qt.AlignCenter)
            self.slots_lay.addWidget(self._wait_ph, 1)
            return
        running = [e for e in self._entries if e.get("status") == "running"]
        for e in running[:2]:
            card = SlotCard(e)
            self._slot_cards[e.get("item_id") or ""] = card
            self.slots_lay.addWidget(card, 1)
        if not running:
            if not self._entries:
                ph = _label("没有可执行任务" if not self._running else "等待开始…",
                            12, "text_muted")
            elif self._running:
                ph = _label("等待启动下一个任务…", 12, "text_muted")
            else:
                n_done = sum(1 for e in self._entries if e.get("status") == "done")
                n_bad = sum(1 for e in self._entries
                            if e.get("status") in ("failed", "timeout"))
                ph = _label("队列已结束：完成 %d，失败/超时 %d，共 %d 项"
                            % (n_done, n_bad, len(self._entries)), 12, "text_dim")
            self.slots_lay.addWidget(ph, 1, Qt.AlignCenter)

    def _rebuild_pending(self) -> None:
        self._clear(self._pend_lay)
        self._pend_rows = []
        pending = [(i, e) for i, e in enumerate(self._entries)
                   if e.get("status") == "pending"]
        if not pending and self._waiting and self._wait_items:
            self.pending_lbl.setText("等待刷新点（%d）" % len(self._wait_items))
            self.pending_lbl.setVisible(True)
            self._pend_scroll.setVisible(True)
            self.pend_panel.setVisible(True)
            for i, w in enumerate(self._wait_items):
                rt = str(w.get("refresh_time") or "")
                self._pend_lay.addWidget(_PlanRow(
                    i, w.get("kind") or qe.SCHED_FG,
                    str(w.get("name") or "未命名任务"),
                    ("刷新点 %s · 到点后自动执行" % rt) if rt else "到点后自动执行",
                    "等待刷新", "text_muted"))
            self._pend_lay.addStretch(1)
            return
        self.pending_lbl.setText("待执行（%d）" % len(pending) if pending else "")
        self.pending_lbl.setVisible(bool(pending))
        self._pend_scroll.setVisible(bool(pending))
        self.pend_panel.setVisible(bool(pending))
        if not pending:
            return
        now = time.time()
        for i, e in pending:
            kind = e.get("kind") or qe.SCHED_FG
            try:
                ra = float(e.get("retry_after") or 0)
            except (TypeError, ValueError):
                ra = 0.0
            if ra and ra > now:
                status_txt = "重跑等待"
                left = int(ra - now)
                detail = ("%s 秒后重跑" % left) + (
                    (" · " + str(e.get("detail") or "")) if e.get("detail") else "")
            else:
                status_txt = "等待中"
                detail = str(e.get("detail") or "")
                if e.get("extra_retry") and detail:
                    detail = "补跑一次 · " + detail
            row_w = _PlanRow(
                i, kind, str(e.get("name") or "未命名任务"), detail,
                status_txt, "text_muted")
            self._pend_lay.addWidget(row_w)
            if ra and ra > now:
                self._pend_rows.append((e, self._pend_lay.itemAt(
                    self._pend_lay.count() - 1)))
        self._pend_lay.addStretch(1)

    def _rebuild_done(self) -> None:
        self._clear(self.done_lay)
        finished = [(i, e) for i, e in enumerate(self._entries)
                    if e.get("status") in ("done", "failed", "timeout", "skipped")]
        show = bool(self._show_completed) and bool(finished)
        self.done_scroll.setVisible(show)
        self.done_panel.setVisible(show)
        if not show:
            return
        for i, e in finished:
            st = str(e.get("status") or "pending")
            el = int(e.get("elapsed_sec") or 0)
            try:
                att = int(e.get("attempt") or 0)
            except (TypeError, ValueError):
                att = 0
            detail = str(e.get("detail") or "")
            if att > 1:
                detail = (("尝试 %d 次 · " % att) + detail) if detail else ("尝试 %d 次" % att)
            row = _PlanRow(
                i, e.get("kind") or qe.SCHED_FG, str(e.get("name") or "未命名任务"),
                detail, STATUS_TEXT.get(st, st), _STATUS_KEY.get(st, "text_muted"),
                time_txt="用时 %02d:%02d" % (el // 60, el % 60))
            tail = str(e.get("output_tail") or "")
            if tail:
                row.detail_lbl.setToolTip(detail + "\n\n输出末尾：\n" + tail)
            self.done_lay.addWidget(row)
        self.done_lay.addStretch(1)

    def _update_summary_status(self, done: bool = False) -> None:
        if self._waiting:
            self.status_lbl.setText(
                "等待刷新点 %s · 剩余 %s · 待执行 %d 项"
                % (self._wait_deadline_text(), self._wait_remaining_text(),
                   len(self._wait_items)))
            return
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
        if self._waiting:
            if self._wait_ph is not None:
                self._wait_ph.setText(self._wait_placeholder_text())
            self._update_summary_status()
            return
        self._tick_pending()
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

    def _tick_pending(self) -> None:
        """待执行行的重跑倒计时逐秒刷新；到点后重建一次（v1.10.35）。

        任务状态翻转本身由 entry 事件即时重建（当前任务一结束，下一项立刻
        从待执行进入槽位）；这里只负责等待中数字不走。"""
        if not self._pend_rows:
            return
        now = time.time()
        expired = False
        for e, item in self._pend_rows:
            row = item.widget() if item is not None else None
            if row is None:
                expired = True
                continue
            try:
                ra = float(e.get("retry_after") or 0)
            except (TypeError, ValueError):
                ra = 0.0
            if ra and ra > now:
                left = int(ra - now)
                d = ("%s 秒后重跑" % left) + (
                    (" · " + str(e.get("detail") or "")) if e.get("detail") else "")
                row.detail_lbl.setText(d)
                row.detail_lbl.setToolTip(d)
            else:
                expired = True
        if expired:
            self._rebuild_pending()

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
        if self._waiting:
            dlg = _ConfirmDialog(
                self, "队列正在等待刷新点",
                "关闭执行窗口将取消等待，刷新点到点后不会自动执行队列。确定关闭并取消等待？")
            if not dlg.exec():
                e.ignore()
                return
            self.stop_requested.emit()
        elif self._running:
            dlg = _ConfirmDialog(
                self, "队列正在运行",
                "关闭执行窗口将停止正在运行的任务（未执行的任务记为失败，不自动重跑）。确定关闭并停止？")
            if not dlg.exec():
                e.ignore()
                return
            self.stop_requested.emit()
        self.closed.emit()
        super().closeEvent(e)
