# -*- coding: utf-8 -*-
"""运行日志独立页（v1.10.7 从自动化页拆分；v1.10.52 重做并联通队列日志）。

左侧按来源（自动化日志 auto-*.log / 队列日志 queue-*.log）与日期列出历史文件，
右侧大日志区显示选中文件；两个来源的当日日志都通过信号实时追加（写入方在
工作线程，信号自动排队到 GUI 线程）。队列开跑时主窗口会切到「队列日志」
跟随执行。支持关键字过滤与仅看错误。
"""

from __future__ import annotations

import os
import re
import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QHBoxLayout, QListWidget,
                               QListWidgetItem, QPlainTextEdit, QVBoxLayout,
                               QWidget)

from theme import THEME, rgba
from widgets import SegmentedControl, ToggleSwitch

import automation
import queue_engine as qe
import core
from automation_page import (_Badge, _SectionCard, _btn, _label, _line_edit,
                             _restyle_auto_ui, _restyle_log_box)

_SOURCE_AUTO = "auto"
_SOURCE_QUEUE = "queue"
_LOG_RES = {
    _SOURCE_AUTO: re.compile(r"^auto-\d{4}-\d{2}-\d{2}\.log$"),
    _SOURCE_QUEUE: re.compile(r"^queue-\d{4}-\d{2}-\d{2}\.log$"),
}
_ERROR_WORDS = ("error", "warn", "失败", "错误", "超时", "异常", "中断",
                "cancelled", "failed", "timeout", "停止")
_MAX_LINES = 4000


class AutomationLogPage(QWidget):
    """运行日志：自动化 / 队列双来源，历史文件列表 + 实时追加 + 搜索 / 仅看错误。"""

    file_selected = Signal(str)
    # 写入线程 emit、页面自动排队到 GUI 线程的实时行（按来源分路）
    automation_line = Signal(str)
    queue_line = Signal(str)

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._source = _SOURCE_QUEUE      # v1.10.52：队列执行是主场景，默认看队列日志
        # 每个来源各自一份状态：切换来源不丢实时行
        self._state: dict[str, dict] = {
            _SOURCE_AUTO: self._fresh_state(),
            _SOURCE_QUEUE: self._fresh_state(),
        }
        self._query = ""
        self._error_only = False
        self._empty_hint = False
        self.automation_line.connect(lambda ln: self._on_live_line(_SOURCE_AUTO, ln))
        self.queue_line.connect(lambda ln: self._on_live_line(_SOURCE_QUEUE, ln))
        self._build_ui()
        self.reload_files()

    # ---------- 状态辅助 ----------
    @staticmethod
    def _fresh_state() -> dict:
        return {"current_file": "", "raw": [], "today": [], "cleared_upto": 0}

    def _st(self) -> dict:
        return self._state[self._source]

    @staticmethod
    def _log_obj(source: str):
        return automation.log if source == _SOURCE_AUTO else qe.log

    def _today_file(self, source: str | None = None) -> str:
        return self._log_obj(source or self._source).today_file()

    # ---------- UI ----------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 12, 0, 0)
        root.setSpacing(12)

        # 页面大标题已是「运行日志」，页首不再重复同名标题；「打开日志目录」
        # 降为次级（与「刷新」同组，本页无主操作）
        head = QHBoxLayout()
        head.setSpacing(10)
        self.head_lbl = _label(
            "队列执行与自动化检查的运行、完成、失败与调度记录实时写入日志；"
            "队列开跑时自动切到「队列日志」跟随。", 11, "text_muted", wrap=True)
        head.addWidget(self.head_lbl, 1)
        self.btn_refresh = _btn("刷新", ghost=True)
        self.btn_refresh.clicked.connect(self.reload_files)
        head.addWidget(self.btn_refresh)
        self.btn_open_dir = _btn("打开日志目录", ghost=True)
        self.btn_open_dir.setToolTip("在资源管理器中打开当前来源的日志文件夹")
        self.btn_open_dir.clicked.connect(self._open_log_dir)
        head.addWidget(self.btn_open_dir)
        root.addLayout(head)

        body = QHBoxLayout()
        body.setSpacing(12)
        body.setContentsMargins(0, 0, 0, 0)

        # 左：来源切换 + 历史文件列表
        left = _SectionCard("历史文件", "folder", pad=12)
        left.setFixedWidth(232)
        self.file_count = _Badge("0 个", "text_dim")
        left.head_row.addWidget(self.file_count)
        self.seg_source = SegmentedControl(
            [(_SOURCE_QUEUE, "队列日志"), (_SOURCE_AUTO, "自动化日志")],
            self._source, left)
        self.seg_source.changed.connect(self._on_source_changed)
        left.lay.addWidget(self.seg_source)
        self.file_list = QListWidget()
        self.file_list.setSelectionMode(QListWidget.SingleSelection)
        # 左列表禁止横向滚动条：日期标签统一窄宽度，完整文件名进 tooltip
        self.file_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.file_list.setTextElideMode(Qt.ElideMiddle)
        self.file_list.setWordWrap(False)
        self.file_list.setProperty("_auto_ui", "file_list")
        self.file_list.currentItemChanged.connect(self._on_file_picked)
        self._restyle_file_list()
        left.lay.addWidget(self.file_list, 1)
        body.addWidget(left)

        # 右：日志内容与过滤
        right = _SectionCard("日志内容", "log", pad=12)
        self.file_badge = _Badge("", "accent")
        right.head_row.addWidget(self.file_badge)
        self.lines_badge = _Badge("0 行", "text_dim")
        right.head_row.addWidget(self.lines_badge)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self.ed_search = _line_edit("搜索日志内容（不区分大小写）…")
        self.ed_search.textChanged.connect(self._on_filter)
        filter_row.addWidget(self.ed_search, 1)
        self.btn_clear = _btn("清空视图", ghost=True, height=32)
        self.btn_clear.clicked.connect(self._clear_display)
        self.btn_clear.setToolTip("仅清空当前显示，不删除日志文件")
        filter_row.addWidget(self.btn_clear)
        self.sw_error = ToggleSwitch(False)
        self.sw_error.setToolTip("只看包含错误 / 失败 / 超时 / 警告的行")
        self.sw_error.toggled.connect(self._on_error_toggle)
        filter_row.addWidget(_label("仅看错误", 11, "text_muted"))
        filter_row.addWidget(self.sw_error)
        right.lay.addLayout(filter_row)

        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(_MAX_LINES + 200)
        self.log_box.setProperty("_auto_ui", "log_box")
        _restyle_log_box(self.log_box)
        f = QFont("Consolas")
        f.setPixelSize(12)
        self.log_box.setFont(f)
        right.lay.addWidget(self.log_box, 1)
        body.addWidget(right, 1)
        root.addLayout(body, 1)

    def _restyle_file_list(self) -> None:
        p = THEME.p
        self.file_list.setStyleSheet(
            f"QListWidget{{background:{rgba(p.text, 0.04)};"
            f"border:1px solid {rgba(p.border, 0.12)};border-radius:10px;padding:4px;}}"
            f"QListWidget::item{{color:{p.text_dim};border-radius:7px;padding:8px 10px;}}"
            f"QListWidget::item:hover{{background:{rgba(p.text, 0.06)};}}"
            f"QListWidget::item:selected{{background:{rgba(p.accent, 0.14)};"
            f"color:{p.text};}}")

    # ---------- 数据 / 刷新 ----------
    def reload_files(self) -> None:
        """扫描当前来源的日志目录，重建左侧日期列表；默认选中当天日志。"""
        d = self._log_obj(self._source).log_dir()
        rx = _LOG_RES[self._source]
        files = []
        try:
            for n in os.listdir(d):
                if rx.match(n or ""):
                    full = os.path.join(d, n)
                    if os.path.isfile(full):
                        files.append(full)
        except OSError:
            pass
        files.sort(reverse=True)
        self.file_count.setText("%d 个" % len(files))
        prev = self._st()["current_file"]
        self.file_list.blockSignals(True)
        self.file_list.clear()
        today = time.strftime("%Y-%m-%d")
        for full in files:
            day = os.path.basename(full)[6:-4]
            try:
                size = os.path.getsize(full)
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    n_lines = sum(1 for _ in f)
            except OSError:
                size, n_lines = 0, 0
            label = "%s%s   ·   %d 行" % (day, "（今天）" if day == today else "", n_lines)
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, full)
            item.setToolTip("%s\n%d 字节" % (full, size))
            self.file_list.addItem(item)
        self.file_list.blockSignals(False)
        # 刷新默认聚焦当天日志；历史文件仍可随时点选查看（点选不触发 reload_files）
        today_file = self._today_file()
        if today_file in files:
            target = today_file
        else:
            target = prev if prev in files else (files[0] if files else "")
        if target:
            for i in range(self.file_list.count()):
                if self.file_list.item(i).data(Qt.UserRole) == target:
                    self.file_list.setCurrentRow(i)
                    break
        else:
            self._st()["current_file"] = ""
            self._empty_hint = True
            self.file_badge.setText("")
            self.lines_badge.setText("0 行")
            src_name = "队列" if self._source == _SOURCE_QUEUE else "自动化"
            self.log_box.setPlainText(
                "还没有%s日志。执行队列任务或日常检查后，日志会自动写入此处。" % src_name)

    def _on_source_changed(self, key: str) -> None:
        if key not in (_SOURCE_AUTO, _SOURCE_QUEUE) or key == self._source:
            return
        self._source = key
        self._empty_hint = False
        self.reload_files()

    def follow_queue(self) -> None:
        """队列开跑时主窗口调用：切到队列日志并聚焦当天文件（v1.10.52）。"""
        if self._source != _SOURCE_QUEUE:
            self._source = _SOURCE_QUEUE
            for k, b in zip(self.seg_source.keys, self.seg_source.buttons, strict=True):
                b.setChecked(k == _SOURCE_QUEUE)
            self.seg_source.restyle()
            self.reload_files()
            return
        # 已在队列来源：确保选中的是当天文件（用户翻历史时轻推回今天）
        if self._st()["current_file"] != self._today_file():
            self.reload_files()

    def _on_file_picked(self, item: QListWidgetItem | None, _prev=None) -> None:
        if item is None:
            return
        path = str(item.data(Qt.UserRole) or "")
        self._load_file(path)

    def _load_file(self, path: str) -> None:
        st = self._st()
        st["current_file"] = path
        self._empty_hint = False
        st["cleared_upto"] = 0
        self.file_badge.setText(os.path.basename(path) if path else "")
        lines: list[str] = []
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-_MAX_LINES:]
            except OSError:
                lines = []
        raw = [ln.rstrip("\r\n") for ln in lines]
        if path == self._today_file():
            # v1.10.52：切换来源 / 刷新时，把实时缓冲里尚未落盘的行并回显示，
            # 避免「切走再切回来，刚发生的实时行消失」。
            have = set(raw)
            merged = list(raw)
            for ln in st["today"]:
                if ln not in have:
                    merged.append(ln)
                    have.add(ln)
            raw = merged[-_MAX_LINES:]
            st["today"] = list(raw)
        st["raw"] = raw
        self._redraw()
        self.file_selected.emit(path)

    def load_tail(self) -> None:
        """启动时把当天日志尾部载入（避免中断后看不到上次进度）。"""
        for src in (_SOURCE_QUEUE, _SOURCE_AUTO):
            path = self._today_file(src)
            st = self._state[src]
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        lines = f.readlines()[-500:]
                    st["today"] = [ln.rstrip("\r\n") for ln in lines]
                except OSError:
                    pass
        if not self._st()["current_file"]:
            self.reload_files()

    # ---------- 实时追加 ----------
    def _on_live_line(self, source: str, line: str) -> None:
        text = str(line or "").rstrip("\r\n")
        if not text:
            return
        st = self._state[source]
        st["today"].append(text)
        if len(st["today"]) > _MAX_LINES:
            st["today"] = st["today"][-_MAX_LINES:]
        if source != self._source:
            return                      # 另一来源的行进缓存，切过去时随文件一起刷新
        if self._empty_hint:
            self._empty_hint = False
            self.log_box.clear()
        # 只在查看当天文件时实时追加（看历史文件不打扰）
        if st["current_file"] and st["current_file"] != self._today_file(source):
            return
        st["raw"].append(text)
        if len(st["raw"]) > _MAX_LINES:
            trimmed = len(st["raw"]) - _MAX_LINES
            st["raw"] = st["raw"][-_MAX_LINES:]
            st["cleared_upto"] = max(0, int(st["cleared_upto"]) - trimmed)
        if self._passes(text):
            sb = self.log_box.verticalScrollBar()
            at_bottom = sb.value() >= sb.maximum() - 24
            self.log_box.appendHtml(self._line_html(text))
            self.lines_badge.setText("%d / %d 行" % (self._visible_count(), len(st["raw"])))
            if at_bottom:
                sb.setValue(sb.maximum())

    def append_log(self, line: str) -> None:
        """兼容旧调用：自动化日志实时行。"""
        self.automation_line.emit(str(line or ""))

    def _passes(self, line: str) -> bool:
        low = line.lower()
        if self._query and self._query not in low:
            return False
        if self._error_only and not any(w in low for w in _ERROR_WORDS):
            return False
        return True

    def _visible_count(self) -> int:
        st = self._st()
        start = min(int(st["cleared_upto"]), len(st["raw"]))
        return sum(1 for ln in st["raw"][start:] if self._passes(ln))

    def _line_html(self, line: str) -> str:
        """日志行轻着色：[ERROR]/[WARN] 等级别词整词染色，正文保持原样。

        只染行首出现的第一处级别词（避免把正文里恰好含「ERROR」的内容染花），
        非 HTML 字符全部转义。"""
        import html as _html
        p = THEME.p
        esc = _html.escape(line)
        for tag, key in (("[CRITICAL]", "danger"), ("[ERROR]", "danger"),
                         ("[WARN]", "warning"), ("[WARNING]", "warning"),
                         ("[INFO]", "text_dim"), ("[DEBUG]", "text_muted")):
            i = esc.find(tag)
            if i >= 0:
                col = getattr(p, key)
                esc = (esc[:i]
                       + "<span style='color:%s;font-weight:600;'>%s</span>"
                       % (col, tag)
                       + esc[i + len(tag):])
                break
        return esc

    def _redraw(self) -> None:
        st = self._st()
        start = min(int(st["cleared_upto"]), len(st["raw"]))
        visible = [ln for ln in st["raw"][start:] if self._passes(ln)]
        self.log_box.clear()
        self.log_box.blockSignals(True)
        self.log_box.setUpdatesEnabled(False)
        try:
            for ln in visible:
                self.log_box.appendHtml(self._line_html(ln))
        finally:
            self.log_box.setUpdatesEnabled(True)
            self.log_box.blockSignals(False)
        self.lines_badge.setText("%d / %d 行" % (len(visible), len(st["raw"])))
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_filter(self, *_args) -> None:
        self._query = self.ed_search.text().strip().lower()
        self._redraw()

    def _clear_display(self) -> None:
        """只清空当前显示（不删日志文件、不改筛选条件）；新日志仍继续追加。"""
        st = self._st()
        st["cleared_upto"] = len(st["raw"])
        self._redraw()

    def _on_error_toggle(self, on: bool) -> None:
        self._error_only = bool(on)
        self._redraw()

    def _open_log_dir(self) -> None:
        core.open_in_explorer(self._log_obj(self._source).log_dir())

    def refresh_theme(self) -> None:
        _restyle_auto_ui(self)
        self._restyle_file_list()
