# -*- coding: utf-8 -*-
"""程序库页面共用组件：卡片行、程序编辑/导入对话框与通用样式工具。"""

from __future__ import annotations

from PySide6.QtCore import Qt, QThread, QRectF, Signal
from PySide6.QtGui import QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QHBoxLayout,
                               QLabel, QLayout, QLineEdit,
                               QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

from theme import (GLYPH, THEME, card_color, glyph_font, icon_font_family,
                   qc, rgba, tint)
from widgets import (Card, ElideLabel, GameRow,
                     ThemedCombo, ToggleSwitch, WrapLabel)
from pages import ThemedDialog, retint_subtree

import automation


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


class _ConfirmDialog(ThemedDialog):
    """自动化页的轻量确认框（与队列页同一交互样式：确定 / 取消）。"""

    def __init__(self, parent, title: str, text: str):
        super().__init__(parent, title, 440)
        card = _SectionCard("", pad=14)
        card.lay.addWidget(_label(text, 12, "text", wrap=True))
        self.body.addWidget(card)
        self.add_footer(ok_text="确定")


class ProgramRow(Card):
    """程序库列表里的一行（v1.10.5 充实版）。

    收起态即展示：名称 / 类型 / 最近日常检查结果 / 完整路径与参数 / 最近运行记录 /
    常驻「运行·编辑·删除」按钮；点击卡片再展开分行详情。卡片用 card_color
    实色底，与背景区分。
    """

    edited = Signal(str)      # 程序名
    deleted = Signal(str)     # 程序名
    launched = Signal(str)    # 程序名（单独启动）

    def __init__(self, prog: dict, parent=None, daily=None, last_run=None, game=None):
        super().__init__(parent, padding=0, hover=True)
        self.prog_name = str(prog.get("name") or "")
        self._path = str(prog.get("path") or "")
        self._args = str(prog.get("args") or "")
        self._interp = str(prog.get("interpreter") or "")
        self._expanded = False
        self.setCursor(Qt.PointingHandCursor)
        body = QVBoxLayout()
        body.setContentsMargins(16, 12, 14, 12)
        body.setSpacing(6)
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

        # 最近日常检查结果胶囊（与游戏列表同一口径）
        self.daily_lbl = _Badge("未检查", "text_muted")
        top.addWidget(self.daily_lbl)
        self.error_lbl = _Badge("", "danger")
        self.error_lbl.setVisible(False)
        top.addWidget(self.error_lbl)

        tag = {"exe": "程序", "python": "脚本", "bat": "批处理"}.get(t, t)
        self.type_lbl = _Badge(tag, "warning" if t == "wait" else "accent")
        top.addWidget(self.type_lbl)

        # v1.10.56：高/低优先级胶囊（中优先级为默认，不占视觉空间）
        prio = automation.norm_priority(prog.get("priority"))
        self.prio_lbl = _Badge(
            "高优先" if prio == "high" else "低优先" if prio == "low" else "",
            "success" if prio == "high" else "text_muted")
        self.prio_lbl.setVisible(prio != "medium")
        self.prio_lbl.setToolTip(
            "队列优先级（高/中/低）：低优先级仅当没有高/中程序可执行时才启动")
        top.addWidget(self.prio_lbl)

        # 常驻操作按钮：不用展开即可运行 / 编辑 / 删除；
        # 统一为 26px mini 图标按钮（同一语义统一图标形态），删除红色 + 确认弹窗
        self.btn_run = _IconBtn(GLYPH["play"],
                                "单独启动该程序" if t != "wait"
                                else "等待步骤无需启动程序")
        self.btn_run.setEnabled(t != "wait")
        top.addWidget(self.btn_run)
        self.btn_edit = _IconBtn(GLYPH["edit"], "编辑")
        self.btn_del = _IconBtn(GLYPH["delete"], "删除（有确认）", danger=True)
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
        sub.setContentsMargins(48, 0, 0, 0)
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
        meta.setContentsMargins(48, 0, 0, 0)
        meta.addWidget(self.meta_lbl, 1)
        body.addLayout(meta)

        # 展开区：分行完整详情（收起时隐藏）
        self.detail_wrap = QWidget()
        dl = QVBoxLayout(self.detail_wrap)
        dl.setContentsMargins(48, 2, 0, 0)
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
        self.set_records(daily, last_run, game=game)

    def set_records(self, daily=None, last_run=None, game=None) -> None:
        """刷新最近日常检查结果与最近队列运行记录（不重建整行）。

        game 为游戏列表当前状态对象时，直接沿用游戏列表的判定口径（含手动覆盖、
        异常标签、无错天数），确保程序库与游戏列表永远一致。
        """
        self._daily = daily or None
        self._last_run = last_run or None
        self._game = game
        flags = sorted(getattr(game, "error_flags", set()) or ()) if game is not None else []
        self.error_lbl.setVisible(bool(flags))
        if flags:
            self.error_lbl.setText("、".join(flags))
            self.error_lbl.setToolTip("当前异常文件夹：" + "、".join(flags))
        if game is not None:
            if getattr(game, "excluded", False):
                badge = ("已排除", "text_muted")
            elif str(getattr(game, "state", "")) == "running":
                badge = ("检查中", "accent")
            elif not getattr(game, "scanned", False):
                badge = ("未检查", "text_muted")
            elif GameRow._failed(game):
                badge = ("未完成", "danger")
            else:
                # 正常完成弱化「已完成」胶囊：无异常标记的行不再显示重复状态，
                # 类型胶囊保留；完整状态进 tooltip（meta 行仍有「已完成 · 无错 N 天」）
                badge = ("", "success")
            d = None
            d_txt = badge[0]
            if getattr(game, "is_maawork", False) and getattr(game, "scanned", False) \
                    and not getattr(game, "excluded", False):
                d_txt += " · 无错 %d 天" % int(getattr(game, "streak", 0) or 0)
            self.daily_lbl.setText(badge[0])
            self.daily_lbl.setColorKey(badge[1])
            self.daily_lbl.setToolTip(
                (getattr(game, "detail", "") or "与游戏列表状态同步")
                + ("\n异常：" + "、".join(flags) if flags else "")
                + ("\n存疑" if getattr(game, "suspicious", False) else ""))
            if getattr(game, "suspicious", False):
                d_txt += " · 存疑"
        else:
            d = self._daily
            badge = {"error": ("异常", "danger"),
                     "failed": ("未完成", "danger"),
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
            src = "队列"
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
        trow.addSpacing(18)
        trow.addWidget(_label("队列优先级", 11, "text_muted"))
        self.combo_priority = ThemedCombo(
            [(k, automation.PRIORITY_DESC[k]) for k in automation.PRIORITY_CHOICES],
            automation.norm_priority(editing.get("priority")), 90)
        self.combo_priority.setToolTip(
            "高 / 中 / 低：队列调度优先执行优先级高的程序；"
            "低优先级只有没有任何高/中程序可执行时才会启动")
        trow.addWidget(self.combo_priority)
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
        pick = _btn("浏览", ghost=True)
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
            self.btn_gp_from_chain = _btn("从历史读取", ghost=True)
            self.btn_gp_from_chain.setFixedHeight(30)
            self.btn_gp_from_chain.setToolTip(
                "从历史配置读取该程序的游戏进程名（按路径/名称匹配）")
            self.btn_gp_from_chain.clicked.connect(self._gp_from_chain)
            grow.addWidget(self.btn_gp_from_chain)
        base_card.lay.addWidget(_field("游戏进程名（可选）", grow)[0])
        base_card.lay.addWidget(_label(
            "填游戏实际运行的进程名（模拟器游戏填 MuMuNxDevice.exe 这类模拟器进程，"
            "PC 游戏填游戏进程）。「从程序库导入」队列执行时按内置模拟器名单自动判定"
            "运行状态：模拟器进程 → 后台可并发；其余或未填 → 前台逐个运行。"
            "点「从历史读取」可自动匹配历史配置里的游戏进程名。", 10, "text_muted", wrap=True))
        # 编辑已有条目且未填时，自动从链预填一次
        if cfg is not None and editing and \
                not str(editing.get("game_process") or "").strip():
            inferred = automation.infer_game_processes(cfg).get(
                str(editing.get("name") or "").strip(), "")
            if inferred:
                self.ed_game_process.setText(inferred)

        # 旧日志清理（v1.10.48）：勾选后检查 / 队列执行前自动删非当日日志
        crow = QHBoxLayout()
        crow.setSpacing(8)
        self.sw_cleanup = ToggleSwitch(bool(editing.get("log_cleanup")))
        crow.addWidget(self.sw_cleanup)
        crow.addWidget(_label(
            "检查与队列执行前自动删除非当日日志：程序目录下 logs / log / debug "
            "文件夹顶层的 .log、onerror* / cap* 文件（不进子文件夹，今天的保留）。"
            "需在「判定规则 → 文件夹关键词映射」页开启「旧日志清理」总开关。",
            10, "text_muted", wrap=True), 1)
        base_card.lay.addWidget(_field("旧日志清理", crow)[0])
        self.body.addWidget(base_card)

        # ---- 组二：启动参数 ----
        args_card = _SectionCard("启动参数", "rocket", "可选 · 支持自动读取", pad=14)
        self.ed_args = _line_edit("如：--minimized；留空可点「自动读取」",
                                  str(editing.get("args") or ""))
        arow = QHBoxLayout()
        arow.setSpacing(6)
        arow.addWidget(self.ed_args, 1)
        self.btn_auto_args = _btn("自动读取", ghost=True)
        self.btn_auto_args.setFixedWidth(98)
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
        """从历史配置读取本程序的游戏进程名（按名称匹配，v1.10.13）。"""
        if self.cfg is None:
            return
        gp = automation.infer_game_processes(self.cfg).get(
            self.ed_name.text().strip(), "")
        if gp:
            self.ed_game_process.setText(gp)
            self.lbl_err.setProperty("_fg_key", "text_muted")
            tint(self.lbl_err, THEME.p.text_muted)
            self.lbl_err.setText("已从历史配置读取游戏进程名：%s" % gp)
        else:
            self.lbl_err.setProperty("_fg_key", "danger")
            tint(self.lbl_err, THEME.p.danger)
            self.lbl_err.setText(
                "历史配置里没有匹配「%s」且填了「游戏进程名」的条目；"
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
                "game_process": self.ed_game_process.text().strip(),
                "priority": self.combo_priority.value(),
                "log_cleanup": bool(self.sw_cleanup.isChecked())}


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
