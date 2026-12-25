# -*- coding: utf-8 -*-
"""页面：自动化脚本链（移植自 OneDragon ScriptChainer）。

左侧脚本链列表 + 右侧步骤卡片列表；每一步运行、完成、失败都实时写日志
（底部实时日志框 + automation_logs/auto-日期.log），中断后可从断点继续。
"""

from __future__ import annotations

import os
import re

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy,
                               QVBoxLayout, QWidget)

from theme import (GLYPH, THEME, glyph_font, icon_font_family, qc, rgba,
                   scoped, tint)
from widgets import (Card, ElideLabel, NumberStepper, SettingGroup, ThemedCombo,
                     ToggleSwitch, WrapLabel)
from pages import ThemedDialog, retint_subtree

import automation
import core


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


def _btn(text: str, primary: bool = False, ghost: bool = False,
         danger: bool = False) -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.PointingHandCursor)
    b.setFixedHeight(32)
    p = THEME.p
    if primary:
        b.setStyleSheet(f"QPushButton{{background:{p.accent};color:#FFFFFF;border:none;"
                        f"border-radius:8px;padding:0 16px;font-weight:600;}}"
                        f"QPushButton:hover{{background:{rgba(p.accent,0.85)};}}")
    elif danger:
        b.setStyleSheet(f"QPushButton{{background:{rgba(p.danger,0.14)};color:{p.danger};border:none;"
                        f"border-radius:8px;padding:0 14px;}}"
                        f"QPushButton:hover{{background:{rgba(p.danger,0.24)};color:#FFFFFF;}}")
    elif ghost:
        b.setStyleSheet(f"QPushButton{{background:transparent;color:{p.text};"
                        f"border:1px solid {rgba(p.border,0.22)};border-radius:8px;padding:0 14px;}}"
                        f"QPushButton:hover{{background:{rgba(p.text,0.08)};}}")
    else:
        b.setStyleSheet(f"QPushButton{{background:{rgba(p.text,0.08)};color:{p.text};border:none;"
                        f"border-radius:8px;padding:0 14px;}}"
                        f"QPushButton:hover{{background:{rgba(p.text,0.13)};}}")
    return b


def _line_edit(placeholder: str = "", text: str = "") -> QLineEdit:
    e = QLineEdit(text)
    e.setPlaceholderText(placeholder)
    p = THEME.p
    e.setStyleSheet(f"QLineEdit{{background:{rgba(p.text,0.06)};"
                    f"border:1px solid {rgba(p.border,0.16)};"
                    f"border-radius:8px;color:{p.text};padding:0 10px;min-height:30px;}}"
                    f"QLineEdit:focus{{border-color:{rgba(p.accent,0.55)};}}")
    return e


# ============================================================ 对话框


class _ChainNameDialog(ThemedDialog):
    def __init__(self, parent, initial: str = "", taken=()):
        super().__init__(parent, "脚本链名称", 420)
        self.taken = {str(t) for t in (taken or ()) if t}
        self.edit = _line_edit("如：深夜日常", initial)
        self.body.addWidget(self.edit)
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
        super().__init__(parent, title, 420)
        self.body.addWidget(_label(text, 12, "text", wrap=True))
        self.add_footer(ok_text="确定")


class AutomationSettingsDialog(ThemedDialog):
    """定时触发 + 完成后动作（写回 config.json 的 automation 段）。"""

    def __init__(self, parent, cfg: dict):
        super().__init__(parent, "定时与完成后动作", 500)
        self.cfg = cfg
        a = automation.automation_cfg(cfg)

        self.body.addWidget(_label(
            "定时触发固定从第一条脚本链的头部开始运行（不受当前选中哪条链影响），"
            "每天到点只触发一次；当天错过时间的话，之后启动或定时检查仍会补跑一次。"
            "完成后动作只在该链全部步骤完成后执行。",
            11, "text_muted", wrap=True))

        srow = QHBoxLayout()
        srow.setSpacing(10)
        self.sw_sched = ToggleSwitch(bool(a.get("schedule_enabled", False)))
        srow.addWidget(self.sw_sched)
        srow.addWidget(_label("每天定时运行第一条脚本链", 12))
        srow.addStretch(1)
        self.body.addLayout(srow)

        trow = QHBoxLayout()
        trow.setSpacing(8)
        trow.addWidget(_label("定时时间", 11, "text_muted"))
        self.ed_time = _line_edit("HH:MM，如 02:00", str(a.get("schedule_time") or "02:00"))
        self.ed_time.setMaximumWidth(130)
        trow.addWidget(self.ed_time)
        trow.addWidget(_label("24 小时制", 10, "text_muted"))
        trow.addStretch(1)
        self.body.addLayout(trow)

        arow = QHBoxLayout()
        arow.setSpacing(8)
        arow.addWidget(_label("完成后动作", 11, "text_muted"))
        self.combo_action = ThemedCombo(
            [("none", "不操作"), ("shutdown", "关机"), ("sleep", "睡眠")],
            str(a.get("action_done") or "none"), 130)
        arow.addWidget(self.combo_action)
        arow.addStretch(1)
        self.body.addLayout(arow)

        drow = QHBoxLayout()
        drow.setSpacing(8)
        drow.addWidget(_label("动作前延迟", 11, "text_muted"))
        self.spin_delay = NumberStepper(
            max(10, int(a.get("shutdown_delay", 60) or 60)), 10, 600, 1, " 秒", 110)
        drow.addWidget(self.spin_delay)
        drow.addWidget(_label("延迟期间点「停止」可取消", 10, "text_muted"))
        drow.addStretch(1)
        self.body.addLayout(drow)

        self.lbl_err = _label("", 11, "danger", wrap=True)
        self.body.addWidget(self.lbl_err)
        self.add_footer()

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
        super().accept()


class StepDialog(ThemedDialog):
    """新增 / 编辑一步。"""

    def __init__(self, parent, step: automation.ScriptStep | None = None):
        super().__init__(parent, "编辑步骤" if step else "新增步骤", 580)
        self.step = step or automation.ScriptStep()

        self.body.addWidget(_label("名称", 11, "text_muted"))
        self.ed_name = _line_edit("如：原神日常", self.step.name)
        self.body.addWidget(self.ed_name)

        trow = QHBoxLayout()
        trow.setSpacing(8)
        trow.addWidget(_label("类型", 11, "text_muted"))
        self.combo_type = ThemedCombo([(t, automation.TYPE_DESC[t])
                                       for t in automation.TYPE_CHOICES],
                                      self.step.type, 130)
        trow.addWidget(self.combo_type)
        trow.addStretch(1)
        self.body.addLayout(trow)

        self.body.addWidget(_label("程序 / 脚本路径", 11, "text_muted"))
        prow = QHBoxLayout()
        prow.setSpacing(6)
        self.ed_path = _line_edit("exe / .lnk 快捷方式 / .py / .bat", self.step.path)
        prow.addWidget(self.ed_path, 1)
        pick = _btn("浏览…", ghost=True)
        pick.setFixedWidth(70)
        pick.clicked.connect(self._pick)
        prow.addWidget(pick)
        self.body.addLayout(prow)

        self.body.addWidget(_label("启动参数（可选）", 11, "text_muted"))
        self.ed_args = _line_edit("如：--debug", self.step.args)
        self.body.addWidget(self.ed_args)

        self.body.addWidget(_label("工作目录（留空 = 程序所在目录）", 11, "text_muted"))
        self.ed_workdir = _line_edit("", self.step.workdir)
        self.body.addWidget(self.ed_workdir)

        self.interp_wrap = QWidget()
        iw = QVBoxLayout(self.interp_wrap)
        iw.setContentsMargins(0, 0, 0, 0)
        iw.setSpacing(6)
        iw.addWidget(_label("解释器（Python 脚本用，留空 = 系统 python）", 11, "text_muted"))
        self.ed_interp = _line_edit("python.exe 路径", self.step.interpreter)
        iw.addWidget(self.ed_interp)
        self.body.addWidget(self.interp_wrap)

        self.body.addWidget(_label("完成判定", 11, "text_muted"))
        frow = QHBoxLayout()
        frow.setSpacing(8)
        self.combo_finish = ThemedCombo(
            [("exit", "进程退出"), ("window", "窗口关闭"), ("log", "日志标记"),
             ("fixed", "固定时长")], self.step.finish, 110)
        frow.addWidget(self.combo_finish)
        self.ed_marker = _line_edit("完成标记字符串", self.step.log_marker)
        self.ed_marker.setMaximumWidth(190)
        frow.addWidget(self.ed_marker)
        self.spin_fixed = NumberStepper(max(1, int(self.step.fixed_minutes or 10)),
                                        1, 600, 1, " 分钟", 100)
        frow.addWidget(self.spin_fixed)
        frow.addStretch(1)
        self.body.addLayout(frow)

        trow = QHBoxLayout()
        trow.setSpacing(8)
        trow.addWidget(_label("超时上限", 11, "text_muted"))
        self.spin_timeout = NumberStepper(
            int(self.step.timeout_minutes or 0), 0, 1440, 1, " 分钟", 110)
        trow.addWidget(self.spin_timeout)
        trow.addWidget(_label("0 = 不限时；超时强制结束本步并记失败", 10, "text_muted"))
        trow.addStretch(1)
        self.body.addLayout(trow)

        self.body.addWidget(_label("窗口标题关键词（窗口关闭判定 / 清理残留用）", 11, "text_muted"))
        self.ed_window = _line_edit("如：崩坏：星穹铁道", self.step.window_keyword)
        self.body.addWidget(self.ed_window)

        self.body.addWidget(_label("进程名（快捷方式启动时按进程名跟踪，逗号分隔）", 11, "text_muted"))
        self.ed_proc = _line_edit("如：Yuanshen.exe,mihoyo_launcher.exe", self.step.process_name)
        self.body.addWidget(self.ed_proc)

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
        self.body.addLayout(crow)

        self._sync_finish()
        self._sync_type()
        self.combo_finish.changed.connect(lambda _k: self._sync_finish())
        self.combo_type.changed.connect(lambda _k: self._sync_type())
        self.add_footer()

    def _sync_finish(self) -> None:
        f = self.combo_finish.value()
        self.ed_marker.setVisible(f == "log")
        self.spin_fixed.setVisible(f == "fixed")

    def _sync_type(self) -> None:
        self.interp_wrap.setVisible(self.combo_type.value() == "python")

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

    def accept(self) -> None:
        path = self.ed_path.text().strip()
        if not path and not self.ed_name.text().strip():
            return          # 名称和路径都空 → 视为取消
        self.step.name = self.ed_name.text().strip()
        self.step.type = self.combo_type.value()
        self.step.path = path
        self.step.args = self.ed_args.text().strip()
        self.step.workdir = self.ed_workdir.text().strip()
        self.step.interpreter = self.ed_interp.text().strip()
        self.step.finish = self.combo_finish.value()
        self.step.log_marker = self.ed_marker.text().strip()
        self.step.fixed_minutes = float(self.spin_fixed.value())
        self.step.timeout_minutes = float(self.spin_timeout.value())
        self.step.window_keyword = self.ed_window.text().strip()
        self.step.process_name = self.ed_proc.text().strip()
        self.step.stop_on_fail = self.chk_stop.isChecked()
        self.step.close_windows = self.chk_close.isChecked()
        super().accept()


# ============================================================ 列表条目


class ChainRow(Card):
    """脚本链列表里的一行：选中 = 淡强调底 + 左侧竖条，悬停轻微提亮。"""

    picked = Signal(int)

    def __init__(self, index: int, name: str, active: bool, pending: bool, parent=None):
        super().__init__(parent, padding=0, hover=True)
        self.index = index
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(44)
        self.clicked.connect(lambda: self.picked.emit(self.index))
        row = QHBoxLayout()
        row.setContentsMargins(14, 0, 10, 0)
        row.setSpacing(6)
        self.lay.addLayout(row)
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
            self.dot = _label("断点", 10, "warning")
            row.addWidget(self.dot)
        self._active = active

    def paintEvent(self, e):
        # 注意：QColor(rgba(...)) 不是合法颜色字符串，会被当成非法 QColor（黑），
        # 必须用 qc() 生成带 alpha 的 QColor，否则选中行整块变纯黑
        p = THEME.p
        from PySide6.QtGui import QPainter, QPainterPath, QPen
        from PySide6.QtCore import QRectF
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 10, 10)
        if self._active:
            painter.fillPath(path, qc(p.accent, 0.17))
            painter.setPen(QPen(qc(p.accent, 0.45), 1))
        elif self._hover:
            painter.fillPath(path, qc(p.text, 0.085))
            painter.setPen(QPen(qc(p.border, 0.20), 1))
        else:
            painter.fillPath(path, qc(p.text, 0.045))
            painter.setPen(QPen(qc(p.border, 0.10), 1))
        painter.drawPath(path)
        if self._active:
            bar = QRectF(rect.left() + 4, rect.top() + 10, 3, rect.height() - 20)
            painter.setPen(Qt.NoPen)
            painter.setBrush(qc(p.accent, 0.95))
            painter.drawRoundedRect(bar, 1.5, 1.5)
        painter.end()


class StepCard(Card):
    """链里的一步：序号 + 名称 + 判定描述 + 启用开关 + 上移/下移/编辑/删除。"""

    edited = Signal(int)
    removed = Signal(int)
    moved = Signal(int, int)          # (index, delta)
    toggled = Signal(int, bool)

    def __init__(self, index: int, step: automation.ScriptStep, total: int,
                 run_status: str = "", run_detail: str = "", parent=None):
        super().__init__(parent, padding=0)
        self.index = index
        self.step = step
        self._run_status = run_status or ""
        self._run_detail = run_detail or ""
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        body = QVBoxLayout()
        body.setContentsMargins(15, 11, 15, 11)
        body.setSpacing(5)
        self.lay.addLayout(body)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.idx_lbl = _label("%02d" % (index + 1), 13, "accent", bold=True)
        self.idx_lbl.setFixedWidth(22)
        top.addWidget(self.idx_lbl)
        self.name_lbl = ElideLabel("")
        fn = QFont("Microsoft YaHei UI")
        fn.setPixelSize(13)
        fn.setWeight(QFont.DemiBold)
        self.name_lbl.setFont(fn)
        self.name_lbl.setProperty("_fg_key", "text")
        tint(self.name_lbl, THEME.p.text)
        top.addWidget(self.name_lbl, 1)

        self.btn_up = self._mini_btn(GLYPH["chevron_up"], "上移")
        self.btn_down = self._mini_btn(GLYPH["chevron_down"], "下移")
        self.btn_edit = self._mini_btn(GLYPH["save"], "编辑")
        self.btn_del = self._mini_btn(GLYPH["close"], "删除", danger=True)
        self.btn_up.setEnabled(index > 0)
        self.btn_down.setEnabled(index < total - 1)
        for b in (self.btn_up, self.btn_down, self.btn_edit, self.btn_del):
            top.addWidget(b)
        self.btn_up.clicked.connect(lambda: self.moved.emit(self.index, -1))
        self.btn_down.clicked.connect(lambda: self.moved.emit(self.index, 1))
        self.btn_edit.clicked.connect(lambda: self.edited.emit(self.index))
        self.btn_del.clicked.connect(lambda: self.removed.emit(self.index))

        self.sw = ToggleSwitch(step.enabled)
        self.sw.setToolTip("启用 / 停用此步骤")
        self.sw.toggled.connect(lambda on: self.toggled.emit(self.index, on))
        top.addWidget(self.sw)
        body.addLayout(top)

        self.desc_lbl = _label("", 11, "text_muted", wrap=True)
        body.addWidget(self.desc_lbl)
        self.state_lbl = _label("", 10, "text_muted")
        self.state_lbl.setProperty("_fg_key", "text_muted")
        body.addWidget(self.state_lbl)
        self.refresh()
        self.set_run_state(self._run_status, self._run_detail)

    def _mini_btn(self, glyph: str, tip: str, danger: bool = False) -> QPushButton:
        b = QPushButton(glyph)
        b.setFont(glyph_font(10))
        b.setFixedSize(26, 26)
        b.setCursor(Qt.PointingHandCursor)
        b.setToolTip(tip)
        p = THEME.p
        # 全局 QSS 的 QWidget{font-family:…} 优先于 setFont()，图标字体必须写在
        # 控件自己的样式表里，否则 glyph 落回正文字体显示为空白（按钮看不见）
        fam = icon_font_family()
        col = p.danger if danger else p.text_muted
        hbg = rgba(p.danger, 0.14) if danger else rgba(p.text, 0.10)
        hcol = p.danger if danger else p.text
        # padding/min-height 必须归零：全局 QSS 的 QPushButton 带 4px 14px 内边距，
        # 26x26 的按钮内容区会被压成负数，图标字形整块被裁掉（空白不可见）
        b.setStyleSheet(f'QPushButton{{background:transparent;border:none;border-radius:6px;'
                        f'padding:0px;min-height:0px;font-family:"{fam}";'
                        f'font-size:11px;color:{col};}}'
                        f'QPushButton:hover{{background:{hbg};color:{hcol};}}'
                        f'QPushButton:disabled{{color:{rgba(p.text_muted, 0.52)};}}')
        return b

    def refresh(self) -> None:
        s = self.step
        self.name_lbl.setText(s.name or os.path.basename(s.path) or "（未命名步骤）")
        self.name_lbl.setToolTip(s.name or s.path or "")
        tdesc = automation.TYPE_DESC.get(s.type, s.type)
        parts = [tdesc]
        if s.args:
            parts.append("参数 " + s.args)
        parts.append("完成判定：" + s.finish_desc())
        if s.timeout_minutes > 0:
            parts.append("超时 %.0f 分钟" % s.timeout_minutes)
        if not s.enabled:
            parts.append("已停用")
        self.desc_lbl.setText(" · ".join(parts))

    _STATE_VIEW = {
        "running": ("运行中…", "accent"),
        "done": ("已完成", "success"),
        "failed": ("失败", "danger"),
        "timeout": ("超时", "danger"),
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
        else:
            view = self._STATE_VIEW.get(status)
            if view is None:
                self.state_lbl.setVisible(False)
                return
            txt, key = view
            if status in ("failed", "timeout") and detail:
                txt = "%s：%s" % (txt, detail)
            elif status in ("done", "skipped"):
                txt = "上次运行：" + txt
        self.state_lbl.setProperty("_fg_key", key)
        self.state_lbl.setText(txt)
        tint(self.state_lbl, getattr(THEME.p, key, THEME.p.text_muted))
        self.state_lbl.setVisible(True)


# ============================================================ 自动化页


class AutomationPage(QWidget):
    """自动化脚本链页。"""

    config_changed = Signal()
    run_requested = Signal()
    resume_requested = Signal()
    stop_requested = Signal()

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._current_index = 0
        self._cards: list[StepCard] = []
        self._running = False
        self._build_ui()
        self.reload()
        self._load_log_tail()

    # ---------- 结构 ----------
    def _build_ui(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 0)
        outer.setSpacing(12)

        # 左：链列表
        left_w = QWidget()
        ll = QVBoxLayout(left_w)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(8)
        left_w.setFixedWidth(236)
        ll.addWidget(SettingGroup("脚本链"))
        self.chain_list = QWidget()
        self.chain_lay = QVBoxLayout(self.chain_list)
        self.chain_lay.setContentsMargins(0, 0, 2, 0)
        self.chain_lay.setSpacing(6)
        self.chain_lay.addStretch(1)
        self.chain_scroll = self._wrap_scroll(self.chain_list)
        ll.addWidget(self.chain_scroll, 1)

        brow = QHBoxLayout()
        brow.setSpacing(6)
        self.btn_add_chain = _btn("新建链", ghost=True)
        self.btn_add_chain.clicked.connect(self._add_chain)
        self.btn_rename_chain = _btn("改名", ghost=True)
        self.btn_rename_chain.clicked.connect(self._rename_chain)
        self.btn_del_chain = _btn("删除链", ghost=True)
        self.btn_del_chain.clicked.connect(self._del_chain)
        for b in (self.btn_add_chain, self.btn_rename_chain, self.btn_del_chain):
            brow.addWidget(b)
        ll.addLayout(brow)

        # 右：当前链详情
        right_w = QWidget()
        rl = QVBoxLayout(right_w)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.title_lbl = _label("", 15, "text", bold=True)
        head.addWidget(self.title_lbl, 1)
        self.btn_sched = _btn("定时与完成后动作", ghost=True)
        self.btn_sched.clicked.connect(self._open_sched)
        head.addWidget(self.btn_sched)
        self.btn_resume = _btn("从断点继续", ghost=True)
        self.btn_resume.clicked.connect(self.resume_requested.emit)
        self.btn_resume.setVisible(False)
        head.addWidget(self.btn_resume)
        self.btn_run = _btn("▶  运行", primary=True)
        self.btn_run.clicked.connect(self.run_requested.emit)
        head.addWidget(self.btn_run)
        self.btn_stop = _btn("■  停止", danger=True)
        self.btn_stop.clicked.connect(self.stop_requested.emit)
        self.btn_stop.setVisible(False)
        head.addWidget(self.btn_stop)
        rl.addLayout(head)

        self.status_lbl = _label("", 12, "text_muted", wrap=True)
        rl.addWidget(self.status_lbl)

        self.steps_holder = QWidget()
        self.steps_lay = QVBoxLayout(self.steps_holder)
        self.steps_lay.setContentsMargins(0, 0, 0, 0)
        self.steps_lay.setSpacing(8)
        self.steps_scroll = self._wrap_scroll(self.steps_holder)
        rl.addWidget(self.steps_scroll, 1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.btn_add_step = _btn("＋ 添加步骤", ghost=True)
        self.btn_add_step.clicked.connect(self._add_step)
        foot.addWidget(self.btn_add_step)
        self.summary_lbl = _label("", 11, "text_muted")
        foot.addWidget(self.summary_lbl, 1)
        self.btn_log = _btn("打开日志目录", ghost=True)
        self.btn_log.clicked.connect(self._open_log)
        foot.addWidget(self.btn_log)
        rl.addLayout(foot)

        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setFixedHeight(140)
        self.log_box.setMaximumBlockCount(500)
        f = QFont("Consolas")
        f.setPixelSize(11)
        self.log_box.setFont(f)
        p = THEME.p
        self.log_box.setStyleSheet(
            f"QPlainTextEdit{{background:{rgba(p.text,0.05)};border:none;"
            f"border-radius:10px;color:{p.text_dim};padding:8px;}}")
        rl.addWidget(self.log_box)

        outer.addWidget(left_w)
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
        """重建左侧链列表与右侧步骤卡片（保存 / 切换 / 运行中状态变化时调用）。"""
        chains = self.chains()
        if chains:
            self._current_index = max(0, min(self._current_index, len(chains) - 1))
        else:
            self._current_index = 0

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

        # 右侧步骤列表
        c = self.current_chain()
        while self.steps_lay.count():
            item = self.steps_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._cards = []
        if c is None:
            self.title_lbl.setText("还没有脚本链")
            self.status_lbl.setText("点左下角「新建链」，再添加自动化程序步骤。")
            self.summary_lbl.setText("")
            self.btn_resume.setVisible(False)
            self._sync_buttons()
            return
        self.title_lbl.setText(str(c.get("name") or "未命名链"))
        steps = c.get("steps") or []
        if not steps:
            self.steps_lay.addWidget(_label(
                "这条链还没有步骤。点下方「添加步骤」，按顺序把要依次运行的自动化程序加进来。",
                12, "text_muted", wrap=True))
        else:
            same_chain = st.get("chain") == c.get("name")
            step_states = (st.get("step_states")
                           if same_chain and isinstance(st.get("step_states"), list) else [])
            for i, d in enumerate(steps):
                ss = (step_states[i]
                      if i < len(step_states) and isinstance(step_states[i], dict) else {})
                card = StepCard(i, automation.ScriptStep.from_dict(d), len(steps),
                                run_status=str(ss.get("status") or ""),
                                run_detail=str(ss.get("detail") or ""))
                card.edited.connect(self._edit_step)
                card.removed.connect(self._remove_step)
                card.moved.connect(self._move_step)
                card.toggled.connect(self._toggle_step)
                self.steps_lay.addWidget(card)
                self._cards.append(card)
        self.steps_lay.addStretch(1)

        n_enabled = sum(1 for d in steps if isinstance(d, dict) and d.get("enabled", True))
        self.summary_lbl.setText("共 %d 步（启用 %d 步）" % (len(steps), n_enabled))

        pending = (c.get("name") == pending_chain and pending_idx >= 0
                   and pending_idx < len(steps))
        self.btn_resume.setVisible(bool(pending) and not self._running)
        if pending and not self._running:
            self.status_lbl.setText(
                "上次运行在步骤 %d「%s」处中断，可点「从断点继续」跳过已完成的步骤。"
                % (pending_idx + 1,
                   automation.ScriptStep.from_dict(steps[pending_idx]).name or "?"))
        elif not self._running:
            self.status_lbl.setText("就绪：点「运行」按顺序执行这条链，每一步都会写入日志。")
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        has_chain = bool(self.chains())
        self.btn_run.setVisible(not self._running)
        self.btn_run.setEnabled(has_chain)
        self.btn_sched.setEnabled(not self._running)
        self.btn_stop.setVisible(self._running)
        self.btn_add_step.setEnabled(has_chain and not self._running)
        self.btn_add_chain.setEnabled(not self._running)
        self.btn_rename_chain.setEnabled(has_chain and not self._running)
        self.btn_del_chain.setEnabled(has_chain and len(self.chains()) > 1 and not self._running)
        for card in self._cards:
            card.setEnabled(not self._running)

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

    # ---------- 定时 / 完成后动作 ----------
    def _open_sched(self) -> None:
        if self._running:
            return
        dlg = AutomationSettingsDialog(self.window(), self.cfg)
        if dlg.exec():
            self.save()
            self.reload()

    # ---------- 步骤管理 ----------
    def _add_step(self) -> None:
        c = self.current_chain()
        if c is None:
            return
        dlg = StepDialog(self.window())
        if dlg.exec():
            c.setdefault("steps", []).append(dlg.step.to_dict())
            self.save()
            self.reload()

    def _edit_step(self, idx: int) -> None:
        c = self.current_chain()
        if not c:
            return
        steps = c.setdefault("steps", [])
        if not (0 <= idx < len(steps)):
            return
        dlg = StepDialog(self.window(), automation.ScriptStep.from_dict(steps[idx]))
        if dlg.exec():
            steps[idx] = dlg.step.to_dict()
            self.save()
            self.reload()

    def _remove_step(self, idx: int) -> None:
        c = self.current_chain()
        if not c:
            return
        steps = c.setdefault("steps", [])
        if 0 <= idx < len(steps):
            steps.pop(idx)
            self.save()
            self.reload()

    def _move_step(self, idx: int, delta: int) -> None:
        c = self.current_chain()
        if not c:
            return
        steps = c.setdefault("steps", [])
        j = idx + delta
        if 0 <= idx < len(steps) and 0 <= j < len(steps):
            steps[idx], steps[j] = steps[j], steps[idx]
            self.save()
            self.reload()

    def _toggle_step(self, idx: int, on: bool) -> None:
        c = self.current_chain()
        if not c:
            return
        steps = c.setdefault("steps", [])
        if 0 <= idx < len(steps):
            steps[idx]["enabled"] = bool(on)
            self.save()
            self.reload()

    # ---------- 运行时状态 ----------
    def set_running(self, running: bool) -> None:
        self._running = running
        if not running:
            self.reload()
        else:
            self.btn_resume.setVisible(False)
            for card in self._cards:
                card.setEnabled(False)
            self._sync_buttons()

    def set_status(self, text: str) -> None:
        self.status_lbl.setText(text)

    def set_step_state(self, index: int, status: str, detail: str = "") -> None:
        if 0 <= index < len(self._cards):
            self._cards[index].set_run_state(status, detail)

    def append_log(self, line: str) -> None:
        self.log_box.appendPlainText(line)
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _load_log_tail(self) -> None:
        """启动时把当天日志文件的末尾载入日志框，中断后能直接看到上次进度。"""
        p = automation.log.today_file()
        try:
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-120:]
                self.log_box.setPlainText("".join(lines).rstrip())
                self.log_box.verticalScrollBar().setValue(
                    self.log_box.verticalScrollBar().maximum())
        except OSError:
            pass

    def _open_log(self) -> None:
        core.open_in_explorer(automation.log.log_dir())

    def refresh_theme(self) -> None:
        retint_subtree(self)
        p = THEME.p
        self.log_box.setStyleSheet(
            f"QPlainTextEdit{{background:{rgba(p.text,0.05)};border:none;"
            f"border-radius:10px;color:{p.text_dim};padding:8px;}}")
        self.reload()
