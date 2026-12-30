# -*- coding: utf-8 -*-
"""页面：自动化脚本链（v1.10.7 拆分为「脚本链 / 程序库 / 运行日志」三页）。

本模块承载脚本链编排：左侧链列表 + 右侧大卡片时间轴步骤编排（支持拖拽排序），
每一步运行状态与日志由 AutomationLogPage / automation_logs/auto-日期.log 承载。
"""

from __future__ import annotations

import os
import re

from PySide6.QtCore import Qt, QThread, QMimeData, QRectF, Signal
from PySide6.QtGui import (QDrag, QDragEnterEvent, QDragMoveEvent, QDropEvent,
                           QFont, QMouseEvent, QPainter, QPainterPath, QPen)
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QHBoxLayout,
                               QLabel, QLayout, QLineEdit, QPlainTextEdit,
                               QPushButton, QScrollArea, QSizePolicy,
                               QVBoxLayout, QWidget)

from theme import (GLYPH, THEME, card_color, glyph_font, icon_font_family,
                   qc, rgba, scoped, tint)
from widgets import (Card, ElideLabel, NumberStepper, SegmentedControl,
                     SettingGroup, ThemedCombo, ToggleSwitch, WrapLabel)
from pages import DingtalkCredsDialog, ThemedDialog, retint_subtree

import automation
import chain_relay
import core


def _is_minutes(raw: str) -> bool:
    """wait 步骤 args 是否为分钟数形态（非 HH:MM）。"""
    try:
        return float(raw) > 0
    except (TypeError, ValueError):
        return False


class TestDingWorkerShim(QThread):
    """自动化通知「发送测试」的后台线程（urlopen 最多 10 秒，不能卡 GUI）。

    与 app.TestDingWorker 同构；这里不 import app（避免循环依赖）。"""
    done = Signal(bool, str)

    def __init__(self, fn, *args):
        super().__init__()
        self.fn, self.args = fn, args

    def run(self):
        try:
            r = self.fn(*self.args)
            ok, info = r if isinstance(r, tuple) else (bool(r), "")
        except Exception as e:
            ok, info = False, str(e)
        self.done.emit(bool(ok), str(info))


def _label(text: str, size: int = 13, color_key: str = "text", bold: bool = False,
           wrap: bool = False) -> QLabel:
    p = THEME.p
    lbl = WrapLabel(text) if wrap else QLabel(text)
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(size)
    if bold:
        f.setWeight(QFont.DemiBold)
    lbl.setFont(f)
    lbl.setProperty("_fg_key", color_key)
    tint(lbl, getattr(p, color_key))
    return lbl


def _restyle_btn(b: QPushButton) -> None:
    """按 _btn_role 重设按钮样式（主题切换时统一刷新，避免残留旧配色）。"""
    role = b.property("_btn_role") or "normal"
    p = THEME.p
    if role == "primary":
        # accent_on 在浅色皮肤是深字、深色皮肤是浅字；避免深色莫奈浅紫底配白字看不清
        b.setStyleSheet(f"QPushButton{{background:{p.accent};color:{p.accent_on};border:none;"
                        f"border-radius:8px;padding:0 16px;font-weight:600;}}"
                        f"QPushButton:hover{{background:{p.accent_hover};}}"
                        f"QPushButton:disabled{{background:{rgba(p.text,0.10)};"
                        f"color:{rgba(p.text_muted,0.75)};}}")
    elif role == "danger":
        b.setStyleSheet(f"QPushButton{{background:{rgba(p.danger,0.14)};color:{p.danger};border:none;"
                        f"border-radius:8px;padding:0 14px;}}"
                        f"QPushButton:hover{{background:{rgba(p.danger,0.24)};color:{p.text};}}"
                        f"QPushButton:disabled{{color:{rgba(p.text_muted,0.6)};}}")
    elif role == "ghost":
        b.setStyleSheet(f"QPushButton{{background:transparent;color:{p.text};"
                        f"border:1px solid {rgba(p.border,0.24)};border-radius:8px;padding:0 14px;}}"
                        f"QPushButton:hover{{background:{rgba(p.text,0.08)};}}"
                        f"QPushButton:disabled{{color:{rgba(p.text_muted,0.6)};}}")
    else:
        b.setStyleSheet(f"QPushButton{{background:{rgba(p.text,0.08)};color:{p.text};border:none;"
                        f"border-radius:8px;padding:0 14px;}}"
                        f"QPushButton:hover{{background:{rgba(p.text,0.13)};}}"
                        f"QPushButton:disabled{{color:{rgba(p.text_muted,0.6)};}}")


def _btn(text: str, primary: bool = False, ghost: bool = False,
         danger: bool = False, height: int = 32) -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.PointingHandCursor)
    b.setFixedHeight(height)
    role = ("primary" if primary else "danger" if danger
            else "ghost" if ghost else "normal")
    b.setProperty("_btn_role", role)
    _restyle_btn(b)
    return b


def _restyle_line_edit(e: QLineEdit) -> None:
    p = THEME.p
    e.setStyleSheet(f"QLineEdit{{background:{rgba(p.text,0.06)};"
                    f"border:1px solid {rgba(p.border,0.18)};"
                    f"border-radius:8px;color:{p.text};padding:0 10px;min-height:32px;}}"
                    f"QLineEdit:focus{{border-color:{rgba(p.accent,0.62)};}}"
                    f"QLineEdit:disabled{{color:{rgba(p.text_muted,0.6)};}}")


def _line_edit(placeholder: str = "", text: str = "") -> QLineEdit:
    e = QLineEdit(text)
    e.setPlaceholderText(placeholder)
    e.setProperty("_auto_ui", "line_edit")
    _restyle_line_edit(e)
    return e


def _restyle_log_box(w) -> None:
    p = THEME.p
    w.setStyleSheet(f"QPlainTextEdit{{background:{rgba(p.text,0.05)};"
                    f"border:1px solid {rgba(p.border,0.12)};"
                    f"border-radius:10px;color:{p.text_dim};padding:8px;}}")


def _restyle_auto_ui(root) -> None:
    """主题切换后统一刷新自动化页所有内联配色控件。"""
    retint_subtree(root)
    for w in root.findChildren(QWidget):
        if isinstance(w, QPushButton) and w.property("_btn_role"):
            _restyle_btn(w)
        elif isinstance(w, QLineEdit) and w.property("_auto_ui") == "line_edit":
            _restyle_line_edit(w)
        elif isinstance(w, (_Badge, _IconBtn)):
            w.refresh_theme()
        elif w.property("_auto_ui") == "log_box":
            _restyle_log_box(w)
        elif w.property("_auto_ui") == "soft_accent":
            w.setStyleSheet(f"background:{rgba(THEME.p.accent,0.12)};border-radius:6px;")
        elif w.property("_auto_ui") == "num_chip":
            active = w.property("_num_active") == "1"
            w.setStyleSheet(f"background:{rgba(THEME.p.accent if active else THEME.p.text, 0.11)};"
                            f"border-radius:7px;")


# ============================================================ 细腻 UI 基础组件


class _Badge(QLabel):
    """语义胶囊徽标：低饱和软色底 + 对应语义色文字，随主题实时刷新。"""

    def __init__(self, text: str, color_key: str = "accent", parent=None):
        super().__init__(text, parent)
        self._color_key = color_key
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(10)
        f.setWeight(QFont.DemiBold)
        self.setFont(f)
        self.setContentsMargins(8, 2, 8, 2)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
        self.setColorKey(color_key)

    def setColorKey(self, key: str) -> None:
        self._color_key = key
        self._sync()

    def _sync(self) -> None:
        c = getattr(THEME.p, self._color_key, THEME.p.accent)
        self.setStyleSheet(f"color:{c};background:{rgba(c, 0.14)};"
                           f"border:1px solid {rgba(c, 0.22)};border-radius:9px;")

    def refresh_theme(self) -> None:
        self._sync()


class _IconBtn(QPushButton):
    """图标小按钮。字体与 padding 必须写在自身样式表（v1.9.1 UI 硬约束）。"""

    def __init__(self, glyph: str, tip: str, danger: bool = False, parent=None):
        super().__init__(glyph, parent)
        self.setFont(glyph_font(10))
        self.setFixedSize(26, 26)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(tip)
        self._danger = danger
        self.refresh_theme()

    def refresh_theme(self) -> None:
        p = THEME.p
        fam = icon_font_family()
        col = p.danger if self._danger else p.text_muted
        hbg = rgba(p.danger, 0.16) if self._danger else rgba(p.text, 0.10)
        hcol = p.danger if self._danger else p.text
        self.setStyleSheet(f'QPushButton{{background:transparent;border:none;border-radius:6px;'
                           f'padding:0px;min-height:0px;font-family:"{fam}";'
                           f'font-size:11px;color:{col};}}'
                           f'QPushButton:hover{{background:{hbg};color:{hcol};}}')


class _SectionCard(QFrame):
    """分组卡片：实色 card_color 底 + 细描边 + 可选图标标题栏。
    paintEvent 实时读 THEME.p，主题切换无需逐控件重设样式。
    """

    def __init__(self, title: str = "", glyph: str = "", subtitle: str = "",
                 parent=None, pad: int = 10, radius: int | None = None):
        super().__init__(parent)
        self._pad = pad
        self._radius = radius
        self.setAttribute(Qt.WA_StyledBackground, False)
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(pad, pad, pad, pad)
        self.lay.setSpacing(7)
        if title or glyph:
            head = QHBoxLayout()
            head.setSpacing(8)
            if glyph:
                ico = QLabel(GLYPH.get(glyph, glyph))
                ico.setFont(glyph_font(10))
                ico.setFixedSize(22, 22)
                ico.setAlignment(Qt.AlignCenter)
                ico.setProperty("_fg_key", "accent")
                tint(ico, THEME.p.accent)
                ico.setProperty("_auto_ui", "soft_accent")
                ico.setStyleSheet(f"background:{rgba(THEME.p.accent, 0.14)};border-radius:6px;")
                head.addWidget(ico)
            self.head_lbl = _label(title, 12, "text", bold=True)
            head.addWidget(self.head_lbl)
            if subtitle:
                head.addWidget(_label(subtitle, 10, "text_muted"))
            head.addStretch(1)
            self.head_row = head
            self.lay.addLayout(head)

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        rad = self._radius if self._radius is not None else p.radius_card
        path.addRoundedRect(rect, rad, rad)
        painter.fillPath(path, card_color(p, hover=False))
        painter.setPen(QPen(qc(p.border, p.border_alpha + 0.06), 1))
        painter.drawPath(path)
        painter.end()


class _EmptyState(QWidget):
    """空态卡片：图标圆徽 + 标题 + 说明 + 可选动作按钮。"""

    def __init__(self, glyph: str, title: str, hint: str, parent=None,
                 action_text: str = "", action_cb=None, alt_text: str = "",
                 alt_cb=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(8)
        lay.setAlignment(Qt.AlignCenter)

        ico = QLabel(GLYPH.get(glyph, glyph))
        ico.setFont(glyph_font(20))
        ico.setFixedSize(48, 48)
        ico.setAlignment(Qt.AlignCenter)
        ico.setProperty("_fg_key", "accent")
        tint(ico, THEME.p.accent)
        ico.setProperty("_auto_ui", "soft_accent")
        ico.setStyleSheet(f"background:{rgba(THEME.p.accent, 0.12)};border-radius:24px;")
        lay.addWidget(ico, alignment=Qt.AlignCenter)
        lay.addWidget(_label(title, 14, "text", bold=True), alignment=Qt.AlignCenter)
        if hint:
            h = _label(hint, 11, "text_muted", wrap=True)
            h.setAlignment(Qt.AlignCenter)
            h.setMaximumWidth(420)
            lay.addWidget(h, alignment=Qt.AlignCenter)
        if action_text or alt_text:
            lay.addSpacing(4)
            row = QHBoxLayout()
            row.setSpacing(8)
            row.setAlignment(Qt.AlignCenter)
            if action_text:
                b = _btn(action_text, primary=True)
                if action_cb:
                    b.clicked.connect(action_cb)
                row.addWidget(b)
            if alt_text:
                b2 = _btn(alt_text, ghost=True)
                if alt_cb:
                    b2.clicked.connect(alt_cb)
                row.addWidget(b2)
            lay.addLayout(row)


def _field(label_text: str, widget: QWidget, hint: str = "",
           color_key: str = "text_muted") -> tuple[QWidget, QLabel]:
    """表单字段封装：标签 + 控件 + 可选灰提示，返回 (容器, 标签) 便于整组显隐。"""
    holder = QWidget()
    lay = QVBoxLayout(holder)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(5)
    lbl = _label(label_text, 11, color_key)
    lay.addWidget(lbl)
    if isinstance(widget, QLayout):
        lay.addLayout(widget)
    else:
        lay.addWidget(widget)
    if hint:
        lay.addWidget(_label(hint, 10, "text_muted", wrap=True))
    return holder, lbl


# ============================================================ 对话框


class _ChainNameDialog(ThemedDialog):
    def __init__(self, parent, initial: str = "", taken=()):
        super().__init__(parent, "脚本链名称", 440)
        self.taken = {str(t) for t in (taken or ()) if t}
        card = _SectionCard("起个好记的名字", "edit", pad=14)
        self.edit = _line_edit("如：深夜日常", initial)
        card.lay.addWidget(_field("链名称", self.edit)[0])
        self.body.addWidget(card)
        self.lbl_err = _label("", 11, "danger", wrap=True)
        self.body.addWidget(self.lbl_err)
        self.add_footer()

    def accept(self) -> None:
        name = self.edit.text().strip()
        if not name:
            self.lbl_err.setText("请填写脚本链名称")
            return
        if name in self.taken:
            self.lbl_err.setText("已存在同名脚本链「%s」，请换一个名称" % name)
            return
        super().accept()

    @property
    def value(self) -> str:
        return self.edit.text()


class _ConfirmDialog(ThemedDialog):
    """自动化页的轻量确认框（与队列页同一交互样式：确定 / 取消）。"""

    def __init__(self, parent, title: str, text: str):
        super().__init__(parent, title, 440)
        card = _SectionCard("", pad=14)
        card.lay.addWidget(_label(text, 12, "text", wrap=True))
        self.body.addWidget(card)
        self.add_footer(ok_text="确定")


class AutomationSettingsDialog(ThemedDialog):
    """定时触发 + 完成后动作（写回 config.json 的 automation 段）。"""

    def __init__(self, parent, cfg: dict):
        super().__init__(parent, "自动化设置（定时 / 接力 / 通知）", 600)
        self.cfg = cfg
        a = automation.automation_cfg(cfg)

        # 卡片内容放进滚动区：配置项变多后仍适配 768/860 高的屏幕，底部按钮固定可见
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setMinimumHeight(560)
        self._scroll.setMaximumHeight(620)
        self._scroll_wrap = QWidget()
        self._form = QVBoxLayout(self._scroll_wrap)
        self._form.setContentsMargins(0, 0, 6, 0)
        self._form.setSpacing(8)
        self._scroll.setWidget(self._scroll_wrap)
        self.body.addWidget(self._scroll)

        # ---- 分组一：定时触发与完成后动作 ----
        sched_card = _SectionCard("定时触发与完成后动作", "timer",
                                  "固定从第一条链开始", pad=14)
        srow = QHBoxLayout()
        srow.setSpacing(10)
        self.sw_sched = ToggleSwitch(bool(a.get("schedule_enabled", False)))
        srow.addWidget(self.sw_sched)
        srow.addWidget(_label("每天定时运行第一条脚本链", 12))
        srow.addStretch(1)
        sched_card.lay.addLayout(srow)
        sched_card.lay.addWidget(_label(
            "每天到点只触发一次；当天错过时间，之后启动或定时检查仍会补跑一次。"
            "完成后动作只在该链全部步骤完成后执行。",
            10, "text_muted", wrap=True))

        trow = QHBoxLayout()
        trow.setSpacing(8)
        trow.addWidget(_label("定时时间", 11, "text_muted"))
        self.ed_time = _line_edit("HH:MM，如 02:00", str(a.get("schedule_time") or "02:00"))
        self.ed_time.setMaximumWidth(130)
        trow.addWidget(self.ed_time)
        trow.addWidget(_label("24 小时制", 10, "text_muted"))
        trow.addStretch(1)
        sched_card.lay.addLayout(trow)

        arow = QHBoxLayout()
        arow.setSpacing(8)
        arow.addWidget(_label("完成后动作", 11, "text_muted"))
        self.combo_action = ThemedCombo(
            [("none", "不操作"), ("shutdown", "关机"), ("sleep", "睡眠")],
            str(a.get("action_done") or "none"), 130)
        arow.addWidget(self.combo_action)
        arow.addStretch(1)
        sched_card.lay.addLayout(arow)

        drow = QHBoxLayout()
        drow.setSpacing(8)
        drow.addWidget(_label("动作前延迟", 11, "text_muted"))
        self.spin_delay = NumberStepper(
            max(10, int(a.get("shutdown_delay", 60) or 60)), 10, 600, 1, " 秒", 110)
        drow.addWidget(self.spin_delay)
        drow.addWidget(_label("延迟期间点「停止」可取消", 10, "text_muted"))
        drow.addStretch(1)
        sched_card.lay.addLayout(drow)

        irow = QHBoxLayout()
        irow.setSpacing(8)
        irow.addWidget(_label("步骤间隔", 11, "text_muted"))
        self.spin_step_gap = NumberStepper(
            int(round(automation.step_delay_seconds(cfg))), 0,
            automation.STEP_DELAY_MAX, 1, " 秒", 110)
        irow.addWidget(self.spin_step_gap)
        irow.addWidget(_label("每步结束后等待再执行下一步（0 = 不等待，参考值 10 秒）",
                              10, "text_muted"))
        irow.addStretch(1)
        sched_card.lay.addLayout(irow)
        self._form.addWidget(sched_card)

        # ---- 分组一·补：重启后接力（v1.10.6）----
        r = chain_relay.relay_cfg(cfg)
        relay_card = _SectionCard("重启后接力", "link", "开机自启检测到标记后弹窗", pad=14)
        crow = QHBoxLayout()
        crow.setSpacing(8)
        crow.addWidget(_label("倒计时", 11, "text_muted"))
        self.spin_countdown = NumberStepper(
            chain_relay.countdown_seconds(cfg), chain_relay.COUNTDOWN_MIN,
            chain_relay.COUNTDOWN_MAX, 1, " 秒", 110)
        crow.addWidget(self.spin_countdown)
        crow.addWidget(_label("倒计时内可取消或立即启动", 10, "text_muted"))
        crow.addStretch(1)
        relay_card.lay.addLayout(crow)
        self.ed_flag_dir = _line_edit(
            chain_relay.FLAG_DIR_DEFAULT, str(r.get("flag_dir") or ""))
        fw, _ = _field("标记目录", self.ed_flag_dir)
        relay_card.lay.addWidget(fw)
        relay_card.lay.addWidget(_label(
            "各链在「本链设置」里配置结束后操作；重启后由开机自启检测标记并弹倒计时窗。",
            10, "text_muted", wrap=True))
        self._form.addWidget(relay_card)

        # ---- 分组二：自动化通知（v1.10.1；v1.10.23 每步 + 汇总、队列 + 脚本链）----
        # v1.10.31：合并开关/汇总开关为粒度分段控制；渠道与钉钉凭据在「分别设置」下独立
        notify_card = _SectionCard("自动化通知", "notify",
                                   "每步 / 汇总 + 可选独立渠道与钉钉机器人", pad=14)
        nf = automation.notify_cfg(cfg)
        separated = core.notify_separate(cfg)
        self._auto_creds = {"webhook": str(nf.get("webhook") or ""),
                            "secret": str(nf.get("secret") or "")}
        self._creds_dlg = None
        if not nf.get("enabled"):
            gran = "off"
        elif nf.get("step_enabled", True) and nf.get("summary_enabled", True):
            gran = "all"
        elif nf.get("step_enabled", True):
            gran = "step"
        elif nf.get("summary_enabled", True):
            gran = "summary"
        else:
            gran = "off"

        self.seg_notify = SegmentedControl(
            [("off", "不发送"), ("step", "仅每步"), ("summary", "仅汇总"), ("all", "每步+汇总")],
            gran)
        self.seg_notify.changed.connect(lambda _k: self._sync_notify())
        nrow = QHBoxLayout()
        nrow.setSpacing(10)
        nrow.addWidget(_label("通知粒度", 11, "text_muted"))
        nrow.addWidget(self.seg_notify)
        nrow.addStretch(1)
        notify_card.lay.addLayout(nrow)

        crow2 = QHBoxLayout()
        crow2.setSpacing(8)
        crow2.addWidget(_label("发送时机", 11, "text_muted"))
        self.combo_timing = ThemedCombo(
            [("always", "成功失败都发"), ("done", "仅成功时"),
             ("failed", "仅失败/停止时")],
            str(nf.get("timing") or "always"), 146)
        crow2.addWidget(self.combo_timing)
        crow2.addSpacing(10)
        crow2.addWidget(_label("通知方式", 11, "text_muted"))
        self.seg_source = SegmentedControl(
            [("shared", "沿用日常检查"), ("separate", "分别设置")],
            "separate" if separated else "shared")
        self.seg_source.changed.connect(lambda _k: self._sync_notify())
        crow2.addWidget(self.seg_source)
        crow2.addStretch(1)
        notify_card.lay.addLayout(crow2)

        # 分别设置时才显示独立渠道与钉钉机器人配置
        auto_ch = core.notify_channel_choice(automation.notify_channels(cfg, nf))
        self.ch_holder = QWidget()
        self.ch_row = QHBoxLayout(self.ch_holder)
        self.ch_row.setContentsMargins(0, 0, 0, 0)
        self.ch_row.setSpacing(8)
        self.ch_row.addWidget(_label("通知渠道", 11, "text_muted"))
        self.combo_channels = ThemedCombo(list(core.NOTIFY_CHANNEL_CHOICES), auto_ch, 178)
        self.combo_channels.changed.connect(lambda _k: self._sync_notify())
        self.ch_row.addWidget(self.combo_channels)
        self.ch_row.addStretch(1)
        notify_card.lay.addWidget(self.ch_holder)

        self.btn_creds = _btn("钉钉机器人配置…", ghost=True)
        self.btn_creds.clicked.connect(self._open_auto_creds)
        self.lbl_ding_state = _label("", 10, "text_muted", wrap=True)
        crow3 = QHBoxLayout()
        crow3.setSpacing(8)
        crow3.addWidget(self.btn_creds)
        crow3.addWidget(self.lbl_ding_state, 1)
        notify_card.lay.addLayout(crow3)

        self.lbl_test = _label("", 10, "text_muted", wrap=True)
        brow = QHBoxLayout()
        brow.setSpacing(8)
        self.btn_notify_test = _btn("发送测试", ghost=True)
        self.btn_notify_test.clicked.connect(self._test_notify)
        brow.addWidget(self.btn_notify_test)
        brow.addWidget(self.lbl_test, 1)
        notify_card.lay.addLayout(brow)

        def _tpl_edit(text: str) -> QPlainTextEdit:
            ed = QPlainTextEdit(text)
            ed.setFixedHeight(74)
            ed.setProperty("_auto_ui", "log_box")
            tf = QFont("Microsoft YaHei UI")
            tf.setPixelSize(11)
            ed.setFont(tf)
            tp = THEME.p
            ed.setStyleSheet(
                f"QPlainTextEdit{{background:{rgba(tp.text,0.05)};"
                f"border:1px solid {rgba(tp.border,0.12)};"
                f"border-radius:10px;color:{tp.text};padding:8px;}}")
            return ed

        self.tpl_row = QHBoxLayout()
        self.tpl_row.setSpacing(10)
        col_a = QVBoxLayout()
        col_a.setSpacing(4)
        col_a.addWidget(_label("汇总模板（整轮结束）", 11, "text_muted"))
        self.ed_template = _tpl_edit(nf.get("template") or "")
        col_a.addWidget(self.ed_template)
        self.tpl_row.addLayout(col_a, 1)
        col_b = QVBoxLayout()
        col_b.setSpacing(4)
        col_b.addWidget(_label("单步模板（每步完成）", 11, "text_muted"))
        self.ed_step_template = _tpl_edit(nf.get("step_template") or "")
        col_b.addWidget(self.ed_step_template)
        self.tpl_row.addLayout(col_b, 1)
        notify_card.lay.addLayout(self.tpl_row)
        notify_card.lay.addWidget(_label(
            "汇总变量：%s（{结果详情} 每步/每任务一行）\n单步变量：%s"
            % (" ".join(automation.NOTIFY_VARS), " ".join(automation.NOTIFY_STEP_VARS)),
            10, "text_muted", wrap=True))

        # 通知紧跟在定时设置后，打开弹窗即可看到；重启接力放最后（较少调整）
        self._form.insertWidget(1, notify_card)

        self.lbl_err = _label("", 11, "danger", wrap=True)
        self.body.addWidget(self.lbl_err)
        self.add_footer()
        self._sync_notify()

    def _granularity(self) -> str:
        return self.seg_notify.value()

    def _sync_notify(self) -> None:
        gran = self._granularity()
        on = gran != "off"
        sum_on = gran in ("summary", "all")
        sep = self.seg_source.value() == "separate"
        self.combo_timing.setEnabled(on)
        self.seg_source.setEnabled(on)
        self.combo_channels.setEnabled(on and sep)
        self.btn_creds.setEnabled(on and sep)
        self.btn_notify_test.setEnabled(on and (not sep or "dingtalk" in
                                                core.channels_of_choice(self.combo_channels.value())))
        self.ed_step_template.setEnabled(on and gran in ("step", "all"))
        self.ed_template.setEnabled(sum_on)
        self.ch_holder.setVisible(on and sep)
        self.btn_creds.setVisible(on and sep)
        self.btn_notify_test.setVisible(on)
        self.lbl_ding_state.setVisible(on)
        if not on:
            self.lbl_ding_state.setText("自动化通知已关闭")
            return
        if not sep:
            ding = self.cfg.get("dingtalk") if isinstance(self.cfg.get("dingtalk"), dict) else {}
            webhook = str((ding or {}).get("webhook") or "").strip()
            chans = core.get_notify_channels(self.cfg)
            self.lbl_ding_state.setText(
                "沿用日常检查的渠道（%s）与钉钉机器人%s；如要让两者使用不同机器人，"
                "请点上方「分别设置」，或在「设置 → 通知」开启分别设置。"
                % ("、".join("钉钉" if c == "dingtalk" else "系统通知" for c in chans) or "未开启",
                   "（已配置）" if webhook else "（未配置 Webhook）"))
            return
        chans = core.channels_of_choice(self.combo_channels.value())
        w = self._auto_creds["webhook"]
        self.lbl_ding_state.setProperty("_fg_key", "text_muted")
        tint(self.lbl_ding_state, THEME.p.text_muted)
        if "dingtalk" not in chans:
            self.lbl_ding_state.setText("独立通知渠道已启用（未包含钉钉机器人）")
        elif w:
            self.lbl_ding_state.setText("独立钉钉机器人：已配置 · " + w[:38] +
                                        ("…" if len(w) > 38 else ""))
        else:
            self.lbl_ding_state.setProperty("_fg_key", "danger")
            tint(self.lbl_ding_state, THEME.p.danger)
            self.lbl_ding_state.setText("独立钉钉机器人尚未填写 Webhook，请点「钉钉机器人配置…」")

    def _open_auto_creds(self) -> None:
        def _test(dlg):
            self._auto_creds["webhook"], self._auto_creds["secret"] = dlg.values()
            self._creds_dlg = dlg
            self._test_notify()
        dlg = DingtalkCredsDialog(
            self.window(), self._auto_creds["webhook"], self._auto_creds["secret"],
            "自动化通知 · 钉钉机器人",
            "自动化通知独立的钉钉机器人凭据；与日常检查互不干扰，可实现两个群机器人分别推送。",
            on_test=_test)
        if dlg.exec():
            self._auto_creds["webhook"], self._auto_creds["secret"] = dlg.values()
            self._sync_notify()
        if self._creds_dlg is dlg:
            self._creds_dlg = None

    def _test_notify(self) -> None:
        """用当前生效的钉钉配置发一条测试（统一模式 或 独立模式）。"""
        sep = self.seg_source.value() == "separate"
        if sep:
            webhook = self._auto_creds["webhook"]
            secret = self._auto_creds["secret"]
        else:
            ding = self.cfg.get("dingtalk") if isinstance(self.cfg.get("dingtalk"), dict) else {}
            webhook = str((ding or {}).get("webhook") or "").strip()
            secret = str((ding or {}).get("secret") or "").strip()
        if not webhook:
            self._set_test_label("日常检查的钉钉尚未填写 Webhook（可到「设置 → 通知」配置，或切换为分别设置）", False)
            return
        if not webhook.lower().startswith("https://"):
            self._set_test_label("Webhook 需以 https:// 开头", False)
            return
        self._set_test_label("正在发送测试…", None)
        cfg_tmp = {"dingtalk": {"webhook": webhook, "secret": secret, "enabled": True}}
        self.btn_notify_test.setEnabled(False)

        def _done(ok, info):
            self.btn_notify_test.setEnabled(True)
            self._set_test_label(info, ok)

        self._test_worker = TestDingWorkerShim(core.Engine.send_dingtalk, cfg_tmp,
                                               "自动化通知测试消息：配置是通的。")
        self._test_worker.done.connect(_done)
        self._test_worker.start()

    def _set_test_label(self, text: str, ok) -> None:
        if self._creds_dlg is not None:
            self._creds_dlg.set_test_result(bool(ok) if ok is not None else None, text)
        self.lbl_test.setProperty("_fg_key", "text_muted" if ok is None
                                  else ("success" if ok else "danger"))
        tint(self.lbl_test, THEME.p.text_muted if ok is None
             else (THEME.p.success if ok else THEME.p.danger))
        self.lbl_test.setText(text)

    def accept(self) -> None:
        text = self.ed_time.text().strip()
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
        if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
            self.lbl_err.setText("定时时间格式应为 HH:MM（如 02:00）")
            return
        a = automation.automation_cfg(self.cfg)
        a["schedule_enabled"] = bool(self.sw_sched.isChecked())
        a["schedule_time"] = "%02d:%02d" % (int(m.group(1)), int(m.group(2)))
        a["action_done"] = self.combo_action.value()
        a["shutdown_delay"] = int(self.spin_delay.value())
        a["step_delay_seconds"] = int(self.spin_step_gap.value())
        r = chain_relay.relay_cfg(self.cfg)
        r["countdown_seconds"] = int(self.spin_countdown.value())
        r["flag_dir"] = self.ed_flag_dir.text().strip() or chain_relay.FLAG_DIR_DEFAULT
        nf = automation.notify_cfg(self.cfg)
        gran = self._granularity()
        sep = self.seg_source.value() == "separate"
        nf["enabled"] = gran != "off"
        nf["summary_enabled"] = gran in ("summary", "all")
        nf["step_enabled"] = gran in ("step", "all")
        nf["timing"] = self.combo_timing.value()
        nf["dingtalk_source"] = "custom" if sep else "daily"
        nf["webhook"] = self._auto_creds["webhook"]
        nf["secret"] = self._auto_creds["secret"]
        chans = (core.channels_of_choice(self.combo_channels.value()) if sep
                 else core.notify_channel_choice(core.get_notify_channels(self.cfg)))
        nf["channels"] = chans
        nf["windows_toast"] = "windows" in chans
        core.set_notify_separate(self.cfg, sep)
        tpl = self.ed_template.toPlainText().strip()
        nf["template"] = tpl or automation.DEFAULT_NOTIFY_TEMPLATE
        stpl = self.ed_step_template.toPlainText().strip()
        nf["step_template"] = stpl or automation.DEFAULT_STEP_NOTIFY_TEMPLATE
        super().accept()


class ChainSettingsDialog(ThemedDialog):
    """单条链的「启动前操作 / 结束后操作」设置（v1.10.6）。"""

    def __init__(self, parent, cfg: dict, chain: dict):
        super().__init__(parent, "链设置 · 启动前与结束后操作", 560)
        self.cfg = cfg
        self.chain = chain
        self.chain_name = str(chain.get("name") or "")
        pa = chain_relay.pre_action(chain)
        po = chain_relay.post_action(chain)
        r = chain_relay.relay_cfg(cfg)

        # ---- 启动前操作 ----
        pre_card = _SectionCard("启动前操作", "timer", "执行第一步之前", pad=14)
        prow = QHBoxLayout()
        prow.setSpacing(8)
        prow.addWidget(_label("操作", 11, "text_muted"))
        self.combo_pre = ThemedCombo(
            [(t, chain_relay.PRE_ACTION_DESC[t]) for t in chain_relay.PRE_ACTIONS],
            pa["type"], 160)
        prow.addWidget(self.combo_pre)
        prow.addStretch(1)
        pre_card.lay.addLayout(prow)

        crow = QHBoxLayout()
        crow.setSpacing(8)
        crow.addWidget(_label("等待时刻", 11, "text_muted"))
        self.ed_clock = _line_edit("HH:MM，如 02:00", pa["clock"] or "02:00")
        self.ed_clock.setMaximumWidth(130)
        crow.addWidget(self.ed_clock)
        crow.addWidget(_label("已过时刻", 11, "text_muted"))
        self.combo_past = ThemedCombo(
            [(t, chain_relay.PAST_DESC[t]) for t in chain_relay.PAST_CHOICES],
            pa["past"], 150)
        crow.addWidget(self.combo_past)
        crow.addStretch(1)
        self.pre_wrap = QWidget()
        pw = QVBoxLayout(self.pre_wrap)
        pw.setContentsMargins(0, 0, 0, 0)
        pw.setSpacing(8)
        pw.addLayout(crow)
        pw.addWidget(_label(
            "等待期间可点「停止」取消；已过时刻选「立即执行」可避免休眠或超时后卡到次日。",
            10, "text_muted", wrap=True))
        pre_card.lay.addWidget(self.pre_wrap)
        self.body.addWidget(pre_card)

        # ---- 结束后操作 ----
        post_card = _SectionCard("结束后操作", "rocket", "全部步骤完成后", pad=14)
        arow = QHBoxLayout()
        arow.setSpacing(8)
        arow.addWidget(_label("操作", 11, "text_muted"))
        self.combo_post = ThemedCombo(
            [(t, chain_relay.POST_ACTION_DESC[t]) for t in chain_relay.POST_ACTIONS],
            po["type"], 210)
        arow.addWidget(self.combo_post)
        arow.addStretch(1)
        post_card.lay.addLayout(arow)

        self.relay_wrap = QWidget()
        rw = QVBoxLayout(self.relay_wrap)
        rw.setContentsMargins(0, 0, 0, 0)
        rw.setSpacing(8)
        nrow = QHBoxLayout()
        nrow.setSpacing(8)
        nrow.addWidget(_label("下一个链", 11, "text_muted"))
        others = [str(c.get("name") or "") for c in automation.automation_cfg(cfg)["chains"]
                  if isinstance(c, dict) and str(c.get("name") or "") != self.chain_name]
        items = [("", "请选择…")] + [(n, n + " 链") for n in others if n]
        self.combo_next = ThemedCombo(items, po["next_chain"] if po["next_chain"] in others else "", 170)
        nrow.addWidget(self.combo_next)
        nrow.addStretch(1)
        rw.addLayout(nrow)
        post_card.lay.addWidget(self.relay_wrap)

        delay_opts = [(str(v), "%d 秒" % v) for v in (0, 5, 10, 15, 30, 60, 120, 300)]
        cur_delay = str(max(0, min(300, int(po.get("delay") or 0))))
        if cur_delay not in [k for k, _ in delay_opts]:
            delay_opts.append((cur_delay, cur_delay + " 秒"))
            delay_opts.sort(key=lambda kv: int(kv[0]))
        drow = QHBoxLayout()
        drow.setSpacing(8)
        drow.addWidget(_label("重启 / 关机延迟", 11, "text_muted"))
        self.combo_delay = ThemedCombo(delay_opts, cur_delay, 110)
        drow.addWidget(self.combo_delay)
        drow.addStretch(1)
        post_card.lay.addLayout(drow)
        post_card.lay.addWidget(_label(
            "「启动下一个链并重启」会写入 next_chain_XX.flag 并立即重启；重启后程序自启，"
            "弹倒计时窗显示即将启动的链，可取消。只有成功触发或取消时才会清除标记。",
            10, "text_muted", wrap=True))
        self.body.addWidget(post_card)

        # ---- 接力状态提示 ----
        tip_card = _SectionCard("接力状态", "link", pad=12)
        tip_card.lay.addWidget(_label(
            "倒计时 %d 秒 · 标记目录 %s" % (chain_relay.countdown_seconds(cfg),
                                            chain_relay.flag_dir(cfg)),
            10, "text_muted", wrap=True))
        import autostart
        on = autostart.is_enabled()
        tip_card.lay.addWidget(_label(
            ("开机自启：已开启（重启后会自动检测标记并弹窗）" if on else
             "开机自启：未开启！请在「设置」中开启开机自启，否则重启后不会弹接力窗"),
            10, "success" if on else "danger", wrap=True))
        self.body.addWidget(tip_card)

        self.lbl_err = _label("", 11, "danger", wrap=True)
        self.lbl_err.hide()
        self.body.addWidget(self.lbl_err)

        self.combo_pre.changed.connect(lambda _k: self._sync())
        self.combo_post.changed.connect(lambda _k: self._sync())
        self._sync()
        self.add_footer()

    def _sync(self) -> None:
        self.pre_wrap.setVisible(self.combo_pre.value() == "wait_clock")
        t = self.combo_post.value()
        self.relay_wrap.setVisible(t in ("next_chain", "next_chain_reboot"))

    def accept(self) -> None:
        pa_type = self.combo_pre.value()
        clock = self.ed_clock.text().strip()
        if pa_type == "wait_clock":
            m = chain_relay.CLOCK_RE.match(clock)
            if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
                self.lbl_err.setText("等待时刻应为 HH:MM（0-23 时，0-59 分）")
                self.lbl_err.show()
                return
            clock = "%02d:%02d" % (int(m.group(1)), int(m.group(2)))
        po_type = self.combo_post.value()
        nxt = self.combo_next.value() if po_type in ("next_chain", "next_chain_reboot") else ""
        if po_type in ("next_chain", "next_chain_reboot") and not nxt:
            self.lbl_err.setText("请选择「下一个链」")
            self.lbl_err.show()
            return
        self.chain["pre_action"] = {"type": pa_type, "clock": clock,
                                    "past": self.combo_past.value()}
        self.chain["post_action"] = {"type": po_type, "next_chain": nxt,
                                     "delay": int(self.combo_delay.value() or 0)}
        super().accept()


class StepDialog(ThemedDialog):
    """新增 / 编辑一步（分组表单：基本 / 运行内容 / 判定与超时 / 完成后执行）。"""

    def __init__(self, parent, step: automation.ScriptStep | None = None):
        super().__init__(parent, "编辑步骤" if step else "新增步骤", 620)
        self.step = step or automation.ScriptStep()
        self._post_custom = ""     # 自定义完成后程序的路径（_custom 哨兵对应的真实值）

        # 表单放入滚动区：步骤字段较多时也不会超出屏幕（底部按钮固定可见）
        self._form = QWidget()
        self._form.setStyleSheet("background: transparent;")
        self._form_lay = QVBoxLayout(self._form)
        self._form_lay.setContentsMargins(0, 0, 6, 0)
        self._form_lay.setSpacing(12)
        self.form_scroll = QScrollArea()
        self.form_scroll.setWidget(self._form)
        self.form_scroll.setWidgetResizable(True)
        self.form_scroll.setFrameShape(QFrame.NoFrame)
        self.form_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.form_scroll.setMinimumHeight(360)
        self.form_scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}"
            "QScrollArea>QWidget>QWidget{background:transparent;}")
        self.form_scroll.viewport().setStyleSheet("background:transparent;")
        avail_h = 900
        try:
            scr = QApplication.primaryScreen()
            if scr is not None:
                avail_h = max(480, scr.availableGeometry().height() - 60)
        except Exception:
            pass
        self.form_scroll.setMaximumHeight(max(360, avail_h - 130))
        self.body.addWidget(self.form_scroll, 1)

        # ---- 组一：基本设置 ----
        basic_card = _SectionCard("基本设置", "edit", pad=14)
        self.ed_name = _line_edit("如：原神日常", self.step.name)
        basic_card.lay.addWidget(_field("步骤名称", self.ed_name)[0])
        trow = QHBoxLayout()
        trow.setSpacing(8)
        trow.addWidget(_label("类型", 11, "text_muted"))
        self.combo_type = ThemedCombo([(t, automation.TYPE_DESC[t])
                                       for t in automation.TYPE_CHOICES],
                                      self.step.type, 130)
        trow.addWidget(self.combo_type)
        trow.addStretch(1)
        basic_card.lay.addLayout(trow)
        self._form_lay.addWidget(basic_card)

        # ---- 组二：运行内容（程序配置 / 等待设置 互斥切换）----
        run_card = _SectionCard("运行内容", "rocket", "按类型切换", pad=14)
        self.run_prog_wrap = QWidget()
        rp = QVBoxLayout(self.run_prog_wrap)
        rp.setContentsMargins(0, 0, 0, 0)
        rp.setSpacing(10)

        self.path_lbl = _label("程序 / 脚本路径", 11, "text_muted")
        rp.addWidget(self.path_lbl)
        self.prow_holder = QWidget()
        prow = QHBoxLayout(self.prow_holder)
        prow.setContentsMargins(0, 0, 0, 0)
        prow.setSpacing(6)
        self.ed_path = _line_edit("exe / .lnk 快捷方式 / .py / .bat", self.step.path)
        prow.addWidget(self.ed_path, 1)
        self.btn_edit_py = _btn("✎ 编辑", ghost=True)
        self.btn_edit_py.setToolTip("在内置编辑器中打开并修改这个 Python 脚本")
        self.btn_edit_py.clicked.connect(self._edit_py)
        prow.addWidget(self.btn_edit_py)
        pick = _btn("浏览…", ghost=True)
        pick.setFixedWidth(70)
        pick.clicked.connect(self._pick)
        prow.addWidget(pick)
        rp.addWidget(self.prow_holder)
        self.ed_path.textChanged.connect(self._sync_py_btn)
        self._sync_py_btn()

        self.args_lbl = _label("启动参数（可选）", 11, "text_muted")
        rp.addWidget(self.args_lbl)
        self.ed_args = _line_edit("如：--debug", self.step.args)
        rp.addWidget(self.ed_args)

        self.workdir_lbl = _label("工作目录（留空 = 程序所在目录）", 11, "text_muted")
        rp.addWidget(self.workdir_lbl)
        self.ed_workdir = _line_edit("", self.step.workdir)
        rp.addWidget(self.ed_workdir)

        self.interp_wrap = QWidget()
        iw = QVBoxLayout(self.interp_wrap)
        iw.setContentsMargins(0, 0, 0, 0)
        iw.setSpacing(5)
        self.ed_interp = _line_edit("python.exe 路径", self.step.interpreter)
        iw.addWidget(_field("解释器（Python 脚本用，留空 = 系统 python）",
                            self.ed_interp)[0])
        rp.addWidget(self.interp_wrap)

        self.cmd_wrap = QWidget()
        cw = QHBoxLayout(self.cmd_wrap)
        cw.setContentsMargins(0, 0, 0, 0)
        cw.setSpacing(8)
        self.chk_cmd = ToggleSwitch(self.step.use_cmd)
        cw.addWidget(self.chk_cmd)
        cw.addWidget(_label("经 cmd.exe 启动（等价于 cmd /c，仅 exe 步骤；判定与清理仍按程序/游戏进程）",
                            11, "text_muted"))
        cw.addStretch(1)
        rp.addWidget(self.cmd_wrap)
        run_card.lay.addWidget(self.run_prog_wrap)

        # 等待时间（v1.10.3）：type=wait 专属
        self.wait_wrap = QWidget()
        wl = QVBoxLayout(self.wait_wrap)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(8)
        self.combo_wait = ThemedCombo(
            [("minutes", "等待时长"), ("clock", "等到每天时刻")],
            ("clock" if automation.WAIT_CLOCK_RE.match(self.step.args or "")
             else "minutes"), 130)
        wl.addWidget(_field("等待方式", self.combo_wait)[0])
        wrow = QHBoxLayout()
        wrow.setSpacing(8)
        self.spin_wait_min = NumberStepper(
            max(1, int(float(self.step.args) if _is_minutes(self.step.args) else 30)),
            1, 1440, 1, " 分钟", 110)
        wrow.addWidget(self.spin_wait_min)
        self.ed_wait_clock = _line_edit("HH:MM，如 04:30（已过则等明天）",
                                        self.step.args
                                        if automation.WAIT_CLOCK_RE.match(self.step.args or "")
                                        else "")
        self.ed_wait_clock.setMaximumWidth(220)
        wrow.addWidget(self.ed_wait_clock)
        wrow.addStretch(1)
        wl.addLayout(wrow)
        prow2 = QHBoxLayout()
        prow2.setSpacing(8)
        prow2.addWidget(_label("已过时刻", 11, "text_muted"))
        self.combo_wait_past = ThemedCombo(
            [(t, chain_relay.PAST_DESC[t]) for t in chain_relay.PAST_CHOICES],
            self.step.wait_past, 150)
        prow2.addWidget(self.combo_wait_past)
        prow2.addStretch(1)
        wl.addLayout(prow2)
        wl.addWidget(_label("该步骤不启动任何程序：到点（或时长走完）后直接执行下一步。",
                            10, "text_muted", wrap=True))
        run_card.lay.addWidget(self.wait_wrap)
        self._form_lay.addWidget(run_card)

        # ---- 组三：完成判定与超时 ----
        judge_card = _SectionCard("完成判定与超时", "check", pad=14)
        self.judge_card = judge_card
        self.finish_lbl = _label("完成判定", 11, "text_muted")
        judge_card.lay.addWidget(self.finish_lbl)
        self.finish_holder = QWidget()
        frow = QHBoxLayout(self.finish_holder)
        frow.setContentsMargins(0, 0, 0, 0)
        frow.setSpacing(8)
        self.combo_finish = ThemedCombo(
            [("script_closed", "脚本进程退出"),
             ("game_closed", "游戏进程退出"),
             ("game_or_script_closed", "游戏或脚本退出"),
             ("window", "窗口关闭"), ("log", "日志标记"),
             ("fixed", "固定时长")], self.step.finish, 158)
        frow.addWidget(self.combo_finish)
        self.ed_marker = _line_edit("完成标记字符串", self.step.log_marker)
        self.ed_marker.setMaximumWidth(190)
        frow.addWidget(self.ed_marker)
        self.spin_fixed = NumberStepper(max(1, int(self.step.fixed_minutes or 10)),
                                        1, 600, 1, " 分钟", 100)
        frow.addWidget(self.spin_fixed)
        frow.addStretch(1)
        judge_card.lay.addWidget(self.finish_holder)
        self.finish_hint = _label(automation.FINISH_HINT.get(self.step.finish, ""),
                                  10, "text_muted", wrap=True)
        judge_card.lay.addWidget(self.finish_hint)

        trow = QHBoxLayout()
        trow.setSpacing(8)
        trow.addWidget(_label("超时上限", 11, "text_muted"))
        self.spin_timeout = NumberStepper(
            int(round(max(0.0, float(self.step.timeout_minutes or 0)) * 60)),
            0, 86400, 5, " 秒", 128)
        trow.addWidget(self.spin_timeout)
        trow.addWidget(_label("0 = 不限时；到点强制结束本步并继续下一步（不判失败）",
                              10, "text_muted"))
        trow.addStretch(1)
        judge_card.lay.addLayout(trow)

        rrow = QHBoxLayout()
        rrow.setSpacing(8)
        rrow.addWidget(_label("失败重试", 11, "text_muted"))
        self.spin_retry = NumberStepper(
            int(self.step.retry_count or 0), 0, 20, 1, " 次", 92)
        rrow.addWidget(self.spin_retry)
        rrow.addWidget(_label("间隔", 11, "text_muted"))
        self.spin_retry_delay = NumberStepper(
            int(self.step.retry_delay_seconds or 0), 0, 3600, 5, " 秒", 112)
        rrow.addWidget(self.spin_retry_delay)
        rrow.addWidget(_label("仅启动失败 / 返回码非 0 时重试；超时强制结束不重试",
                              10, "text_muted"))
        rrow.addStretch(1)
        judge_card.lay.addLayout(rrow)

        self.window_lbl = _label("窗口标题关键词（窗口关闭判定 / 清理残留用）", 11, "text_muted")
        judge_card.lay.addWidget(self.window_lbl)
        self.ed_window = _line_edit("如：崩坏：星穹铁道", self.step.window_keyword)
        judge_card.lay.addWidget(self.ed_window)

        self.proc_lbl = _label("进程名（快捷方式启动时按进程名跟踪，逗号分隔）", 11, "text_muted")
        judge_card.lay.addWidget(self.proc_lbl)
        self.ed_proc = _line_edit("如：Yuanshen.exe,mihoyo_launcher.exe", self.step.process_name)
        judge_card.lay.addWidget(self.ed_proc)

        self.game_lbl = _label("游戏进程名（逗号分隔；游戏进程退出即判定完成）", 11, "text_muted")
        judge_card.lay.addWidget(self.game_lbl)
        self.ed_game = _line_edit("如：MuMuNxDevice.exe,Watcher of Realms.exe",
                                  self.step.game_process_name)
        judge_card.lay.addWidget(self.ed_game)

        self.script_lbl = _label("脚本进程名（可选，逗号分隔；留空跟踪启动的程序本身）",
                                 11, "text_muted")
        judge_card.lay.addWidget(self.script_lbl)
        self.ed_script = _line_edit("如：MFAAvalonia.exe,M9A.exe",
                                    self.step.script_process_name)
        judge_card.lay.addWidget(self.ed_script)

        crow = QHBoxLayout()
        crow.setSpacing(10)
        self.chk_stop = ToggleSwitch(self.step.stop_on_fail)
        crow.addWidget(self.chk_stop)
        crow.addWidget(_label("失败时中断后续步骤", 12))
        crow.addSpacing(10)
        self.chk_close = ToggleSwitch(self.step.close_windows)
        crow.addWidget(self.chk_close)
        crow.addWidget(_label("完成后清理残留窗口/进程", 12))
        crow.addStretch(1)
        judge_card.lay.addLayout(crow)

        krow = QHBoxLayout()
        krow.setSpacing(10)
        self.chk_kill_script = ToggleSwitch(self.step.kill_script_after_done)
        krow.addWidget(self.chk_kill_script)
        krow.addWidget(_label("完成后关闭脚本进程", 12))
        krow.addSpacing(10)
        self.chk_kill_game = ToggleSwitch(self.step.kill_game_after_done)
        krow.addWidget(self.chk_kill_game)
        krow.addWidget(_label("完成后关闭游戏进程", 12))
        krow.addStretch(1)
        judge_card.lay.addLayout(krow)
        self._form_lay.addWidget(judge_card)

        # ---- 组四：步骤完成后执行程序（v1.10.0）----
        post_card = _SectionCard("步骤完成后执行程序", "link", "可选", pad=14)
        prow = QHBoxLayout()
        prow.setSpacing(8)
        self.combo_post = ThemedCombo([], "none", 220)
        prow.addWidget(self.combo_post)
        self.btn_post_pick = _btn("浏览…", ghost=True)
        self.btn_post_pick.setFixedWidth(70)
        self.btn_post_pick.clicked.connect(self._pick_post)
        prow.addWidget(self.btn_post_pick)
        prow.addStretch(1)
        post_card.lay.addLayout(prow)
        self.ed_post_args = _line_edit("程序参数（可选），如 --minimized",
                                       self.step.post_args)
        post_card.lay.addWidget(self.ed_post_args)
        self.post_hint = _label("完成后立即启动，不等待也不判定；失败只写日志，不影响链。",
                                10, "text_muted", wrap=True)
        post_card.lay.addWidget(self.post_hint)
        self._form_lay.addWidget(post_card)
        self._form_lay.addStretch(1)
        self._fill_post_combo()
        self.combo_post.changed.connect(lambda _k: self._sync_post())
        self._sync_post()

        self.lbl_err_step = _label("", 11, "danger", wrap=True)
        self.lbl_err_step.hide()
        self.body.addWidget(self.lbl_err_step)   # 错误提示固定在滚动区外，始终可见

        self._sync_finish()
        self._sync_type()
        self.combo_finish.changed.connect(lambda _k: self._sync_finish())
        self.combo_type.changed.connect(lambda _k: self._sync_type())
        self.combo_wait.changed.connect(lambda _k: self._sync_wait_mode())
        self.add_footer()

    def _sync_finish(self) -> None:
        is_wait = self.combo_type.value() == "wait"
        f = self.combo_finish.value()
        show = not is_wait
        self.finish_hint.setVisible(show)
        self.finish_hint.setText(automation.FINISH_HINT.get(f, ""))
        self.ed_marker.setVisible(show and f == "log")
        self.spin_fixed.setVisible(show and f == "fixed")
        self.window_lbl.setVisible(show and f == "window")
        self.ed_window.setVisible(show and f == "window")
        self.proc_lbl.setVisible(False)
        self.ed_proc.setVisible(False)
        self.game_lbl.setVisible(show and f in automation.GAME_FINISH)
        self.ed_game.setVisible(show and f in automation.GAME_FINISH)
        script_show = show and f in ("script_closed",) + automation.GAME_FINISH
        self.script_lbl.setVisible(script_show)
        self.ed_script.setVisible(script_show)

    def _sync_type(self) -> None:
        is_py = self.combo_type.value() == "python"
        is_wait = self.combo_type.value() == "wait"
        self.interp_wrap.setVisible(is_py and not is_wait)
        self.cmd_wrap.setVisible(self.combo_type.value() == "exe")
        self.run_prog_wrap.setVisible(not is_wait)
        self.judge_card.setVisible(not is_wait)
        # wait 类型：隐藏路径/参数/工作目录/判定/清理等程序专属节段，显示等待设置
        for w in (self.path_lbl, self.prow_holder, self.args_lbl,
                  self.ed_args, self.workdir_lbl, self.ed_workdir,
                  self.finish_lbl, self.finish_holder):
            w.setVisible(not is_wait)
        self.wait_wrap.setVisible(is_wait)
        self._sync_wait_mode()
        self._sync_finish()

    def _sync_wait_mode(self) -> None:
        by_clock = self.combo_wait.value() == "clock"
        self.spin_wait_min.setVisible(not by_clock)
        self.ed_wait_clock.setVisible(by_clock)
        self.combo_wait_past.setVisible(by_clock)

    # ---- 步骤完成后执行程序 ----
    def _fill_post_combo(self) -> None:
        # 程序库实时从磁盘配置取（本对话框打开期间游戏列表可能刚被同步进来）
        lib = automation.get_programs(core.load_config())
        items = [("none", "不执行程序")]
        for prog in lib:
            items.append((prog["path"], prog["name"]))
        items.append(("_custom", "自定义程序路径…"))
        lib_paths = {p["path"] for p in lib}
        cur = self.step.post_path.strip() if self.step.post_type != "none" else ""
        if cur and cur not in lib_paths:
            # 库外路径（历史自定义 / 程序已从库里删掉）：归到 _custom 并记住原值，
            # 哨兵 "_custom" 本身绝不能当成自定义路径写回步骤
            self._post_custom = cur
            cur = "_custom"
        else:
            if not hasattr(self, "_post_custom"):
                self._post_custom = ""
        self.combo_post.set_items(items)
        self.combo_post.set_value(cur or "none")

    def _sync_post(self) -> None:
        key = self.combo_post.value()
        custom = key == "_custom"
        if custom:
            self.btn_post_pick.setText("浏览…")
        self.btn_post_pick.setVisible(key != "none")
        if key == "none":
            self.ed_post_args.setVisible(False)
            self.post_hint.setText("完成后立即启动，不等待也不判定；失败只写日志，不影响链。")
        elif custom:
            self.ed_post_args.setVisible(True)
            self.post_hint.setText("选「自定义程序路径…」后点「浏览…」选择程序文件。")
        else:
            self.ed_post_args.setVisible(True)
            self.post_hint.setText("从自动化程序库选择；程序库在「自动化 → 程序库」维护。")

    def _pick_post(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择完成后执行的程序", "",
            "程序/脚本 (*.exe *.lnk *.py *.bat *.cmd);;所有文件 (*.*)")
        if path:
            self._post_custom = path
            self.combo_post.set_value("_custom")

    def _post_path_value(self) -> str:
        key = self.combo_post.value()
        if key == "none":
            return ""
        if key == "_custom":
            return self._post_custom or ""
        return key

    def _pick(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择程序或脚本", "",
            "程序/脚本 (*.exe *.lnk *.py *.bat *.cmd);;所有文件 (*.*)")
        if path:
            self.ed_path.setText(path)
            low = path.lower()
            if low.endswith((".py", ".pyw")):
                self.combo_type.set_value("python")
            elif low.endswith((".bat", ".cmd")):
                self.combo_type.set_value("bat")

    def _sync_py_btn(self) -> None:
        """路径是 Python 脚本时显示「✎ 编辑」（v1.10.11）。"""
        low = self.ed_path.text().strip().lower()
        self.btn_edit_py.setVisible(bool(low) and low.endswith((".py", ".pyw")))

    def _edit_py(self) -> None:
        path = self.ed_path.text().strip()
        if path:
            from py_editor import open_py_editor
            open_py_editor(path, self.window())

    def accept(self) -> None:
        is_wait = self.combo_type.value() == "wait"
        path = "" if is_wait else self.ed_path.text().strip()
        if not path and not self.ed_name.text().strip() and not is_wait:
            return          # 名称和路径都空 → 视为取消
        self.step.name = self.ed_name.text().strip()
        self.step.type = self.combo_type.value()
        self.step.path = path
        if is_wait:
            # wait 类型：args 存「分钟数」或「HH:MM」
            if self.combo_wait.value() == "clock":
                raw = self.ed_wait_clock.text().strip()
                m = automation.WAIT_CLOCK_RE.match(raw)
                if not m or not (0 <= int(m.group(1)) <= 23
                                 and 0 <= int(m.group(2)) <= 59):
                    self.lbl_err_step.setText("等待时刻格式应为 HH:MM（0-23 时，0-59 分）")
                    self.lbl_err_step.show()
                    return
                self.step.args = "%02d:%02d" % (int(raw.split(":")[0]),
                                                int(raw.split(":")[1]))
            else:
                self.step.args = str(self.spin_wait_min.value())
            self.step.wait_past = self.combo_wait_past.value()
        else:
            self.step.args = self.ed_args.text().strip()
        self.step.workdir = "" if is_wait else self.ed_workdir.text().strip()
        self.step.interpreter = self.ed_interp.text().strip()
        self.step.use_cmd = bool(not is_wait and self.combo_type.value() == "exe"
                                 and self.chk_cmd.isChecked())
        self.step.finish = "fixed" if is_wait else self.combo_finish.value()
        if not is_wait and self.step.finish in automation.GAME_FINISH \
                and not self.ed_game.text().strip():
            self.lbl_err_step.setText("游戏进程退出判定需要填写「游戏进程名」")
            self.lbl_err_step.show()
            return
        self.step.log_marker = "" if is_wait else self.ed_marker.text().strip()
        self.step.fixed_minutes = float(self.spin_fixed.value())
        self.step.timeout_minutes = float(self.spin_timeout.value()) / 60.0
        self.step.retry_count = 0 if is_wait else int(self.spin_retry.value())
        self.step.retry_delay_seconds = (5 if is_wait
                                         else int(self.spin_retry_delay.value()))
        self.step.window_keyword = "" if is_wait else self.ed_window.text().strip()
        self.step.process_name = "" if is_wait else self.ed_proc.text().strip()
        self.step.game_process_name = "" if is_wait else self.ed_game.text().strip()
        self.step.script_process_name = "" if is_wait else self.ed_script.text().strip()
        self.step.kill_script_after_done = False if is_wait else self.chk_kill_script.isChecked()
        self.step.kill_game_after_done = False if is_wait else self.chk_kill_game.isChecked()
        self.step.stop_on_fail = self.chk_stop.isChecked()
        self.step.close_windows = False if is_wait else self.chk_close.isChecked()
        # 步骤完成后执行程序
        ppath = self._post_path_value()
        self.step.post_path = ppath
        self.step.post_type = "none" if not ppath else self._post_type_of(ppath)
        self.step.post_args = self.ed_post_args.text().strip() if ppath else ""
        if ppath and self.combo_post.value() == "_custom":
            self.step.post_name = os.path.basename(ppath)
        elif ppath:
            self.step.post_name = (self.combo_post._map.get(self.combo_post.value())
                                   or os.path.basename(ppath))
        else:
            self.step.post_name = ""
        super().accept()

    @staticmethod
    def _post_type_of(path: str) -> str:
        low = path.lower()
        if low.endswith((".py", ".pyw")):
            return "python"
        if low.endswith((".bat", ".cmd")):
            return "bat"
        return "exe"


# ============================================================ 列表条目


class ChainRow(Card):
    """脚本链列表里的一行：序号徽标 + 名称 + 断点标记；选中 = 淡强调底 + 左侧竖条。"""

    picked = Signal(int)

    def __init__(self, index: int, name: str, active: bool, pending: bool, parent=None):
        super().__init__(parent, padding=0, hover=True)
        self.index = index
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(46)
        self.clicked.connect(lambda: self.picked.emit(self.index))
        row = QHBoxLayout()
        row.setContentsMargins(13, 0, 10, 0)
        row.setSpacing(8)
        self.lay.addLayout(row)
        num = QLabel("%02d" % (index + 1))
        nf = QFont("Microsoft YaHei UI")
        nf.setPixelSize(10)
        nf.setWeight(QFont.DemiBold)
        num.setFont(nf)
        num.setAlignment(Qt.AlignCenter)
        num.setFixedSize(24, 24)
        num.setProperty("_fg_key", "accent" if active else "text_muted")
        tint(num, THEME.p.accent if active else THEME.p.text_muted)
        num.setStyleSheet(f"background:{rgba(THEME.p.accent if active else THEME.p.text, 0.11)};"
                          f"border-radius:7px;")
        num.setProperty("_auto_ui", "num_chip")
        num.setProperty("_num_active", "1" if active else "0")
        row.addWidget(num)
        self.name_lbl = ElideLabel(name)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(13)
        if active:
            f.setWeight(QFont.DemiBold)
        self.name_lbl.setFont(f)
        self.name_lbl.setProperty("_fg_key", "text")
        tint(self.name_lbl, THEME.p.text)
        row.addWidget(self.name_lbl, 1)
        if pending:
            self.dot = _Badge("断点", "warning")
            row.addWidget(self.dot)
        self._active = active

    def paintEvent(self, e):
        # 注意：QColor(rgba(...)) 不是合法颜色字符串，会被当成非法 QColor（黑），
        # 必须用 qc() 生成带 alpha 的 QColor，否则选中行整块变纯黑
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 10, 10)
        if self._active:
            painter.fillPath(path, qc(p.accent, 0.14))
            painter.setPen(QPen(qc(p.accent, 0.42), 1))
        elif self._hover:
            painter.fillPath(path, qc(p.text, 0.075))
            painter.setPen(QPen(qc(p.border, 0.20), 1))
        else:
            painter.fillPath(path, qc(p.text, 0.035))
            painter.setPen(QPen(qc(p.border, 0.10), 1))
        painter.drawPath(path)
        if self._active:
            bar = QRectF(rect.left() + 4, rect.top() + 10, 3, rect.height() - 20)
            painter.setPen(Qt.NoPen)
            painter.setBrush(qc(p.accent, 0.95))
            painter.drawRoundedRect(bar, 1.5, 1.5)
        painter.end()


class _StepGripBtn(_IconBtn):
    """步骤拖拽手柄：按下即发起内部拖拽（不会干扰同卡片的编辑/删除按钮）。"""

    def __init__(self, drag_cb, parent=None):
        super().__init__(GLYPH["grip"], "按住拖动调整顺序", parent=parent)
        self.setFixedSize(22, 34)
        self._drag_cb = drag_cb

    def mousePressEvent(self, e: QMouseEvent) -> None:
        if e.button() == Qt.LeftButton and self._drag_cb:
            self._drag_cb()
        super().mousePressEvent(e)


class StepCard(Card):
    """链里的一步：大卡片时间轴 + 分层直显参数 / 判定 / 超时 / 完成后动作 + 拖拽排序。"""

    edited = Signal(int)
    removed = Signal(int)
    moved = Signal(int, int)          # (index, delta)
    toggled = Signal(int, bool)
    dropped = Signal(int, int, bool)  # (source_index, target_index, before)
    run_from = Signal(int)            # 从此步开始运行

    def __init__(self, index: int, step: automation.ScriptStep, total: int,
                 run_status: str = "", run_detail: str = "", parent=None,
                 drag_cb=None):
        super().__init__(parent, padding=0)
        self.index = index
        self.step = step
        self._run_status = run_status or ""
        self._run_detail = run_detail or ""
        self._drop_pos: float | None = None
        self.setAcceptDrops(True)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        body = QVBoxLayout()
        body.setContentsMargins(12, 10, 12, 10)
        body.setSpacing(8)
        self.lay.addLayout(body)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.grip = _StepGripBtn(drag_cb, parent=self)
        top.addWidget(self.grip)

        self.idx_lbl = QLabel("%02d" % (index + 1))
        nf = QFont("Microsoft YaHei UI")
        nf.setPixelSize(14)
        nf.setWeight(QFont.DemiBold)
        self.idx_lbl.setFont(nf)
        self.idx_lbl.setAlignment(Qt.AlignCenter)
        self.idx_lbl.setFixedSize(34, 34)
        self.idx_lbl.setProperty("_fg_key", "accent")
        tint(self.idx_lbl, THEME.p.accent)
        self.idx_lbl.setProperty("_auto_ui", "soft_accent")
        self.idx_lbl.setStyleSheet(f"background:{rgba(THEME.p.accent, 0.13)};border-radius:17px;")
        top.addWidget(self.idx_lbl)

        self.name_lbl = ElideLabel("")
        fn = QFont("Microsoft YaHei UI")
        fn.setPixelSize(15)
        fn.setWeight(QFont.DemiBold)
        self.name_lbl.setFont(fn)
        self.name_lbl.setProperty("_fg_key", "text")
        tint(self.name_lbl, THEME.p.text)
        top.addWidget(self.name_lbl, 1)
        self.type_badge = _Badge("", "accent")
        top.addWidget(self.type_badge)

        self.btn_play = _IconBtn(GLYPH["play"], "从此步开始运行（跳过前面的步骤）")
        self.btn_up = _IconBtn(GLYPH["chevron_up"], "上移")
        self.btn_down = _IconBtn(GLYPH["chevron_down"], "下移")
        self.btn_edit = _IconBtn(GLYPH["edit"], "编辑步骤")
        self.btn_del = _IconBtn(GLYPH["close"], "删除步骤", danger=True)
        self._ops_btns = (self.btn_play, self.btn_up, self.btn_down,
                          self.btn_edit, self.btn_del)
        for b in self._ops_btns:
            b.setFixedSize(28, 28)
        self.btn_up.setEnabled(index > 0)
        self.btn_down.setEnabled(index < total - 1)
        for b in self._ops_btns:
            top.addWidget(b)
        self.btn_play.clicked.connect(lambda: self.run_from.emit(self.index))
        self.btn_up.clicked.connect(lambda: self.moved.emit(self.index, -1))
        self.btn_down.clicked.connect(lambda: self.moved.emit(self.index, 1))
        self.btn_edit.clicked.connect(lambda: self.edited.emit(self.index))
        self.btn_del.clicked.connect(lambda: self.removed.emit(self.index))

        self.sw = ToggleSwitch(step.enabled)
        self.sw.setToolTip("启用 / 停用此步骤")
        self.sw.toggled.connect(lambda on: self.toggled.emit(self.index, on))
        top.addWidget(self.sw)
        body.addLayout(top)

        # 第二行：命令 / 路径 + 参数胶囊（分层直显，不再挤成一行小字）
        cmd = QHBoxLayout()
        cmd.setContentsMargins(90, 0, 0, 0)
        cmd.setSpacing(8)
        self.path_lbl = ElideLabel("")
        fp = QFont("Consolas")
        fp.setPixelSize(11)
        self.path_lbl.setFont(fp)
        self.path_lbl.setProperty("_fg_key", "text_muted")
        tint(self.path_lbl, THEME.p.text_muted)
        cmd.addWidget(self.path_lbl, 1)
        self.args_badge = _Badge("", "text_dim")
        self.args_badge.setVisible(False)
        cmd.addWidget(self.args_badge)
        body.addLayout(cmd)

        # 第三行：完成判定 / 超时 / 完成后运行 + 最近运行状态
        meta = QHBoxLayout()
        meta.setContentsMargins(90, 0, 0, 0)
        meta.setSpacing(8)
        self.desc_lbl = _label("", 11, "text_dim", wrap=True)
        self.desc_lbl.setProperty("_fg_key", "text_dim")
        meta.addWidget(self.desc_lbl, 1)
        self.state_lbl = _Badge("", "text_muted")
        self.state_lbl.setVisible(False)
        meta.addWidget(self.state_lbl)
        body.addLayout(meta)
        self.refresh()
        self.set_run_state(self._run_status, self._run_detail)

    def paintEvent(self, e):
        # 时间轴：左侧竖线 + 卡片实色底（运行中时淡强调底）
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 12, 12)
        painter.fillPath(path, card_color(p, hover=False))
        if self._run_status == "running":
            painter.fillPath(path, qc(p.accent, 0.10))
        painter.setPen(QPen(qc(p.border, p.border_alpha + 0.08), 1))
        painter.drawPath(path)
        # 序号圆点下方的竖线，串起整条链
        x = 16 + 22 + 8 + 17
        y0 = 14 + 34 + 4
        if self.height() > y0 + 4:
            painter.setPen(QPen(qc(p.accent, 0.28), 1.5))
            painter.drawLine(x, y0, x, self.height() - 6)
        if self._drop_pos is not None:
            y = 6.0 if self._drop_pos < self.height() / 2 else self.height() - 6.0
            painter.setPen(QPen(p.accent, 2.5))
            painter.drawLine(14, y, self.width() - 14, y)
        painter.end()

    def dragEnterEvent(self, e: QDragEnterEvent) -> None:
        if e.mimeData().hasText() and str(e.mimeData().text()).startswith("dc-step:"):
            e.acceptProposedAction()
            self._drop_pos = e.position().y()
            self.update()
        else:
            e.ignore()

    def dragMoveEvent(self, e: QDragMoveEvent) -> None:
        if e.mimeData().hasText() and str(e.mimeData().text()).startswith("dc-step:"):
            e.acceptProposedAction()
            self._drop_pos = e.position().y()
            self.update()

    def dragLeaveEvent(self, e) -> None:
        self._drop_pos = None
        self.update()
        super().dragLeaveEvent(e)

    def dropEvent(self, e: QDropEvent) -> None:
        raw = str(e.mimeData().text() or "")
        self._drop_pos = None
        self.update()
        if raw.startswith("dc-step:"):
            try:
                src = int(raw.split(":", 1)[1])
            except ValueError:
                e.ignore()
                return
            before = e.position().y() < self.height() / 2
            self.dropped.emit(src, self.index, before)
            e.acceptProposedAction()
        else:
            e.ignore()

    def refresh(self) -> None:
        s = self.step
        self.name_lbl.setText(s.name or ("等待" if s.is_wait()
                                         else os.path.basename(s.path) or "（未命名步骤）"))
        self.name_lbl.setToolTip(s.name or s.path or "")
        self.type_badge.setText(automation.TYPE_DESC.get(s.type, s.type))
        self.type_badge.setColorKey("warning" if s.is_wait() else "accent")
        if s.is_wait():
            self.path_lbl.setText(automation.wait_step_desc(s))
            self.path_lbl.setToolTip(automation.wait_step_desc(s))
            self.args_badge.setVisible(False)
        else:
            self.path_lbl.setText(s.path or "（未选择程序）")
            self.path_lbl.setToolTip(s.path or "")
            if s.args:
                self.args_badge.setText("参数 " + s.args)
                self.args_badge.setVisible(True)
            else:
                self.args_badge.setVisible(False)
        parts = []
        if not s.is_wait():
            if s.use_cmd and s.type == "exe":
                parts.append("经 cmd.exe 启动")
            parts.append("判定：" + s.finish_desc())
            if s.timeout_minutes > 0:
                parts.append("超时 %s（自动继续）"
                             % automation.timeout_desc(s.timeout_minutes))
            if s.retry_count > 0:
                parts.append("失败重试 %d 次 / 隔 %d 秒"
                             % (s.retry_count, s.retry_delay_seconds))
            close = []
            if s.kill_script_after_done:
                close.append("脚本进程")
            if s.kill_game_after_done:
                close.append("游戏进程")
            if close:
                parts.append("完成后关闭" + " / ".join(close))
        if s.post_type != "none" and s.post_path:
            pname = s.post_name or os.path.basename(s.post_path)
            parts.append("完成后运行：" + pname)
        if not s.enabled:
            parts.append("已停用")
        self.desc_lbl.setText("   ·   ".join(parts))
        self.desc_lbl.setToolTip(self.desc_lbl.text())

    _STATE_VIEW = {
        "running": ("运行中…", "accent"),
        "done": ("已完成", "success"),
        "failed": ("失败", "danger"),
        "timeout": ("超时 · 已强制结束并继续", "warning"),
        "skipped": ("已跳过", "text_muted"),
    }

    def set_run_state(self, status: str, detail: str = "") -> None:
        """显示最近一次运行的步骤状态（来自 automation_state.json / 实时事件）。"""
        self._run_status = status or ""
        self._run_detail = detail or ""
        status = self._run_status
        detail = self._run_detail
        if status == "pending" and detail == "已取消":
            txt, key = "上次在此步停止（可从断点继续）", "warning"
        elif status == "timeout":
            txt, key = "超时 · 已强制结束并继续", "warning"
            if detail:
                txt = detail
        else:
            view = self._STATE_VIEW.get(status)
            if view is None:
                self.state_lbl.setVisible(False)
                self.update()
                return
            txt, key = view
            if status == "failed" and detail:
                txt = "%s：%s" % (txt, detail)
            elif status in ("done", "skipped"):
                txt = "上次运行：" + txt
        self.state_lbl.setText(txt)
        self.state_lbl.setColorKey(key)
        self.state_lbl.setVisible(True)
        self.update()


class ProgramRow(Card):
    """程序库列表里的一行（v1.10.5 充实版）。

    收起态即展示：名称 / 类型 / 最近日常检查结果 / 完整路径与参数 / 最近运行记录 /
    常驻「运行·编辑·删除」按钮；点击卡片再展开分行详情。卡片用 card_color
    实色底，与背景区分。
    """

    edited = Signal(str)      # 程序名
    deleted = Signal(str)     # 程序名
    launched = Signal(str)    # 程序名（单独启动）

    def __init__(self, prog: dict, parent=None, daily=None, last_run=None):
        super().__init__(parent, padding=0, hover=True)
        self.prog_name = str(prog.get("name") or "")
        self._path = str(prog.get("path") or "")
        self._args = str(prog.get("args") or "")
        self._interp = str(prog.get("interpreter") or "")
        self._expanded = False
        self.setCursor(Qt.PointingHandCursor)
        body = QVBoxLayout()
        body.setContentsMargins(14, 10, 12, 10)
        body.setSpacing(5)
        self.lay.addLayout(body)

        path, args, interp = self._path, self._args, self._interp
        t = str(prog.get("type") or "exe")
        self._type = t

        top = QHBoxLayout()
        top.setSpacing(8)
        self.chev_lbl = QLabel(GLYPH["chevron_down"])
        self.chev_lbl.setFont(glyph_font(10))
        self.chev_lbl.setProperty("_fg_key", "text_muted")
        tint(self.chev_lbl, THEME.p.text_muted)
        self.chev_lbl.setFixedWidth(14)
        top.addWidget(self.chev_lbl)

        ico = QLabel(GLYPH["clock"] if t == "wait" else
                     GLYPH["brush"] if t == "python" else GLYPH["apps"])
        ico.setFont(glyph_font(9))
        ico.setFixedSize(24, 24)
        ico.setAlignment(Qt.AlignCenter)
        ico.setProperty("_fg_key", "accent")
        tint(ico, THEME.p.accent)
        ico.setProperty("_auto_ui", "soft_accent")
        ico.setStyleSheet(f"background:{rgba(THEME.p.accent, 0.12)};border-radius:6px;")
        top.addWidget(ico)

        self.name_lbl = ElideLabel(self.prog_name or "（未命名）")
        fn = QFont("Microsoft YaHei UI")
        fn.setPixelSize(13)
        fn.setWeight(QFont.DemiBold)
        self.name_lbl.setFont(fn)
        self.name_lbl.setProperty("_fg_key", "text")
        tint(self.name_lbl, THEME.p.text)
        self.name_lbl.setToolTip(self.prog_name)
        top.addWidget(self.name_lbl, 1)

        # 最近日常检查结果胶囊（按游戏名匹配 history）
        self.daily_lbl = _Badge("未检查", "text_muted")
        top.addWidget(self.daily_lbl)

        tag = {"exe": "程序", "python": "脚本", "bat": "批处理"}.get(t, t)
        self.type_lbl = _Badge(tag, "warning" if t == "wait" else "accent")
        top.addWidget(self.type_lbl)

        # 常驻操作按钮：不用展开即可运行 / 编辑 / 删除
        self.btn_run = _btn("▶ 运行", ghost=True, height=26)
        self.btn_run.setToolTip("单独启动该程序（不经过脚本链）"
                                if t != "wait" else "等待步骤无需启动程序")
        self.btn_run.setEnabled(t != "wait")
        top.addWidget(self.btn_run)
        self.btn_edit = _IconBtn(GLYPH["edit"], "编辑")
        self.btn_del = _IconBtn(GLYPH["close"], "删除", danger=True)
        top.addWidget(self.btn_edit)
        top.addWidget(self.btn_del)
        body.addLayout(top)

        # 收起态第二行：完整路径 + 参数 + 解释器（原先要展开才看得到）
        info = path
        if args:
            info += "  ·  " + args
        if interp:
            info += "  ·  解释器 " + interp
        self.path_lbl = ElideLabel(info)
        fp = QFont("Microsoft YaHei UI")
        fp.setPixelSize(10)
        self.path_lbl.setFont(fp)
        self.path_lbl.setProperty("_fg_key", "text_muted")
        tip = path + ("\n参数：" + args if args else "") + \
              ("\n解释器：" + interp if interp else "")
        self.path_lbl.setToolTip(tip)
        tint(self.path_lbl, THEME.p.text_muted)
        sub = QHBoxLayout()
        sub.setContentsMargins(46, 0, 0, 0)
        sub.addWidget(self.path_lbl, 1)
        body.addLayout(sub)

        # 收起态第三行：最近检查 / 最近运行，消除大块空白
        self.meta_lbl = ElideLabel("")
        mf = QFont("Microsoft YaHei UI")
        mf.setPixelSize(10)
        self.meta_lbl.setFont(mf)
        self.meta_lbl.setProperty("_fg_key", "text_dim")
        tint(self.meta_lbl, THEME.p.text_dim)
        meta = QHBoxLayout()
        meta.setContentsMargins(46, 0, 0, 0)
        meta.addWidget(self.meta_lbl, 1)
        body.addLayout(meta)

        # 展开区：分行完整详情（收起时隐藏）
        self.detail_wrap = QWidget()
        dl = QVBoxLayout(self.detail_wrap)
        dl.setContentsMargins(46, 2, 0, 0)
        dl.setSpacing(4)
        self.detail_lbl = WrapLabel("")
        self.detail_lbl.setProperty("_fg_key", "text_dim")
        tint(self.detail_lbl, THEME.p.text_dim)
        dl.addWidget(self.detail_lbl)
        self.detail_wrap.setVisible(False)
        body.addWidget(self.detail_wrap)

        self.btn_edit.clicked.connect(lambda: self.edited.emit(self.prog_name))
        self.btn_del.clicked.connect(lambda: self.deleted.emit(self.prog_name))
        self.btn_run.clicked.connect(lambda: self.launched.emit(self.prog_name))
        self.set_records(daily, last_run)

    def set_records(self, daily=None, last_run=None) -> None:
        """刷新最近日常检查结果与最近脚本链运行记录（不重建整行）。"""
        self._daily = daily or None
        self._last_run = last_run or None
        d = self._daily
        badge = {"error": ("异常", "danger"),
                 "failed": ("未完成", "warning"),
                 "suspicious": ("存疑", "warning"),
                 "done": ("已完成", "success")}.get(d.get("status") if d else "",
                                                    ("未检查", "text_muted"))
        self.daily_lbl.setText(badge[0])
        self.daily_lbl.setColorKey(badge[1])
        self.daily_lbl.setToolTip(
            ("最近一次日常检查：%s %s" % (d.get("time", ""), d.get("detail", "")))
            if d else "还没有该游戏的日常检查记录")

        d_txt = ("最近检查 %s %s" % (str(d.get("time") or "")[5:16], badge[0])
                 if d else "最近检查 暂无记录")
        r = self._last_run
        st_desc = {"running": "运行中", "done": "完成", "failed": "失败",
                   "timeout": "失败", "skipped": "已跳过",
                   "cancelled": "已取消"}.get(
                       str(r.get("status") or "") if r else "", "")
        r_txt = ("最近运行 %s %s" % (r.get("time", ""), st_desc)
                 if r else "最近运行 暂无记录")
        # v1.10.35：meta 行只放短词（未完成/完成…），完整说明进 tooltip，
        # 不再出现长文案被省略/遮掩（如「日常未完成」被裁成「常未完成」）
        self.meta_lbl.setText("　·　".join((d_txt, r_txt)))
        tips = []
        if d:
            tips.append("最近检查：%s %s" % (d.get("time", ""), d.get("detail", "")))
        if r:
            src = "队列" if str(r.get("source") or "") == "queue" else "脚本链"
            try:
                att = int(r.get("attempt") or 0)
            except (TypeError, ValueError):
                att = 0
            det = str(r.get("detail") or "")
            tips.append("最近运行（%s）：%s %s%s%s" % (
                src, r.get("time", ""), st_desc,
                (" · 尝试 %d 次" % att) if att > 1 else "",
                ("\n" + det) if det else ""))
        self.meta_lbl.setToolTip("\n".join(tips) if tips else "　·　".join((d_txt, r_txt)))

        lines = []
        if self._path:
            lines.append("路径：%s" % self._path)
        if self._args:
            lines.append("参数：%s" % self._args)
        if self._interp:
            lines.append("解释器：%s" % self._interp)
        lines.append(d_txt + "　·　" + r_txt)
        self.detail_lbl.setText("\n".join(lines))

    def mouseReleaseEvent(self, e):
        # 命中操作按钮时不翻转展开态（按钮自己处理点击）
        if self._hoverable and e.button() == Qt.LeftButton:
            w = QApplication.widgetAt(e.globalPosition().toPoint())
            hit_btn = False
            while w is not None:
                if w in (self.btn_run, self.btn_edit, self.btn_del):
                    hit_btn = True
                    break
                if w is self:
                    break
                w = w.parentWidget()
            if not hit_btn:
                self._expanded = not self._expanded
                self.detail_wrap.setVisible(self._expanded)
                self.chev_lbl.setText(GLYPH["chevron_up"] if self._expanded
                                      else GLYPH["chevron_down"])
                self.update()
        super().mouseReleaseEvent(e)

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 10, 10)
        # 用全局 card_color（浅色=近白实色，深色=亮于背景的实色），与页面背景区分
        painter.fillPath(path, card_color(p, hover=self._hover))
        if self._expanded:
            painter.setPen(QPen(qc(p.accent, 0.45), 1))
        elif self._hover:
            painter.setPen(QPen(qc(p.border, 0.30), 1))
        else:
            painter.setPen(QPen(qc(p.border, 0.16), 1))
        painter.drawPath(path)
        # v1.10.36：左侧类型色条（程序=强调色 / 脚本=橙 / 批处理=绿），提升卡片层次
        t = getattr(self, "_type", "exe")
        col = (p.warning if t in ("python", "wait") else
               p.success if t == "bat" else p.accent)
        bar = QRectF(1.5, 9.0, 3.0, max(4.0, rect.height() - 18.0))
        bp = QPainterPath()
        bp.addRoundedRect(bar, 1.5, 1.5)
        painter.fillPath(bp, qc(col, 0.85))
        painter.end()


class _ProgramDialog(ThemedDialog):
    """手动添加 / 编辑程序库条目。"""

    def __init__(self, parent, taken=(), editing: dict | None = None,
                 cfg: dict | None = None):
        super().__init__(parent, "编辑程序" if editing else "添加程序", 560)
        self.taken = {str(t) for t in (taken or ()) if t}
        self.cfg = cfg
        editing = editing or {}

        # ---- 组一：基本信息 ----
        base_card = _SectionCard("基本信息", "apps", pad=14)
        self.ed_name = _line_edit("如：MAA", str(editing.get("name") or ""))
        base_card.lay.addWidget(_field("名称", self.ed_name)[0])

        trow = QHBoxLayout()
        trow.setSpacing(8)
        trow.addWidget(_label("类型", 11, "text_muted"))
        self.combo_type = ThemedCombo(
            [(t, automation.TYPE_DESC[t]) for t in automation.TYPE_CHOICES],
            str(editing.get("type") or "exe"), 130)
        trow.addWidget(self.combo_type)
        trow.addStretch(1)
        base_card.lay.addLayout(trow)

        self.ed_path = _line_edit("exe / .lnk 快捷方式 / .py / .bat",
                                  str(editing.get("path") or ""))
        prow = QHBoxLayout()
        prow.setSpacing(6)
        prow.addWidget(self.ed_path, 1)
        self.btn_edit_py = _btn("✎ 编辑", ghost=True)
        self.btn_edit_py.setToolTip("在内置编辑器中打开并修改这个 Python 脚本")
        self.btn_edit_py.clicked.connect(self._edit_py)
        prow.addWidget(self.btn_edit_py)
        pick = _btn("浏览…", ghost=True)
        pick.setFixedWidth(70)
        pick.clicked.connect(self._pick)
        prow.addWidget(pick)
        fc, _ = _field("程序 / 脚本路径", prow)
        base_card.lay.addWidget(fc)

        # Python 解释器（仅 python 类型显示；空 = 系统 PATH 里的 python.exe）
        self.interp_wrap = QWidget()
        iw = QVBoxLayout(self.interp_wrap)
        iw.setContentsMargins(0, 0, 0, 0)
        iw.setSpacing(0)
        self.ed_interp = _line_edit("python.exe 完整路径",
                                    str(editing.get("interpreter") or ""))
        iw.addWidget(_field("Python 解释器（留空 = 系统 PATH 里的 python.exe）",
                            self.ed_interp)[0])
        base_card.lay.addWidget(self.interp_wrap)

        # 游戏进程名（v1.10.13）：游戏实际跑起来的进程；模拟器进程 → 队列导入打后台
        grow = QHBoxLayout()
        grow.setSpacing(6)
        self.ed_game_process = _line_edit(
            "如 MuMuNxDevice.exe（模拟器）、YuanShen.exe（PC 游戏）；可逗号分隔多个",
            str(editing.get("game_process") or ""))
        grow.addWidget(self.ed_game_process, 1)
        if cfg is not None:
            self.btn_gp_from_chain = _btn("从链读取", ghost=True)
            self.btn_gp_from_chain.setFixedHeight(30)
            self.btn_gp_from_chain.setToolTip(
                "从脚本链步骤的「游戏进程名」判定字段读取（按路径/名称匹配本程序）")
            self.btn_gp_from_chain.clicked.connect(self._gp_from_chain)
            grow.addWidget(self.btn_gp_from_chain)
        base_card.lay.addWidget(_field("游戏进程名（可选）", grow)[0])
        base_card.lay.addWidget(_label(
            "填游戏实际运行的进程名（模拟器游戏填 MuMuNxDevice.exe 这类模拟器进程，"
            "PC 游戏填游戏进程）。「从程序库导入」队列执行时按内置模拟器名单自动判定"
            "运行状态：模拟器进程 → 后台可并发；其余或未填 → 前台逐个运行。"
            "点「从链读取」可自动从脚本链步骤里读取。", 10, "text_muted", wrap=True))
        # 编辑已有条目且未填时，自动从链预填一次
        if cfg is not None and editing and \
                not str(editing.get("game_process") or "").strip():
            inferred = automation.infer_game_processes(cfg).get(
                str(editing.get("name") or "").strip(), "")
            if inferred:
                self.ed_game_process.setText(inferred)
        self.body.addWidget(base_card)

        # ---- 组二：启动参数 ----
        args_card = _SectionCard("启动参数", "rocket", "可选 · 支持自动读取", pad=14)
        self.ed_args = _line_edit("如：--minimized；留空可点「自动读取」",
                                  str(editing.get("args") or ""))
        arow = QHBoxLayout()
        arow.setSpacing(6)
        arow.addWidget(self.ed_args, 1)
        self.btn_auto_args = _btn("自动读取", ghost=True)
        self.btn_auto_args.setFixedWidth(86)
        self.btn_auto_args.clicked.connect(self._auto_args)
        arow.addWidget(self.btn_auto_args)
        ac, _ = _field("启动程序的命令行参数", arow)
        args_card.lay.addWidget(ac)
        args_card.lay.addWidget(_label(
            "点「自动读取」识别 MFAAvalonia / MFW / BetterGI / 三月七 / 一条龙等程序的配置，"
            "自动填出「启动即开工」的参数；浏览选文件时也会尝试自动填入。",
            10, "text_muted", wrap=True))
        self.body.addWidget(args_card)

        self.lbl_err = _label("", 11, "danger", wrap=True)
        self.body.addWidget(self.lbl_err)
        self.add_footer()
        self.combo_type.changed.connect(lambda _k: self._sync_interp())
        self._sync_interp()
        self.ed_path.textChanged.connect(self._sync_py_btn)
        self._sync_py_btn()

    def _sync_interp(self) -> None:
        self.interp_wrap.setVisible(self.combo_type.value() == "python")

    def _auto_args(self) -> None:
        """读自动化程序自己的配置（实例名 / config-id / 一条龙配置），填出参数。"""
        args = automation.detect_args_for(self.ed_path.text().strip())
        if args:
            self.ed_args.setText(args)
            self.lbl_err.setProperty("_fg_key", "text_muted")
            tint(self.lbl_err, THEME.p.text_muted)
            self.lbl_err.setText("已按程序配置填入参数，可再手动微调")
        else:
            self.lbl_err.setProperty("_fg_key", "danger")
            tint(self.lbl_err, THEME.p.danger)
            self.lbl_err.setText("没认出这个程序的配置（支持 MFAAvalonia / MFW / BetterGI / 三月七 / 一条龙）")

    def _pick(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择程序或脚本", "",
            "程序/脚本 (*.exe *.lnk *.py *.bat *.cmd);;所有文件 (*.*)")
        if not path:
            return
        self.ed_path.setText(path)
        t = automation.type_of_path(path)
        if t:
            self.combo_type.set_value(t)
        # 浏览后自动尝试读参数（读到了就填，读不到不动）
        auto = automation.detect_args_for(path)
        if auto and not self.ed_args.text().strip():
            self.ed_args.setText(auto)

    def _gp_from_chain(self) -> None:
        """从脚本链读取本程序的游戏进程名（按名称匹配，v1.10.13）。"""
        if self.cfg is None:
            return
        gp = automation.infer_game_processes(self.cfg).get(
            self.ed_name.text().strip(), "")
        if gp:
            self.ed_game_process.setText(gp)
            self.lbl_err.setProperty("_fg_key", "text_muted")
            tint(self.lbl_err, THEME.p.text_muted)
            self.lbl_err.setText("已从脚本链读取游戏进程名：%s" % gp)
        else:
            self.lbl_err.setProperty("_fg_key", "danger")
            tint(self.lbl_err, THEME.p.danger)
            self.lbl_err.setText(
                "脚本链里没有匹配「%s」且填了「游戏进程名」的步骤；"
                "请手动填写，或先在链步骤里补上" % self.ed_name.text().strip())

    def _sync_py_btn(self) -> None:
        """路径是 Python 脚本时显示「✎ 编辑」（v1.10.11）。"""
        low = self.ed_path.text().strip().lower()
        self.btn_edit_py.setVisible(bool(low) and low.endswith((".py", ".pyw")))

    def _edit_py(self) -> None:
        path = self.ed_path.text().strip()
        if path:
            from py_editor import open_py_editor
            open_py_editor(path, self.window())

    def accept(self) -> None:
        name = self.ed_name.text().strip()
        path = self.ed_path.text().strip()
        if not name:
            self.lbl_err.setText("请填写程序名称")
            return
        if not path:
            self.lbl_err.setText("请填写程序路径，或点「浏览…」选择")
            return
        if name in self.taken:
            self.lbl_err.setText("已存在同名程序「%s」，请换一个名称" % name)
            return
        super().accept()

    def value(self) -> dict:
        return {"name": self.ed_name.text().strip(),
                "path": self.ed_path.text().strip(),
                "args": self.ed_args.text().strip(),
                "type": self.combo_type.value(),
                "interpreter": self.ed_interp.text().strip(),
                "game_process": self.ed_game_process.text().strip()}


class _ProgImportDialog(ThemedDialog):
    """从游戏列表导入程序：列出 importable_games，勾选后批量 upsert。

    候选多时分页浏览（每页 10 行）；勾选状态跨页保留。"""

    PAGE_SIZE = 10

    def __init__(self, parent, cands):
        super().__init__(parent, "从游戏列表导入程序", 580)
        self._cands = list(cands)
        self._page = 0
        self._pages = max(1, (len(self._cands) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self._checks: dict[int, ToggleSwitch] = {}   # 全量索引 → 开关（跨页保留勾选）
        self.body.addWidget(_label(
            "只列出目录存在且能探测到主程序 exe 的游戏；已移除 / 已排除的不在此列。"
            "同名程序会覆盖程序库里的旧条目。",
            11, "text_muted", wrap=True))

        if not self._cands:
            self.body.addWidget(_EmptyState(
                "folder", "暂时没有可导入的程序",
                "请先在「游戏列表」页确认游戏目录已填写且存在"
                "（目录里有 exe 才能自动探测主程序）。"))
        else:
            self.list_holder = QWidget()
            self.list_lay = QVBoxLayout(self.list_holder)
            self.list_lay.setContentsMargins(0, 0, 0, 0)
            self.list_lay.setSpacing(7)
            self.body.addWidget(self.list_holder)

            # 翻页行：全选当前页 | 页码提示 | 上一页/下一页
            nav_card = _SectionCard("", pad=9)
            nav = QHBoxLayout()
            nav.setSpacing(8)
            self.btn_page_all = _btn("全选本页", ghost=True, height=28)
            self.btn_page_all.clicked.connect(self._toggle_page)
            nav.addWidget(self.btn_page_all)
            self.lbl_page = _label("", 11, "text_muted")
            nav.addWidget(self.lbl_page, 1)
            self.btn_prev = _btn("‹ 上一页", ghost=True, height=28)
            self.btn_prev.clicked.connect(lambda: self._turn(-1))
            nav.addWidget(self.btn_prev)
            self.btn_next = _btn("下一页 ›", ghost=True, height=28)
            self.btn_next.clicked.connect(lambda: self._turn(1))
            nav.addWidget(self.btn_next)
            nav_card.lay.addLayout(nav)
            self.body.addWidget(nav_card)

            self.lbl_hint = _label("", 11, "text_muted")
            self.body.addWidget(self.lbl_hint)
            self._fill_page()
        self.add_footer(ok_text="导入所选")

    def _page_slice(self) -> range:
        start = self._page * self.PAGE_SIZE
        return range(start, min(start + self.PAGE_SIZE, len(self._cands)))

    def _fill_page(self) -> None:
        # 清空当前页控件（先 hide 再 deleteLater，避免残影）
        while self.list_lay.count():
            item = self.list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        for i in self._page_slice():
            g = self._cands[i]
            row = _SectionCard("", pad=9)
            rl = QHBoxLayout()
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(10)
            sw = ToggleSwitch(self._checks[i].isChecked() if i in self._checks else True)
            sw.toggled.connect(self._sync)
            self._checks[i] = sw
            rl.addWidget(sw)
            ico = QLabel(GLYPH["apps"])
            ico.setFont(glyph_font(9))
            ico.setFixedSize(22, 22)
            ico.setAlignment(Qt.AlignCenter)
            ico.setProperty("_fg_key", "accent")
            tint(ico, THEME.p.accent)
            ico.setProperty("_auto_ui", "soft_accent")
            ico.setStyleSheet(f"background:{rgba(THEME.p.accent, 0.12)};border-radius:6px;")
            rl.addWidget(ico)
            colw = QVBoxLayout()
            colw.setSpacing(2)
            colw.addWidget(_label(g.name, 12, "text", bold=True))
            sub = g.exe or "未探测到主 exe（不会被导入）"
            subl = ElideLabel(sub)
            fs = QFont("Microsoft YaHei UI")
            fs.setPixelSize(10)
            subl.setFont(fs)
            subl.setProperty("_fg_key", "text_muted")
            subl.setToolTip(g.exe or "")
            tint(subl, THEME.p.text_muted)
            colw.addWidget(subl)
            rl.addLayout(colw, 1)
            if not g.exe:
                rl.addWidget(_Badge("无法探测", "warning"))
            row.lay.addLayout(rl)
            self.list_lay.addWidget(row)
        if len(self._cands) <= self.PAGE_SIZE:
            self.btn_prev.setVisible(False)
            self.btn_next.setVisible(False)
            self.btn_page_all.setVisible(False)
            self.lbl_page.setText("")
        else:
            self.lbl_page.setText("第 %d/%d 页 · 共 %d 项"
                                  % (self._page + 1, self._pages, len(self._cands)))
            self.btn_prev.setEnabled(self._page > 0)
            self.btn_next.setEnabled(self._page < self._pages - 1)
            self.btn_page_all.setText("全选本页" if not self._page_all_checked() else "取消本页")
        self._sync()

    def _page_all_checked(self) -> bool:
        return all(self._checks[i].isChecked() for i in self._page_slice())

    def _toggle_page(self) -> None:
        target = not self._page_all_checked()
        for i in self._page_slice():
            self._checks[i].setChecked(target)
        self._sync()

    def _turn(self, delta: int) -> None:
        self._page = max(0, min(self._pages - 1, self._page + delta))
        self._fill_page()

    def _sync(self) -> None:
        n = self._checked_count()
        if hasattr(self, "lbl_hint"):
            self.lbl_hint.setText("已选 %d 个程序（跨页保留勾选）" % n)
        if hasattr(self, "btn_page_all") and len(self._cands) > self.PAGE_SIZE:
            self.btn_page_all.setText("全选本页" if not self._page_all_checked() else "取消本页")
        for b in self.findChildren(QPushButton):
            if b.objectName() == "primary":
                b.setEnabled(n > 0)

    def _checked_count(self) -> int:
        return sum(1 for sw in self._checks.values() if sw.isChecked())

    def selected(self) -> list[dict]:
        out = []
        for i, sw in sorted(self._checks.items()):
            if not sw.isChecked():
                continue
            g = self._cands[i]
            out.append({"name": g.name, "path": g.exe})
        return out


# ============================================================ 自动化页


class AutomationPage(QWidget):
    """脚本链页（v1.10.10 精简）：步骤编排挪进独立大窗，本页留运行控制与概览。

    程序库、运行日志已拆分为独立页面；步骤编排点「打开编排器」进大窗操作。
    """

    config_changed = Signal()
    run_requested = Signal()
    resume_requested = Signal()
    stop_requested = Signal()
    open_editor_requested = Signal()   # 打开链编排大窗
    toast_msg = Signal(str)
    open_logs_requested = Signal()

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._current_index = 0
        self._running = False
        self._btn_resume_wanted = False
        self._build_ui()
        self.reload()

    # ---------- 结构 ----------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(12)

        # 顶栏：运行控制（编排在大窗进行）
        ico = QLabel(GLYPH["rocket"])
        ico.setFont(glyph_font(13))
        ico.setFixedSize(34, 34)
        ico.setAlignment(Qt.AlignCenter)
        ico.setProperty("_fg_key", "accent")
        tint(ico, THEME.p.accent)
        ico.setProperty("_auto_ui", "soft_accent")
        ico.setStyleSheet(f"background:{rgba(THEME.p.accent, 0.13)};border-radius:10px;")
        head_row = QHBoxLayout()
        head_row.setSpacing(10)
        head_row.addWidget(ico)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_col.addWidget(_label("脚本链", 16, "text", bold=True))
        title_col.addWidget(_label(
            "步骤编排请在下方点「打开编排器」；支持拖拽排序、断点续跑与定时触发。",
            11, "text_muted", wrap=True))
        head_row.addLayout(title_col, 1)
        self.btn_editor = _btn("打开编排器", primary=True)
        self.btn_editor.clicked.connect(self.open_editor_requested.emit)
        head_row.addWidget(self.btn_editor)
        root.addLayout(head_row)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(14)
        self._build_chains_ui(body)
        root.addLayout(body, 1)

    # ---------- 结构：链列表 + 当前链概览 ----------
    def _build_chains_ui(self, outer: QHBoxLayout) -> None:
        # 左：链列表分组卡
        left_card = _SectionCard("脚本链", "rocket", parent=None, pad=14)
        left_card.setFixedWidth(276)
        self.chain_count_badge = _Badge("0 条", "accent")
        left_card.head_row.addWidget(self.chain_count_badge)

        self.chain_list = QWidget()
        self.chain_lay = QVBoxLayout(self.chain_list)
        self.chain_lay.setContentsMargins(0, 0, 0, 0)
        self.chain_lay.setSpacing(8)
        self.chain_lay.addStretch(1)
        self.chain_scroll = self._wrap_scroll(self.chain_list)
        left_card.lay.addWidget(self.chain_scroll, 1)

        brow = QHBoxLayout()
        brow.setSpacing(6)
        self.btn_add_chain = _btn("＋ 新建链", primary=True, height=36)
        self.btn_add_chain.clicked.connect(self._add_chain)
        brow.addWidget(self.btn_add_chain, 1)
        self.btn_rename_chain = _IconBtn(GLYPH["edit"], "重命名当前链")
        self.btn_rename_chain.clicked.connect(self._rename_chain)
        brow.addWidget(self.btn_rename_chain)
        self.btn_del_chain = _IconBtn(GLYPH["delete"], "删除当前链", danger=True)
        self.btn_del_chain.clicked.connect(self._del_chain)
        brow.addWidget(self.btn_del_chain)
        left_card.lay.addLayout(brow)
        outer.addWidget(left_card)

        # 右：当前链概览（紧凑；步骤明细在编排大窗里看）
        right_w = QWidget()
        rl = QVBoxLayout(right_w)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(12)

        info_card = _SectionCard("", pad=16)
        irow = QHBoxLayout()
        irow.setSpacing(10)
        self.title_lbl = _label("", 18, "text", bold=True)
        irow.addWidget(self.title_lbl, 1)
        self.summary_lbl = _Badge("", "text_dim")
        irow.addWidget(self.summary_lbl)
        self.btn_chain_settings = _btn("本链设置", ghost=True)
        self.btn_chain_settings.clicked.connect(self._open_chain_settings)
        irow.addWidget(self.btn_chain_settings)
        self.btn_sched = _btn("定时与通知", ghost=True)
        self.btn_sched.clicked.connect(self._open_sched)
        irow.addWidget(self.btn_sched)
        info_card.lay.addLayout(irow)

        srow = QHBoxLayout()
        srow.setSpacing(8)
        self.status_dot = QLabel("●")
        self.status_dot.setFixedWidth(12)
        self.status_dot.setProperty("_fg_key", "accent")
        tint(self.status_dot, THEME.p.accent)
        srow.addWidget(self.status_dot)
        self.status_lbl = _label("", 11, "text_muted", wrap=True)
        srow.addWidget(self.status_lbl, 1)
        self.btn_resume = _btn("从断点继续", ghost=True)
        self.btn_resume.clicked.connect(self.resume_requested.emit)
        self.btn_resume.setVisible(False)
        srow.addWidget(self.btn_resume)
        self.btn_run = _btn("▶  运行", primary=True)
        self.btn_run.clicked.connect(self.run_requested.emit)
        srow.addWidget(self.btn_run)
        self.btn_stop = _btn("■  停止", danger=True)
        self.btn_stop.clicked.connect(self.stop_requested.emit)
        self.btn_stop.setVisible(False)
        srow.addWidget(self.btn_stop)
        info_card.lay.addLayout(srow)

        self.relay_lbl = _label("", 11, "text_dim", wrap=True)
        self.relay_lbl.setProperty("_fg_key", "text_dim")
        info_card.lay.addWidget(self.relay_lbl)

        # 步骤速览（只读摘要，一行一步；编辑进编排器）
        self.steps_summary = QPlainTextEdit()
        self.steps_summary.setReadOnly(True)
        self.steps_summary.setProperty("_auto_ui", "log_box")
        _restyle_log_box(self.steps_summary)
        sf = QFont("Microsoft YaHei UI")
        sf.setPixelSize(11)
        self.steps_summary.setFont(sf)
        info_card.lay.addWidget(self.steps_summary, 1)
        rl.addWidget(info_card, 1)

        outer.addWidget(right_w, 1)

    def _wrap_scroll(self, inner: QWidget) -> QScrollArea:
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sc.setWidget(inner)
        return sc

    # ---------- 数据 ----------
    def automation(self) -> dict:
        return automation.automation_cfg(self.cfg)

    def chains(self) -> list[dict]:
        return self.automation().setdefault("chains", [])

    def current_chain(self) -> dict | None:
        chains = self.chains()
        if not chains:
            return None
        self._current_index = max(0, min(self._current_index, len(chains) - 1))
        return chains[self._current_index]

    def save(self) -> None:
        core.save_config(self.cfg)
        self.config_changed.emit()

    # ---------- 刷新 ----------
    def reload(self) -> None:
        """重建左侧链列表与右侧概览（保存 / 切换 / 运行中状态变化时调用）。"""
        chains = self.chains()
        if chains:
            self._current_index = max(0, min(self._current_index, len(chains) - 1))
        else:
            self._current_index = 0
        self.chain_count_badge.setText("%d 条" % len(chains))

        # 左侧链列表
        while self.chain_lay.count():
            item = self.chain_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        st = automation.load_state()
        pending_chain, pending_idx = automation.pending_resume()
        for i, c in enumerate(chains):
            name = str(c.get("name") or "未命名链")
            row = ChainRow(i, name, i == self._current_index,
                           c.get("name") == pending_chain and pending_idx >= 0)
            row.picked.connect(self._select_chain)
            self.chain_lay.addWidget(row)
        self.chain_lay.addStretch(1)

        # 右侧概览（紧凑速览；无编辑卡片）
        c = self.current_chain()
        if c is None:
            self.title_lbl.setText("还没有脚本链")
            self.status_lbl.setText("")
            self.relay_lbl.setText("")
            self.steps_summary.setPlainText("")
            self.steps_summary.setVisible(False)
            self.summary_lbl.setText("")
            self.summary_lbl.setVisible(False)
            self.status_dot.setProperty("_fg_key", "text_muted")
            tint(self.status_dot, THEME.p.text_muted)
            self._btn_resume_wanted = False
            self._sync_buttons()
            return
        self.title_lbl.setText(str(c.get("name") or "未命名链"))
        self.relay_lbl.setText("启动前：%s   ｜   结束后：%s"
                               % (chain_relay.pre_action_desc(c),
                                  chain_relay.post_action_desc(c)))
        steps = c.get("steps") or []
        n_enabled = sum(1 for d in steps if isinstance(d, dict) and d.get("enabled", True))
        if steps:
            self.summary_lbl.setText("共 %d 步 · 启用 %d 步" % (len(steps), n_enabled))
            self.summary_lbl.setVisible(True)
        else:
            self.summary_lbl.setText("")
            self.summary_lbl.setVisible(False)

        # 只读步骤速览：一行一步（编号 + 名称 + 判定/等待摘要）
        lines = []
        for i, d in enumerate(steps):
            s = automation.ScriptStep.from_dict(d)
            mark = "→" if s.enabled else "×"
            lines.append("%02d %s %s" % (i + 1, mark, self._step_summary(s)))
        self.steps_summary.setPlainText(
            "\n".join(lines) if lines else
            "这条链还没有步骤；点「打开编排器」添加第一步。")
        self.steps_summary.setVisible(True)

        same_chain = st.get("chain") == c.get("name")
        step_states = (st.get("step_states")
                       if same_chain and isinstance(st.get("step_states"), list) else [])
        n_done = sum(1 for ss in step_states[:len(steps)]
                     if isinstance(ss, dict)
                     and ss.get("status") in ("done", "timeout", "skipped"))
        running_now = any(isinstance(ss, dict) and ss.get("status") == "running"
                          for ss in step_states[:len(steps)])

        pending = (c.get("name") == pending_chain and pending_idx >= 0
                   and pending_idx < len(steps))
        self._btn_resume_wanted = bool(pending) and not self._running
        if self._running:
            self.status_dot.setProperty("_fg_key", "accent")
            tint(self.status_dot, THEME.p.accent)
            if running_now:
                cur = next((i for i, ss in enumerate(step_states[:len(steps)])
                            if isinstance(ss, dict) and ss.get("status") == "running"), None)
                if cur is not None:
                    s = automation.ScriptStep.from_dict(steps[cur])
                    self.status_lbl.setText(
                        "正在运行第 %d 步「%s」…（已完成 %d/%d）"
                        % (cur + 1, s.name or "?", n_done, len(steps)))
                else:
                    self.status_lbl.setText("正在运行…")
            else:
                self.status_lbl.setText("正在运行…")
        elif pending:
            self.status_dot.setProperty("_fg_key", "warning")
            tint(self.status_dot, THEME.p.warning)
            self.status_lbl.setText(
                "上次运行在步骤 %d「%s」处中断（已完成 %d/%d），可点「从断点继续」。"
                % (pending_idx + 1,
                   automation.ScriptStep.from_dict(steps[pending_idx]).name or "?",
                   n_done, len(steps)))
        else:
            self.status_dot.setProperty("_fg_key", "success")
            tint(self.status_dot, THEME.p.success)
            self.status_lbl.setText(
                "就绪：点「运行」按顺序执行这条链；执行窗口会实时显示每步状态。")
        self._sync_buttons()

    @staticmethod
    def _step_summary(s: automation.ScriptStep) -> str:
        """速览行摘要：名称 + 判定/等待 + 超时/停用标记。"""
        name = s.name or ("等待" if s.is_wait() else os.path.basename(s.path) or "（未命名）")
        if s.is_wait():
            body = automation.wait_step_desc(s)
        else:
            body = "判定：" + s.finish_desc()
            if s.timeout_minutes > 0:
                body += " · 超时 %s" % automation.timeout_desc(s.timeout_minutes)
        tag = "" if s.enabled else " · 已停用"
        return "%s — %s%s" % (name, body, tag)

    def _sync_buttons(self) -> None:
        has_chain = bool(self.chains())
        self.btn_run.setVisible(not self._running)
        self.btn_run.setEnabled(has_chain)
        self.btn_sched.setEnabled(not self._running)
        self.btn_chain_settings.setEnabled(has_chain and not self._running)
        self.btn_stop.setVisible(self._running)
        self.btn_resume.setVisible(self._btn_resume_wanted)
        self.btn_add_chain.setEnabled(not self._running)
        self.btn_rename_chain.setEnabled(has_chain and not self._running)
        self.btn_del_chain.setEnabled(has_chain and len(self.chains()) > 1 and not self._running)
        self.btn_editor.setEnabled(not self._running)

    def _select_chain(self, index: int) -> None:
        if self._running:
            return
        self._current_index = index
        self.reload()

    # ---------- 链管理 ----------
    def _add_chain(self) -> None:
        taken = [str(c.get("name") or "") for c in self.chains()]
        dlg = _ChainNameDialog(self.window(), taken=taken)
        if dlg.exec():
            name = dlg.value.strip()
            if not name:
                return
            self.chains().append({"name": name, "steps": []})
            self._current_index = len(self.chains()) - 1
            self.save()
            self.reload()

    def _rename_chain(self) -> None:
        c = self.current_chain()
        if not c:
            return
        old = str(c.get("name") or "")
        taken = [str(x.get("name") or "") for x in self.chains() if x is not c]
        dlg = _ChainNameDialog(self.window(), old, taken=taken)
        if dlg.exec():
            name = dlg.value.strip()
            if name and name != old:
                c["name"] = name
                automation.update_state_chain(old, name)
                self.save()
                self.reload()

    def _del_chain(self) -> None:
        chains = self.chains()
        if len(chains) <= 1:
            return
        c = chains[self._current_index]
        name = str(c.get("name") or "")
        dlg = _ConfirmDialog(
            self.window(), "删除脚本链",
            "确定删除脚本链「%s」及其 %d 个步骤？该链的断点记录也会一并清除。"
            % (name or "未命名链", len(c.get("steps") or [])))
        if not dlg.exec():
            return
        chains.pop(self._current_index)
        automation.clear_state_for(name)
        self._current_index = min(self._current_index, len(chains) - 1)
        self.save()
        self.reload()

    # ---------- 链级设置 / 定时 ----------
    def _open_chain_settings(self) -> None:
        if self._running:
            return
        c = self.current_chain()
        if c is None:
            return
        dlg = ChainSettingsDialog(self.window(), self.cfg, c)
        if dlg.exec():
            self.save()
            self.reload()

    def _open_sched(self) -> None:
        if self._running:
            return
        dlg = AutomationSettingsDialog(self.window(), self.cfg)
        if dlg.exec():
            self.save()
            self.reload()

    # ---------- 运行时状态 ----------
    def set_running(self, running: bool) -> None:
        self._running = running
        if not running:
            self.reload()
        else:
            self._btn_resume_wanted = False
            self.reload()

    def set_status(self, text: str) -> None:
        self.status_lbl.setText(text)

    def set_step_state(self, index: int, status: str, detail: str = "") -> None:
        """运行时只读速览：仅把状态反映到状态行（不重建 UI）。"""
        self.reload()

    def refresh_theme(self) -> None:
        _restyle_auto_ui(self)
        self.reload()
