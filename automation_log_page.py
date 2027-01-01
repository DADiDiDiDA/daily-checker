# -*- coding: utf-8 -*-
"""运行日志独立页（v1.10.7 从自动化页拆分）。

左侧按日期列出 automation_logs/auto-YYYY-MM-DD.log 历史文件，
右侧大日志区显示选中文件并实时追加当天运行日志，支持关键字过滤与仅看错误。
"""

from __future__ import annotations

import os
import re
import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QListWidget,
                               QListWidgetItem, QPlainTextEdit, QVBoxLayout,
                               QWidget)

from theme import GLYPH, THEME, glyph_font, rgba, tint
from widgets import ToggleSwitch

import automation
import core
from automation_page import (_Badge, _SectionCard, _btn, _label, _line_edit,
                             _restyle_auto_ui, _restyle_log_box)

_LOG_NAME_RE = re.compile(r"^auto-\d{4}-\d{2}-\d{2}\.log$")
_ERROR_WORDS = ("error", "warn", "失败", "错误", "超时", "异常", "中断",
                "cancelled", "failed", "timeout", "停止")
_MAX_LINES = 4000


class AutomationLogPage(QWidget):
    """自动化运行日志：历史文件列表 + 实时追加 + 搜索 / 仅看错误。"""

    file_selected = Signal(str)

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._current_file = ""
        self._raw_lines: list[str] = []
        self._today_lines: list[str] = []
        self._query = ""
        self._error_only = False
        self._empty_hint = False
        # v1.10.50：「清空显示」只隐藏当前已显示内容（不删日志文件）；
        # 后续新追加的日志仍会继续显示。
        self._cleared_upto = 0
        self._build_ui()
        self.reload_files()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 12, 0, 0)
        root.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(10)
        ico = QLabel(GLYPH["log"])
        ico.setFont(glyph_font(13))
        ico.setFixedSize(34, 34)
        ico.setAlignment(Qt.AlignCenter)
        ico.setProperty("_fg_key", "accent")
        tint(ico, THEME.p.accent)
        ico.setProperty("_auto_ui", "soft_accent")
        ico.setStyleSheet(f"background:{rgba(THEME.p.accent, 0.13)};border-radius:10px;")
        head.addWidget(ico)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.title_lbl = _label("运行日志", 16, "text", bold=True)
        title_col.addWidget(self.title_lbl)
        title_col.addWidget(_label("每次队列执行的运行、完成、失败与调度记录均实时写入日志。",
                                   11, "text_muted", wrap=True))
        head.addLayout(title_col, 1)
        self.btn_refresh = _btn("刷新", ghost=True)
        self.btn_refresh.clicked.connect(self.reload_files)
        head.addWidget(self.btn_refresh)
        self.btn_open_dir = _btn("打开日志目录", primary=True)
        self.btn_open_dir.clicked.connect(self._open_log_dir)
        head.addWidget(self.btn_open_dir)
        root.addLayout(head)

        body = QHBoxLayout()
        body.setSpacing(12)
        body.setContentsMargins(0, 0, 0, 0)

        # 左：历史文件列表
        left = _SectionCard("历史文件", "folder", pad=12)
        left.setFixedWidth(232)
        self.file_count = _Badge("0 个", "text_dim")
        left.head_row.addWidget(self.file_count)
        self.file_list = QListWidget()
        self.file_list.setSelectionMode(QListWidget.SingleSelection)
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
        self.btn_clear = _btn("清空显示", ghost=True, height=32)
        self.btn_clear.clicked.connect(self._clear_display)
        self.btn_clear.setToolTip("只清空当前显示，不删除日志文件")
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

    def reload_files(self) -> None:
        """扫描日志目录，重建左侧日期列表；默认选中当天日志。"""
        d = automation.log.log_dir()
        files = []
        try:
            for n in os.listdir(d):
                if _LOG_NAME_RE.match(n or ""):
                    full = os.path.join(d, n)
                    if os.path.isfile(full):
                        files.append(full)
        except OSError:
            pass
        files.sort(reverse=True)
        self.file_count.setText("%d 个" % len(files))
        prev = self._current_file
        self.file_list.blockSignals(True)
        self.file_list.clear()
        today = time.strftime("%Y-%m-%d")
        for full in files:
            day = os.path.basename(full)[5:-4]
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
        today = time.strftime("%Y-%m-%d")
        today_file = os.path.join(d, "auto-%s.log" % today)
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
            self._current_file = ""
            self._raw_lines = []
            self._empty_hint = True
            self.file_badge.setText("")
            self.lines_badge.setText("0 行")
            self.log_box.setPlainText("还没有运行日志。执行队列任务后，日志会自动写入此处。")

    def _on_file_picked(self, item: QListWidgetItem | None, _prev=None) -> None:
        if item is None:
            return
        path = str(item.data(Qt.UserRole) or "")
        self._load_file(path)

    def _load_file(self, path: str) -> None:
        self._current_file = path
        self._empty_hint = False
        self._cleared_upto = 0
        self.file_badge.setText(os.path.basename(path) if path else "")
        lines: list[str] = []
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-_MAX_LINES:]
            except OSError:
                lines = []
        self._raw_lines = [ln.rstrip("\r\n") for ln in lines]
        if path == automation.log.today_file():
            self._today_lines = list(self._raw_lines)
        self._redraw()
        self.file_selected.emit(path)

    def load_tail(self) -> None:
        """启动时把当天日志尾部载入（避免中断后看不到上次进度）。"""
        path = automation.log.today_file()
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-500:]
                self._today_lines = [ln.rstrip("\r\n") for ln in lines]
            except OSError:
                pass
        if self._current_file == path or not self._current_file:
            self.reload_files()

    def append_log(self, line: str) -> None:
        """实时追加一行当天日志；当前正查看当天文件时同步显示。"""
        text = str(line or "").rstrip("\r\n")
        self._today_lines.append(text)
        if len(self._today_lines) > _MAX_LINES:
            self._today_lines = self._today_lines[-_MAX_LINES:]
        if self._current_file and self._current_file != automation.log.today_file():
            return
        if self._empty_hint:
            self._empty_hint = False
            self.log_box.clear()
        self._raw_lines.append(text)
        if len(self._raw_lines) > _MAX_LINES:
            trimmed = len(self._raw_lines) - _MAX_LINES
            self._raw_lines = self._raw_lines[-_MAX_LINES:]
            self._cleared_upto = max(0, int(self._cleared_upto) - trimmed)
        if self._passes(text):
            sb = self.log_box.verticalScrollBar()
            at_bottom = sb.value() >= sb.maximum() - 24
            self.log_box.appendPlainText(text)
            self.lines_badge.setText("%d 行" % self._visible_count())
            if at_bottom:
                sb.setValue(sb.maximum())

    def _passes(self, line: str) -> bool:
        low = line.lower()
        if self._query and self._query not in low:
            return False
        if self._error_only and not any(w in low for w in _ERROR_WORDS):
            return False
        return True

    def _visible_count(self) -> int:
        start = min(int(self._cleared_upto), len(self._raw_lines))
        return sum(1 for ln in self._raw_lines[start:] if self._passes(ln))

    def _redraw(self) -> None:
        start = min(int(self._cleared_upto), len(self._raw_lines))
        visible = [ln for ln in self._raw_lines[start:] if self._passes(ln)]
        self.log_box.setPlainText("\n".join(visible))
        self.lines_badge.setText("%d / %d 行" % (len(visible), len(self._raw_lines)))
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_filter(self, *_args) -> None:
        self._query = self.ed_search.text().strip().lower()
        self._redraw()

    def _clear_display(self) -> None:
        """只清空当前显示（不删日志文件、不改筛选条件）；新日志仍继续追加。"""
        self._cleared_upto = len(self._raw_lines)
        self._redraw()

    def _on_error_toggle(self, on: bool) -> None:
        self._error_only = bool(on)
        self._redraw()

    def _open_log_dir(self) -> None:
        core.open_in_explorer(automation.log.log_dir())

    def refresh_theme(self) -> None:
        _restyle_auto_ui(self)
        self._restyle_file_list()
