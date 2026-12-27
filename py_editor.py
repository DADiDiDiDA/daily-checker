# -*- coding: utf-8 -*-
"""Python 脚本编辑窗（v1.10.11）：程序库 / 队列任务 / 链步骤选了 .py 文件时，
点「✎ 编辑」弹出的内置编辑器，保存直接写回原文件。

- 独立顶层非模态窗口，同一文件只开一个实例（重复打开把已有窗口带到前台）；
- 读取编码 utf-8 优先、失败回退 gbk；保存一律 utf-8（与项目脚本约定一致）；
- Ctrl+S 保存；有未保存修改时关窗需确认；
- 样式随主题（scoped + log_box 配色，浅色/深色/三套皮肤通用，不纯白不纯黑）。
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QFontMetricsF, QPainter, QColor
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
                               QVBoxLayout, QWidget)

from theme import GLYPH, THEME, scoped, tint
from pages import retint_subtree
from widgets import ElideLabel

from queue_page import _btn as q_btn

_OPEN_EDITORS: dict = {}   # 规范化路径 → PyEditorWindow


def open_py_editor(path: str, parent=None) -> "PyEditorWindow":
    """打开（或聚焦已打开的）py 编辑窗口；返回窗口实例。"""
    try:
        key = os.path.normpath(os.path.abspath(path))
    except Exception:
        key = str(path)
    w = _OPEN_EDITORS.get(key)
    if w is not None:
        w.showNormal()
        w.raise_()
        w.activateWindow()
        return w
    w = PyEditorWindow(path)
    _OPEN_EDITORS[key] = w
    w.destroyed.connect(lambda *_: _OPEN_EDITORS.pop(key, None))
    w.show()
    w.raise_()
    w.activateWindow()
    QTimer.singleShot(120, lambda: (w.raise_(), w.activateWindow()))
    return w


def _read_text(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


class _Editor(QPlainTextEdit):
    """带行号栏的代码编辑区。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._area = QWidget(self)
        self._area_w = 46

    def relayout_area(self) -> None:
        r = self.contentsRect()
        self._area_w = self.line_area_width()
        self._area.setGeometry(r.left(), r.top(), self._area_w, r.height())

    def line_area_paint(self, event) -> None:
        painter = QPainter(self._area)
        painter.fillRect(event.rect(), QColor(THEME.p.bg))
        painter.setPen(QColor(THEME.p.text_muted))
        f = QFontMetricsF(self.font())
        first = int(self.verticalScrollBar().value())
        block_h = f.lineSpacing()
        y_top = self.contentOffset().y()
        for i, line in enumerate(range(first, first + 200)):
            y = y_top + int(i * block_h)
            if y > event.rect().bottom() or line > self.document().blockCount():
                break
            painter.drawText(0, y, self._area_w - 6, int(block_h),
                             Qt.AlignRight, str(line + 1))
        painter.end()

    def line_area_width(self) -> int:
        digits = max(2, len(str(max(1, self.document().blockCount()))))
        return 10 + int(QFontMetricsF(self.font()).horizontalAdvance("9") * digits)

    def resizeEvent(self, e) -> None:  # noqa: N802（Qt 命名）
        super().resizeEvent(e)
        self.relayout_area()

    def wheelEvent(self, e) -> None:  # noqa: N802
        super().wheelEvent(e)


class PyEditorWindow(QWidget):
    """Python 脚本编辑窗（独立顶层，非模态）。"""

    def __init__(self, path: str, parent=None):
        super().__init__(parent, Qt.Window)
        self.path = str(path or "")
        self._dirty = False
        self.setWindowTitle("%s · 编辑脚本 · %s" % (
            _app_name(), os.path.basename(self.path) or "未命名"))
        self.setMinimumSize(640, 460)
        self.resize(900, 700)
        self._build_ui()
        self._load()

    # ---------- 结构 ----------
    def _build_ui(self) -> None:
        self.setAttribute(Qt.WA_StyledBackground, True)
        scoped(self, f"background:{THEME.p.bg};color:{THEME.p.text};")
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.path_lbl = ElideLabel(self.path or "（未命名）")
        self.path_lbl.setProperty("_fg_key", "text_dim")
        tint(self.path_lbl, THEME.p.text_dim)
        head.addWidget(self.path_lbl, 1)
        self.btn_save = q_btn("保存", primary=True)
        self.btn_save.setFixedHeight(34)
        self.btn_save.clicked.connect(self.save)
        head.addWidget(self.btn_save)
        self.btn_reload = q_btn("重新读取", ghost=True)
        self.btn_reload.setFixedHeight(34)
        self.btn_reload.clicked.connect(self._confirm_reload)
        head.addWidget(self.btn_reload)
        root.addLayout(head)

        self.ed = _Editor()
        f = QFont("Consolas")
        f.setStyleHint(QFont.Monospace)
        f.setPixelSize(13)
        self.ed.setFont(f)
        self.ed.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.ed.setTabChangesFocus(False)
        self.ed.document().contentsChanged.connect(self._on_changed)
        self.ed.cursorPositionChanged.connect(self._sync_status)
        self.ed.setStyleSheet(
            f"QPlainTextEdit{{background:{THEME.p.bg};color:{THEME.p.text};"
            f"border:1px solid {THEME.p.border};border-radius:8px;"
            f"padding:6px;selection-background-color:{THEME.p.accent};}}")
        root.addWidget(self.ed, 1)

        foot = QHBoxLayout()
        foot.setSpacing(10)
        self.state_lbl = QLabel("")
        self.state_lbl.setStyleSheet(f"color:{THEME.p.text_muted};")
        foot.addWidget(self.state_lbl, 1)
        root.addLayout(foot)

        self.ed._area.paintEvent = self.ed.line_area_paint  # 行号栏挂载
        self.ed.blockCountChanged.connect(lambda *_: self.ed._area.update())
        self.ed.updateRequest.connect(self._on_update_request)

    # ---------- 行号联动 ----------
    def _on_update_request(self, rect, dy) -> None:
        if dy:
            self.ed._area.scroll(0, dy)
        else:
            self.ed._area.update(0, rect.y(), self.ed._area.width(), rect.height())
        if rect.contains(self.ed.viewport().rect()):
            self.ed.relayout_area()

    # ---------- 数据 ----------
    def _load(self) -> None:
        if not self.path or not os.path.isfile(self.path):
            self.ed.setPlainText("")
            self.state_lbl.setText("文件不存在，保存时将创建：%s" % self.path)
            return
        try:
            self.ed.setPlainText(_read_text(self.path))
        except OSError as e:
            self.ed.setPlainText("")
            self.state_lbl.setText("读取失败：%s" % e)
            return
        self._dirty = False
        self._sync_status()

    def _confirm_reload(self) -> None:
        if self._dirty:
            from queue_page import _ConfirmDialog
            dlg = _ConfirmDialog(self, "重新读取",
                                 "当前修改尚未保存，重新读取将丢弃这些修改。确定？")
            if not dlg.exec():
                return
        self._load()

    def _on_changed(self) -> None:
        if not self._dirty:
            self._dirty = True
            self._sync_status()
        self.ed._area.update()

    def save(self) -> bool:
        if not self.path:
            return False
        text = self.ed.toPlainText()
        try:
            d = os.path.dirname(self.path)
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            with open(self.path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        except OSError as e:
            self.state_lbl.setText("保存失败：%s" % e)
            return False
        self._dirty = False
        self._sync_status()
        return True

    # ---------- 状态 ----------
    def _sync_status(self) -> None:
        c = self.ed.textCursor()
        line = c.blockNumber() + 1
        col = c.columnNumber() + 1
        mark = " ● 未保存" if self._dirty else "已保存"
        color = THEME.p.warning if self._dirty else THEME.p.success
        self.state_lbl.setStyleSheet(f"color:{color};")
        self.state_lbl.setText(
            "%s · 行 %d，列 %d · %d 行 · Ctrl+S 保存" % (
                mark, line, col, self.ed.document().blockCount()))
        self.btn_save.setText("保存 ●" if self._dirty else "保存")
        self.btn_save.setEnabled(True)

    def keyPressEvent(self, e) -> None:  # noqa: N802
        if e.key() == Qt.Key_S and e.modifiers() & Qt.ControlModifier:
            self.save()
            return
        super().keyPressEvent(e)

    def closeEvent(self, e) -> None:  # noqa: N802
        if self._dirty:
            from queue_page import _ConfirmDialog
            dlg = _ConfirmDialog(self, "未保存的修改",
                                 "「%s」有未保存的修改，确定关闭？" % os.path.basename(self.path))
            if not dlg.exec():
                e.ignore()
                return
        e.accept()

    def refresh_theme(self) -> None:
        scoped(self, f"background:{THEME.p.bg};color:{THEME.p.text};")
        retint_subtree(self)
        self.ed.setStyleSheet(
            f"QPlainTextEdit{{background:{THEME.p.bg};color:{THEME.p.text};"
            f"border:1px solid {THEME.p.border};border-radius:8px;"
            f"padding:6px;selection-background-color:{THEME.p.accent};}}")
        self.ed._area.update()


def _app_name() -> str:
    try:
        import core
        return core.APP_NAME
    except Exception:
        return "DailyChecker"
