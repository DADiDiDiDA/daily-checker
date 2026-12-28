# -*- coding: utf-8 -*-
"""重启后接力倒计时弹窗（v1.10.6）。

开机自启检测到 next_chain_XX.flag 后弹出：
- 明确显示「等待 N 秒后启动「XX 链」」与剩余秒数；
- 明显的「取消接力」按钮与「立即启动」按钮；
- 倒计时归零自动启动；取消或启动后由调用方清除标记。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, QRectF
from PySide6.QtGui import QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton,
                               QVBoxLayout)

from theme import THEME, qc, rgba, tint
from pages import ThemedDialog


class _Progress(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(7)
        self.ratio = 1.0

    def set_ratio(self, r: float) -> None:
        self.ratio = max(0.0, min(1.0, float(r)))
        self.update()

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 3.5, 3.5)
        painter.fillPath(path, qc(p.text, 0.10))
        if self.ratio > 0:
            w = max(6.0, rect.width() * self.ratio)
            fill = QRectF(rect.left(), rect.top(), min(w, rect.width()), rect.height())
            fp = QPainterPath()
            fp.addRoundedRect(fill, 3.5, 3.5)
            painter.fillPath(fp, qc(p.accent, 0.92))
        painter.end()


class RelayDialog(ThemedDialog):
    """倒计时确认窗；choice = "start" | "cancel" | "timeout"。"""

    def __init__(self, parent=None, chain_name: str = "", seconds: int = 10):
        super().__init__(parent, "自动化接力 · 即将启动", 470)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.chain_name = str(chain_name or "").strip()
        self.total = max(1, int(seconds or 10))
        self.left = self.total
        self.choice = "cancel"

        p = THEME.p
        self.body.setSpacing(12)

        # 主信息卡
        hero = QFrame(self)
        hero.setObjectName("relay_hero")
        hl = QVBoxLayout(hero)
        hl.setContentsMargins(18, 16, 18, 16)
        hl.setSpacing(8)

        self.count_lbl = QLabel("", hero)
        cf = QFont("Microsoft YaHei UI")
        cf.setPixelSize(30)
        cf.setWeight(QFont.Bold)
        self.count_lbl.setFont(cf)
        self.count_lbl.setProperty("_fg_key", "accent")
        tint(self.count_lbl, p.accent)
        hl.addWidget(self.count_lbl)

        self.chain_lbl = QLabel("", hero)
        nf = QFont("Microsoft YaHei UI")
        nf.setPixelSize(14)
        nf.setWeight(QFont.DemiBold)
        self.chain_lbl.setFont(nf)
        self.chain_lbl.setProperty("_fg_key", "text")
        tint(self.chain_lbl, p.text)
        hl.addWidget(self.chain_lbl)

        self.progress = _Progress(hero)
        hl.addWidget(self.progress)
        self.body.addWidget(hero)

        hint = QLabel(
            "电脑重启后检测到上一条链的接力标记。倒计时结束会自动启动下列链；"
            "若此刻需要占用电脑，请点「取消接力」，本次不会启动自动化。",
            self)
        hint.setWordWrap(True)
        hint.setProperty("_fg_key", "text_muted")
        tint(hint, p.text_muted)
        hf = QFont("Microsoft YaHei UI")
        hf.setPixelSize(11)
        hint.setFont(hf)
        self.body.addWidget(hint)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.btn_cancel = QPushButton("取消接力", self)
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        self.btn_cancel.setFixedHeight(42)
        self.btn_cancel.setMinimumWidth(150)
        self.btn_cancel.setStyleSheet(
            f"QPushButton{{background:{rgba(p.danger, 0.12)};"
            f"border:1.5px solid {rgba(p.danger, 0.65)};"
            f"border-radius:12px;color:{p.danger};font-weight:600;font-size:13px;}}"
            f"QPushButton:hover{{background:{rgba(p.danger, 0.20)};}}")
        self.btn_cancel.clicked.connect(self._cancel)
        row.addWidget(self.btn_cancel, 1)

        self.btn_start = QPushButton("立即启动", self)
        self.btn_start.setCursor(Qt.PointingHandCursor)
        self.btn_start.setFixedHeight(42)
        self.btn_start.setMinimumWidth(150)
        self.btn_start.setStyleSheet(
            f"QPushButton{{background:{p.accent};border:none;border-radius:12px;"
            f"color:{p.accent_on};font-weight:600;font-size:13px;}}"
            f"QPushButton:hover{{background:{p.accent_hover};}}")
        self.btn_start.clicked.connect(self._start_now)
        row.addWidget(self.btn_start, 1)
        self.body.addLayout(row)

        self._sync()
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _sync(self) -> None:
        label = self.chain_name or "未命名链"
        self.count_lbl.setText("%d 秒后启动「%s 链」" % (self.left, label))
        self.chain_lbl.setText("即将启动：%s 链 · 自动化脚本链" % label)
        self.progress.set_ratio(self.left / float(self.total))

    def _tick(self) -> None:
        self.left -= 1
        if self.left <= 0:
            self.left = 0
            self._sync()
            self._timer.stop()
            self.choice = "timeout"
            self.accept()
            return
        self._sync()

    def _start_now(self) -> None:
        self._timer.stop()
        self.choice = "start"
        self.accept()

    def _cancel(self) -> None:
        self._timer.stop()
        self.choice = "cancel"
        self.reject()

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        hero = self.findChild(QFrame, "relay_hero")
        if hero is not None:
            r = QRectF(hero.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            path = QPainterPath()
            path.addRoundedRect(r, 14, 14)
            painter.fillPath(path, qc(p.accent, 0.10))
            painter.setPen(QPen(qc(p.accent, 0.28), 1))
            painter.drawPath(path)
        painter.end()


class PowerActionDialog(ThemedDialog):
    """定时强制暂停后的动作倒计时窗：choice = "now" | "cancel" | "timeout"。"""

    ACTION_TEXT = {
        "reboot": ("重启电脑", "电脑将重启"),
        "shutdown": ("关机", "电脑将关机"),
        "sleep": ("睡眠", "电脑将进入睡眠"),
    }

    def __init__(self, parent=None, action: str = "shutdown", seconds: int = 30):
        label, full = self.ACTION_TEXT.get(str(action), ("执行操作", str(action)))
        super().__init__(parent, "定时强制暂停 · 即将%s" % label, 470)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.action = str(action)
        self.action_label = label
        self.full_text = full
        self.total = max(1, int(seconds or 30))
        self.left = self.total
        self.choice = "cancel"

        p = THEME.p
        self.body.setSpacing(12)

        hero = QFrame(self)
        hero.setObjectName("relay_hero")
        hl = QVBoxLayout(hero)
        hl.setContentsMargins(18, 16, 18, 16)
        hl.setSpacing(8)
        self.count_lbl = QLabel("", hero)
        cf = QFont("Microsoft YaHei UI")
        cf.setPixelSize(28)
        cf.setWeight(QFont.Bold)
        self.count_lbl.setFont(cf)
        self.count_lbl.setProperty("_fg_key", "accent")
        tint(self.count_lbl, p.accent)
        hl.addWidget(self.count_lbl)
        self.action_lbl = QLabel("", hero)
        nf = QFont("Microsoft YaHei UI")
        nf.setPixelSize(14)
        nf.setWeight(QFont.DemiBold)
        self.action_lbl.setFont(nf)
        self.action_lbl.setProperty("_fg_key", "text")
        tint(self.action_lbl, p.text)
        hl.addWidget(self.action_lbl)
        self.progress = _Progress(hero)
        hl.addWidget(self.progress)
        self.body.addWidget(hero)

        hint = QLabel(
            "队列已按定时计划强制暂停并清理了当前任务。%s；若此刻还需要使用电脑，"
            "请点「取消」终止本次动作。" % full, self)
        hint.setWordWrap(True)
        hint.setProperty("_fg_key", "text_muted")
        tint(hint, p.text_muted)
        hf = QFont("Microsoft YaHei UI")
        hf.setPixelSize(11)
        hint.setFont(hf)
        self.body.addWidget(hint)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.btn_cancel = QPushButton("取消", self)
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        self.btn_cancel.setFixedHeight(40)
        self.btn_cancel.setMinimumWidth(140)
        self.btn_cancel.setStyleSheet(
            f"QPushButton{{background:{rgba(p.danger, 0.12)};"
            f"border:1.5px solid {rgba(p.danger, 0.65)};"
            f"border-radius:12px;color:{p.danger};font-weight:600;font-size:13px;}}"
            f"QPushButton:hover{{background:{rgba(p.danger, 0.20)};}}")
        self.btn_cancel.clicked.connect(self._cancel)
        row.addWidget(self.btn_cancel, 1)
        self.btn_now = QPushButton("立即执行", self)
        self.btn_now.setCursor(Qt.PointingHandCursor)
        self.btn_now.setFixedHeight(40)
        self.btn_now.setMinimumWidth(140)
        self.btn_now.setStyleSheet(
            f"QPushButton{{background:{p.accent};border:none;border-radius:12px;"
            f"color:{p.accent_on};font-weight:600;font-size:13px;}}"
            f"QPushButton:hover{{background:{p.accent_hover};}}")
        self.btn_now.clicked.connect(self._now)
        row.addWidget(self.btn_now, 1)
        self.body.addLayout(row)

        self._sync()
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _sync(self) -> None:
        self.count_lbl.setText("%d 秒后%s" % (self.left, self.action_label))
        self.action_lbl.setText("%s · 定时强制暂停动作" % self.full_text)
        self.progress.set_ratio(self.left / float(self.total))

    def _tick(self) -> None:
        self.left -= 1
        if self.left <= 0:
            self.left = 0
            self._sync()
            self._timer.stop()
            self.choice = "timeout"
            self.accept()
            return
        self._sync()

    def _now(self) -> None:
        self._timer.stop()
        self.choice = "now"
        self.accept()

    def _cancel(self) -> None:
        self._timer.stop()
        self.choice = "cancel"
        self.reject()

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        hero = self.findChild(QFrame, "relay_hero")
        if hero is not None:
            r = QRectF(hero.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            path = QPainterPath()
            path.addRoundedRect(r, 14, 14)
            painter.fillPath(path, qc(p.accent, 0.10))
            painter.setPen(QPen(qc(p.accent, 0.28), 1))
            painter.drawPath(path)
        painter.end()
