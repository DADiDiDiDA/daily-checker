# -*- coding: utf-8 -*-
"""页面：队列执行（手动添加列表 / 标签管理 / 全局设置 / 可执行状态）。

业务判定全部在 queue_engine（纯逻辑层），本页只做渲染与冒泡 signal。
执行窗口与运行控制（第 4 步）由 app.py 接线。
"""

from __future__ import annotations

import time

from PySide6.QtCore import QRectF, QTimer, Qt, Signal
from PySide6.QtGui import QPainter, QPainterPath, QPen, QFont
from PySide6.QtWidgets import (QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QScrollArea, QSizePolicy, QVBoxLayout,
                               QWidget)

from theme import GLYPH, THEME, flat, glyph_font, icon_font_family, qc, rgba, scoped, tint
from widgets import (Card, Chip, ElideLabel, FlowLayout, NumberStepper, SegmentedControl,
                     ThemedCombo, ToggleSwitch, WrapLabel)
from pages import ThemedDialog, retint_subtree

import core
import automation
import queue_engine as qe


# ============================================================ 小工具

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


def _compact_btn(text: str, primary: bool = False, ghost: bool = False,
                 danger: bool = False) -> QPushButton:
    """队列页工具栏紧凑按钮：与顶部下拉同为 30px 高，整行对齐不再参差。

    用 objectName 走全局主题 QSS，不再写死内联颜色，切换明暗时文字与底色同步刷新。"""
    b = QPushButton(text)
    b.setCursor(Qt.PointingHandCursor)
    b.setFixedHeight(30)
    if primary:
        b.setObjectName("primary")
    elif danger:
        b.setObjectName("danger")
    elif ghost:
        b.setObjectName("ghost")
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(12)
    f.setWeight(QFont.Medium)
    b.setFont(f)
    return b


def _small_btn(text: str, danger: bool = False) -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.PointingHandCursor)
    b.setFixedHeight(26)
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(11)
    b.setFont(f)
    p = THEME.p
    if danger:
        b.setStyleSheet(f"QPushButton{{background:transparent;border:1px solid {rgba(p.danger,0.30)};"
                        f"border-radius:7px;color:{p.danger};padding:0 9px;}}"
                        f"QPushButton:hover{{background:{rgba(p.danger,0.14)};}}")
    else:
        b.setStyleSheet(f"QPushButton{{background:transparent;border:1px solid {rgba(p.border,0.22)};"
                        f"border-radius:7px;color:{p.text};padding:0 9px;}}"
                        f"QPushButton:hover{{background:{rgba(p.text,0.08)};}}")
    return b


def _mini_btn(glyph: str, tip: str, danger: bool = False) -> QPushButton:
    b = QPushButton(glyph)
    b.setFont(glyph_font(10))
    b.setFixedSize(26, 26)
    b.setCursor(Qt.PointingHandCursor)
    b.setToolTip(tip)
    p = THEME.p
    # 全局 QSS 的 QWidget{font-family:…} 优先于 setFont()，图标字体必须写在控件
    # 自己的样式表里，否则图标字回退成空白、按钮完全看不见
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


def _line_edit(placeholder: str = "", text: str = "") -> QLineEdit:
    e = QLineEdit(text)
    e.setPlaceholderText(placeholder)
    p = THEME.p
    e.setStyleSheet(f"QLineEdit{{background:{rgba(p.text,0.06)};"
                    f"border:1px solid {rgba(p.border,0.16)};"
                    f"border-radius:8px;color:{p.text};padding:0 10px;min-height:30px;}}"
                    f"QLineEdit:focus{{border-color:{rgba(p.accent,0.55)};}}")
    return e


class _TagBadge(QLabel):
    """标签徽标：前台=蓝色，后台=紫色，单独运行=橙色，无标签=中性灰。"""

    def __init__(self, text: str, kind: str, parent=None):
        super().__init__(text, parent)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(11)
        self.setFont(f)
        self.setFixedHeight(22)
        self.setAlignment(Qt.AlignCenter)
        p = THEME.p
        if kind == qe.KIND_SPECIAL:
            scoped(self, f"background:{rgba(p.accent,0.16)};color:{p.accent};"
                         f"border-radius:8px;padding:0 8px;")
        elif kind == qe.KIND_EXCLUSIVE:
            scoped(self, f"background:{rgba(p.warning,0.18)};color:{p.warning};"
                         f"border-radius:8px;padding:0 8px;")
        elif kind == qe.KIND_NORMAL:
            scoped(self, f"background:{rgba(p.tag_bg,0.16)};color:{p.tag_bg};"
                         f"border-radius:8px;padding:0 8px;")
        else:
            scoped(self, f"background:{rgba(p.text,0.08)};color:{p.text_dim};"
                         f"border-radius:8px;padding:0 8px;")


class _StatusBadge(QLabel):
    def __init__(self, text: str, ok: bool, parent=None):
        super().__init__(text, parent)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(11)
        f.setWeight(QFont.DemiBold)
        self.setFont(f)
        self.setFixedHeight(22)
        self.setAlignment(Qt.AlignCenter)
        p = THEME.p
        if ok:
            scoped(self, f"background:{rgba(p.success,0.16)};color:{p.success};"
                         f"border-radius:8px;padding:0 8px;")
        else:
            # 不可执行：字色用 text_dim 而不是更淡的 text_muted，避免灰底灰字看不清
            scoped(self, f"background:{rgba(p.text,0.07)};color:{p.text_dim};"
                         f"border-radius:8px;padding:0 8px;")


# ============================================================ 小对话框

class _NoticeDialog(ThemedDialog):
    def __init__(self, parent, title: str, text: str):
        super().__init__(parent, title, 420)
        self.body.addWidget(_label(text, 12, "text", wrap=True))
        self.add_footer(ok_text="知道了")


class _ConfirmDialog(ThemedDialog):
    def __init__(self, parent, title: str, text: str):
        super().__init__(parent, title, 420)
        self.body.addWidget(_label(text, 12, "text", wrap=True))
        self.add_footer(ok_text="确定")


class _TextDialog(ThemedDialog):
    def __init__(self, parent, title: str, initial: str = ""):
        super().__init__(parent, title, 420)
        self.edit = _line_edit("", initial)
        self.body.addWidget(self.edit)
        self.add_footer()

    @property
    def value(self) -> str:
        return self.edit.text().strip()

    def accept(self) -> None:
        if not self.value:
            return
        super().accept()


# ============================================================ 任务编辑对话框

class QueueItemDialog(ThemedDialog):
    """新增 / 编辑队列项。"""

    def __init__(self, parent, cfg: dict, item: dict | None = None):
        editing = item is not None
        super().__init__(parent, "编辑任务" if editing else "添加任务", 600)
        self.cfg = cfg
        self.item = dict(item) if editing else None
        q = qe.queue_cfg(cfg)
        self.tags = q["tags"]
        self.items_all = list(q["items"])
        it = self.item or {}
        selected = list(it.get("tags") or []) if editing else qe.default_item_tags(self.tags)
        self.data: dict = {}

        self.body.addWidget(_label("名称（留空默认取程序文件名）", 11, "text_muted"))
        self.ed_name = _line_edit("如：原神日常", it.get("name", ""))
        self.body.addWidget(self.ed_name)

        self.body.addWidget(_label("程序路径", 11, "text_muted"))
        prow = QHBoxLayout()
        prow.setSpacing(6)
        self.ed_path = _line_edit("exe / bat / py / .lnk 快捷方式", it.get("path", ""))
        prow.addWidget(self.ed_path, 1)
        self.btn_link_prog = _btn("从程序库选择", ghost=True)
        self.btn_link_prog.clicked.connect(self._pick_program)
        prow.addWidget(self.btn_link_prog)
        self.btn_edit_py = _btn("✎ 编辑", ghost=True)
        self.btn_edit_py.setToolTip("在内置编辑器中打开并修改这个 Python 脚本")
        self.btn_edit_py.clicked.connect(self._edit_py)
        prow.addWidget(self.btn_edit_py)
        pick = _btn("浏览", ghost=True)
        pick.setFixedWidth(70)
        pick.clicked.connect(self._pick)
        prow.addWidget(pick)
        self.body.addLayout(prow)

        # 关联状态行（v1.10.11）：关联程序库条目后 path/参数/类型锁定，以库为准
        lrow = QHBoxLayout()
        lrow.setSpacing(8)
        self.lbl_link = _label("", 11, "accent", wrap=True)
        lrow.addWidget(self.lbl_link, 1)
        self.btn_unlink = _btn("解除关联", ghost=True)
        self.btn_unlink.setFixedHeight(26)
        self.btn_unlink.clicked.connect(self._unlink_program)
        lrow.addWidget(self.btn_unlink)
        self.body.addLayout(lrow)

        trow = QHBoxLayout()
        trow.setSpacing(8)
        trow.addWidget(_label("类型", 11, "text_muted"))
        self.combo_type = ThemedCombo(
            [("exe", "程序 (.exe)"), ("bat", "批处理 (.bat)"), ("py", "Python (.py)")],
            it.get("type", "exe"), 150)
        trow.addWidget(self.combo_type)
        trow.addStretch(1)
        self.body.addLayout(trow)

        self.body.addWidget(_label("启动参数（可选）", 11, "text_muted"))
        self.ed_args = _line_edit("如：--silent", it.get("args", ""))
        self.body.addWidget(self.ed_args)

        self.body.addWidget(_label("工作目录（留空 = 程序所在目录）", 11, "text_muted"))
        self.ed_workdir = _line_edit("", it.get("workdir", ""))
        self.body.addWidget(self.ed_workdir)

        mrow = QHBoxLayout()
        mrow.setSpacing(8)
        mrow.addWidget(_label("超时", 11, "text_muted"))
        self.spin_timeout = NumberStepper(int(it.get("timeout_min") or 0), 0, 1440, 1,
                                          " 分钟", 110)
        mrow.addWidget(self.spin_timeout)
        mrow.addWidget(_label("0 = 用全局默认", 10, "text_muted"))
        mrow.addSpacing(10)
        mrow.addWidget(_label("刷新时间", 11, "text_muted"))
        self.ed_refresh = _line_edit("HH:MM（留空=全局默认）", it.get("refresh_time", ""))
        self.ed_refresh.setMaximumWidth(170)
        self.ed_refresh.setToolTip(
            "每日刷新时刻（HH:MM）：决定任务属于哪个日常周期——启动队列前按该周期"
            "日志判断是否已完成；自动重跑每项每周期最多 1 次。留空使用全局默认刷新时间。")
        mrow.addWidget(self.ed_refresh)
        mrow.addStretch(1)
        self.body.addLayout(mrow)

        self.body.addWidget(_label("运行状态（前台 / 后台 / 单独运行，三类不混选；"
                                   "不选按前台处理）", 11, "text_muted"))
        # v1.10.14：三类 chips 合并成一排（前台 → 后台 → 单独运行），
        # 鼠标悬停提示该标签的运行状态类别
        tag_wrap = QWidget()
        tl = QHBoxLayout(tag_wrap)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(6)
        self._tag_btns: dict = {}
        kind_names = {qe.KIND_SPECIAL: "前台", qe.KIND_NORMAL: "后台",
                      qe.KIND_EXCLUSIVE: "单独运行"}
        kind_tips = {qe.KIND_SPECIAL: "前台：等后台程序与游戏进程全部拉起后逐个运行；"
                                       "结束立刻接下一个前台",
                     qe.KIND_NORMAL: "后台：优先启动；结束后等前台结束再起下一个；"
                                       "无前台时不同设备/游戏可并发",
                     qe.KIND_EXCLUSIVE: "单独运行：独占，等其他任务全部结束才开始"}
        for kind in (qe.KIND_SPECIAL, qe.KIND_NORMAL, qe.KIND_EXCLUSIVE):
            for t in self.tags:
                if t.get("kind") != kind:
                    continue
                b = Chip(t["name"])
                b.setToolTip("%s · %s" % (kind_names[kind], kind_tips[kind]))
                b.set_active(t["id"] in selected)
                b.clicked.connect(lambda _=False, tid=t["id"]: self._toggle_tag(tid))
                self._tag_btns[t["id"]] = b
                tl.addWidget(b)
        tl.addStretch(1)
        self.body.addWidget(tag_wrap)
        self.lbl_tag_state = _label("", 10, "text_muted")
        self.body.addWidget(self.lbl_tag_state)

        # 前置任务（v1.10.45）：所选任务本轮成功后才启动本任务
        self._deps_items = [x for x in self.items_all
                            if x.get("id") and x.get("id") != (it.get("id") or "")]
        self._dep_btns: dict = {}
        if self._deps_items:
            self.body.addWidget(_label("前置任务（所选任务本轮成功后才启动本任务；"
                                       "依赖失败则本任务跳过不重跑）", 11, "text_muted"))
            dwrap = QWidget()
            dl = QHBoxLayout(dwrap)
            dl.setContentsMargins(0, 0, 0, 0)
            dl.setSpacing(6)
            sel_deps = [str(d) for d in (it.get("deps") or [])]
            for x in self._deps_items:
                did = x["id"]
                b = Chip(str(x.get("name") or did))
                b.setToolTip("前置任务「%s」：本轮它成功后才启动本任务" % x.get("name"))
                b.set_active(did in sel_deps)
                b.clicked.connect(lambda _=False, did=did: self._toggle_dep(did))
                self._dep_btns[did] = b
                dl.addWidget(b)
            dl.addStretch(1)
            self.body.addWidget(dwrap)
            self.lbl_dep_state = _label("", 10, "text_muted")
            self.body.addWidget(self.lbl_dep_state)
            self._sync_dep_state()

        erow = QHBoxLayout()
        erow.setSpacing(10)
        self.sw_enabled = ToggleSwitch(bool(it.get("enabled", True)))
        erow.addWidget(self.sw_enabled)
        erow.addWidget(_label("启用（停用的任务不参与执行）", 12))
        erow.addStretch(1)
        self.body.addLayout(erow)

        self.lbl_err = _label("", 11, "danger", wrap=True)
        self.body.addWidget(self.lbl_err)
        # 初始关联状态：编辑已有引用任务时锁定
        self._linked = str((self.item or {}).get("program") or "").strip()
        self._apply_link_state()
        self._sync_py_btn()
        self.ed_path.textChanged.connect(self._sync_py_btn)
        self._sync_tag_state()
        self.add_footer()

    # ---- 程序库关联（v1.10.11）----
    def _pick_program(self) -> None:
        progs = automation.get_programs(self.cfg)
        if not progs:
            self._err("程序库还没有条目：先在「自动化 → 程序库」添加程序，"
                      "或直接浏览选择文件")
            return
        dlg = _ProgPickDialog(self, progs)
        if not dlg.exec():
            return
        prog = dlg.selected_prog()
        if prog is None:
            return
        self._linked = prog["name"]
        self._apply_link_state()

    def _unlink_program(self) -> None:
        self._linked = ""
        self._apply_link_state()

    def _apply_link_state(self) -> None:
        """按关联状态填充字段：关联时以程序库当前值预填，修改会写回程序库。"""
        if self._linked:
            prog = automation.get_programs(self.cfg)
            hit = next((p for p in prog if p["name"] == self._linked), None)
            if hit is None:
                self.lbl_link.setText(
                    "⚠ 程序库中已不存在「%s」，可解除关联后改填手动路径" % self._linked)
                self.lbl_link.setProperty("_fg_key", "warning")
                tint(self.lbl_link, THEME.p.warning)
            else:
                self.ed_path.setText(hit["path"])
                self.ed_args.setText(hit["args"])
                t = {"exe": "exe", "bat": "bat", "python": "py"}.get(
                    hit["type"], "exe") if hit["type"] != "py" else "py"
                self.combo_type.set_value(t)
                # 刷新时间留空且链里能推断出该程序的刷新点 → 自动预填
                if not self.ed_refresh.text().strip():
                    inferred = automation.infer_refresh_times(self.cfg).get(
                        self._linked, "")
                    if inferred:
                        self.ed_refresh.setText(inferred)
                self.lbl_link.setText(
                    "已关联程序库「%s」：修改路径 / 参数 / 类型保存后会同步写回"
                    "程序库（game_process 与解释器保持不变）" % self._linked)
                self.lbl_link.setProperty("_fg_key", "accent")
                tint(self.lbl_link, THEME.p.accent)
            self.ed_path.setEnabled(True)
            self.ed_args.setEnabled(True)
            self.combo_type.setEnabled(True)
            self.btn_link_prog.setVisible(False)
            self.btn_unlink.setVisible(True)
        else:
            self.lbl_link.setText("")
            self.ed_path.setEnabled(True)
            self.ed_args.setEnabled(True)
            self.combo_type.setEnabled(True)
            self.btn_link_prog.setVisible(True)
            self.btn_unlink.setVisible(False)
        self._sync_py_btn()

    # ---- py 编辑入口（v1.10.11）----
    def _sync_py_btn(self) -> None:
        low = self.ed_path.text().strip().lower()
        self.btn_edit_py.setVisible(bool(low) and low.endswith((".py", ".pyw")))

    def _edit_py(self) -> None:
        path = self.ed_path.text().strip()
        if path:
            from py_editor import open_py_editor
            open_py_editor(path, self.window())

    # ---- 标签选择 ----
    def _toggle_tag(self, tid: str) -> None:
        b = self._tag_btns.get(tid)
        if b is None:
            return
        if b.is_active():
            b.set_active(False)
        else:
            t = qe.find_tag(self.tags, tid)
            kind = t.get("kind") if t else None
            for other_id, ob in self._tag_btns.items():
                if not ob.is_active():
                    continue
                ot = qe.find_tag(self.tags, other_id)
                if ot is not None and ot.get("kind") != kind:
                    ob.set_active(False)      # 普通/特殊互斥：选了一类清另一类
            b.set_active(True)
        self._sync_tag_state()

    def selected_tags(self) -> list:
        return [tid for tid, b in self._tag_btns.items() if b.is_active()]

    # ---- 前置任务（v1.10.45）----
    def _toggle_dep(self, did: str) -> None:
        b = self._dep_btns.get(did)
        if b is None:
            return
        b.set_active(not b.is_active())
        self._sync_dep_state()

    def selected_deps(self) -> list:
        return [did for did, b in self._dep_btns.items() if b.is_active()]

    def _sync_dep_state(self) -> None:
        if not self._dep_btns:
            return
        sel = self.selected_deps()
        if not sel:
            self.lbl_dep_state.setText("当前无前置任务（按队列顺序直接执行）")
            return
        name_of = {x["id"]: str(x.get("name") or x["id"]) for x in self._deps_items}
        self.lbl_dep_state.setText(
            "将等待：本轮先跑完 %s 并成功后，再启动本任务"
            % "、".join(name_of.get(d, d) for d in sel))

    def _sync_tag_state(self) -> None:
        sel = self.selected_tags()
        if not sel:
            self.lbl_tag_state.setText("当前未选（按前台处理，逐个运行）")
            return
        kind = qe.tag_kind_of_ids(sel, self.tags)
        desc = {qe.KIND_SPECIAL: "前台（等后台程序与游戏进程全部拉起后逐个运行，结束立刻接下一个）",
                qe.KIND_NORMAL: "后台（优先启动；结束等前台结束再起下一个；"
                               "无前台时不同设备/游戏可并发）",
                qe.KIND_EXCLUSIVE: "单独运行（独占：等其他全部结束才开始，"
                                   "运行期间不启动任何任务）"}.get(kind, "")
        self.lbl_tag_state.setText("当前运行状态：%s" % desc)

    def _pick(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择程序或脚本", "",
            "程序/脚本 (*.exe *.lnk *.bat *.cmd *.py *.pyw);;所有文件 (*.*)")
        if not path:
            return
        self.ed_path.setText(path)
        low = path.lower()
        if low.endswith((".py", ".pyw")):
            self.combo_type.set_value("py")
        elif low.endswith((".bat", ".cmd")):
            self.combo_type.set_value("bat")
        else:
            self.combo_type.set_value("exe")

    def _err(self, msg: str) -> None:
        self.lbl_err.setText(msg)

    def accept(self) -> None:
        path = self.ed_path.text().strip()
        if not path:
            self._err("请填写程序路径")
            return
        rt = qe.norm_hhmm(self.ed_refresh.text())
        if rt is None:
            self._err("刷新时间格式应为 HH:MM（如 04:00），留空表示用全局默认")
            return
        ok, cleaned, err = qe.validate_item_tags(self.selected_tags(), self.tags)
        if not ok:
            self._err(err)
            return
        self.data = {
            "name": self.ed_name.text().strip(),
            "path": path,
            "type": self.combo_type.value(),
            "args": self.ed_args.text().strip(),
            "workdir": self.ed_workdir.text().strip(),
            "timeout_min": float(self.spin_timeout.value()),
            "refresh_time": rt,
            "tags": cleaned,
            "deps": self.selected_deps(),
            "enabled": self.sw_enabled.isChecked(),
            "program": self._linked,
        }
        # v1.10.12 双向同步：关联任务的路径/参数/类型改动写回程序库
        if self._linked:
            automation.sync_program_from_queue(
                self.cfg, self._linked, path, self.data["args"],
                self.data["type"])
        super().accept()


# ============================================================ 程序库选择 / 导入 / 预览（v1.10.11）

def _queue_type_of_prog(prog: dict) -> str:
    """程序库类型 → 队列项类型映射（.lnk 按 exe 处理，启动时解析目标程序）。"""
    t = str(prog.get("type") or "exe")
    if t == "python":
        return "py"
    if t in ("exe", "bat", "py"):
        return t
    low = str(prog.get("path") or "").lower()
    if low.endswith((".py", ".pyw")):
        return "py"
    if low.endswith((".bat", ".cmd")):
        return "bat"
    if low.endswith((".exe", ".com", ".lnk")):
        return "exe"
    return ""


def sw_idx(checks: dict) -> list:
    """勾选开关字典里被打开的索引（保持定义顺序）。"""
    return [i for i in sorted(checks) if checks[i].isChecked()]


class _ProgPickDialog(ThemedDialog):
    """从程序库选一个程序（关联到队列任务用）。"""

    def __init__(self, parent, progs: list):
        super().__init__(parent, "从程序库选择", 480)
        self._progs = list(progs)
        self._picked: str = ""
        self.body.addWidget(_label(
            "选择要关联的程序库条目：路径 / 参数 / 类型以程序库当前值预填，"
            "保存后你的修改会写回程序库。", 11, "text_muted", wrap=True))
        holder = QWidget()
        v = QVBoxLayout(holder)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        self._rows = []
        for p in self._progs:
            t = _queue_type_of_prog(p)
            txt = "%s · %s%s" % (p["name"], p["path"],
                                 "" if t else "（类型不支持，导入需先改路径）")
            b = QPushButton(txt)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet(
                f"QPushButton{{background:{rgba(THEME.p.text,0.06)};color:{THEME.p.text};"
                f"border:1px solid {rgba(THEME.p.border,0.25)};border-radius:8px;"
                f"text-align:left;padding:8px 12px;}}"
                f"QPushButton:hover{{background:{rgba(THEME.p.accent,0.16)};}}")
            b.setEnabled(bool(t))
            b.clicked.connect(lambda _=False, name=p["name"]: self._pick(name))
            v.addWidget(b)
            self._rows.append(b)
        from PySide6.QtWidgets import QScrollArea
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setWidget(holder)
        sc.setMinimumHeight(240)
        self.body.addWidget(sc, 1)
        self.add_footer()

    def _pick(self, name: str) -> None:
        self._picked = name
        self.accept()

    def selected_prog(self) -> dict | None:
        return next((p for p in self._progs if p["name"] == self._picked), None)


class _ProgImportQueueDialog(ThemedDialog):
    """从程序库批量导入队列任务：按游戏进程自动判定运行状态（模拟器→后台）。"""

    def __init__(self, parent, cfg: dict):
        super().__init__(parent, "从程序库导入任务", 560)
        self.cfg = cfg
        q = qe.queue_cfg(cfg)
        self._tags = q["tags"]
        progs = automation.get_programs(cfg)
        imported = {str(it.get("program") or "").strip()
                    for it in q["items"] if str(it.get("program") or "").strip()}
        self._rows = []      # (prog, queue_type, already)
        for p in progs:
            t = _queue_type_of_prog(p)
            already = p["name"] in imported
            self._rows.append((p, t, already))
        rows = self._rows
        # v1.10.12：从链里推断各程序的每日刷新时刻（周期任务 / 更新除外）
        self._refresh_map = automation.infer_refresh_times(cfg)
        # v1.10.13：游戏进程 = 手填值优先，没填自动从链步骤的「游戏进程名」读取
        self._gp_map = automation.infer_game_processes(cfg)
        self.body.addWidget(_label(
            "勾选要导入的程序：任务会引用程序库条目（路径/参数实时同步）。"
            "运行状态按「游戏进程名」自动判定——匹配内置模拟器名单（MuMu / 雷电 / "
            "夜神 / BlueStacks / 逍遥等）→ 后台可并发；其余游戏进程或未填 → 前台"
            "逐个运行。程序库没填的自动从历史配置推断。", 11, "text_muted", wrap=True))
        # 全选 / 全不选（v1.10.12）
        sel_row = QHBoxLayout()
        sel_row.setSpacing(8)
        self.sw_all = ToggleSwitch(False)
        self.sw_all.toggled.connect(self._toggle_all)
        sel_row.addWidget(self.sw_all)
        sel_row.addWidget(_label("全选可导入项", 12))
        sel_row.addStretch(1)
        self.body.addLayout(sel_row)
        holder = QWidget()
        v = QVBoxLayout(holder)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)
        self._checks: dict[int, ToggleSwitch] = {}
        if not rows:
            v.addWidget(_label("程序库还没有条目，先到「自动化 → 程序库」添加。",
                               12, "text_muted", wrap=True))
        for i, (p, t, already) in enumerate(rows):
            row = QFrame()
            row.setStyleSheet(
                f"QFrame{{background:{rgba(THEME.p.text,0.05)};"
                f"border-radius:9px;padding:2px;}}")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(12, 8, 12, 8)
            rl.setSpacing(8)
            gp = self._gp_of(p)
            rt = self._refresh_map.get(p["name"], "")
            if gp and automation.is_emulator_process(gp):
                badge_txt = "后台 · 模拟器（%s）" % gp
            elif gp:
                badge_txt = "前台 · 游戏进程（%s）" % gp
            else:
                badge_txt = "前台 · 未识别到游戏进程"
            if rt:
                badge_txt += " · 刷新 %s" % rt
            info = _label("%s   ·   %s" % (p["name"], badge_txt), 12,
                          "text", bold=True)
            rl.addWidget(info, 1)
            if already:
                rl.addWidget(_label("已在队列", 11, "text_muted"))
            elif not t:
                rl.addWidget(_label("类型不支持", 11, "text_muted"))
            else:
                sw = ToggleSwitch(False)
                sw.toggled.connect(self._on_row_toggle)
                sw.toggled.connect(lambda on, r=row: r.setStyleSheet(
                    f"QFrame{{background:{rgba(THEME.p.accent,0.16)};"
                    f"border-radius:9px;padding:2px;}}" if on else
                    f"QFrame{{background:{rgba(THEME.p.text,0.05)};"
                    f"border-radius:9px;padding:2px;}}"))
                self._checks[i] = sw
                rl.addWidget(sw)
            v.addWidget(row)
        from PySide6.QtWidgets import QScrollArea
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setWidget(holder)
        sc.setMinimumHeight(260)
        self.body.addWidget(sc, 1)
        self.add_footer()

    def _toggle_all(self, on: bool) -> None:
        for sw in self._checks.values():
            sw.setChecked(on, emit=True)

    def _on_row_toggle(self, _on: bool) -> None:
        """行开关变化后同步「全选」开关的勾选态。"""
        vals = [sw.isChecked() for sw in self._checks.values()]
        self.sw_all.blockSignals(True)
        self.sw_all.setChecked(bool(vals) and all(vals))
        self.sw_all.blockSignals(False)

    def selected(self) -> list:
        """返回勾选导入的程序条目列表。"""
        return [self._rows[i][0] for i in sw_idx(self._checks)]

    def _gp_of(self, p: dict) -> str:
        """程序的游戏进程：手填值优先，没填自动从历史配置推断（v1.10.13）。"""
        gp = str(p.get("game_process") or "").strip()
        return gp or self._gp_map.get(p["name"], "")

    def planned_item(self, p: dict) -> dict:
        """把程序条目转成 add_item 数据（含自动运行状态与推断的刷新时间）。"""
        gp = self._gp_of(p)
        fg = qe.DEFAULT_FOREGROUND_TAG
        bg = qe.BUILTIN_TAG_IDS[1] if len(qe.BUILTIN_TAG_IDS) > 1 else ""
        # v1.10.13：游戏进程匹配内置模拟器名单 → 后台可并发；其余 → 前台
        tags = [bg] if (gp and automation.is_emulator_process(gp) and bg) \
            else [fg]
        return {
            "name": p["name"],
            "path": p["path"],
            "type": _queue_type_of_prog(p),
            "args": p["args"],
            "workdir": "",
            "timeout_min": 0,
            "refresh_time": self._refresh_map.get(p["name"], ""),
            "tags": tags,
            "enabled": True,
            "program": p["name"],
        }


class _PlanPreviewDialog(ThemedDialog):
    """智能编排预览：按真实调度规则模拟执行顺序。"""

    def __init__(self, parent, cfg: dict, filter_tag_id: str = "",
                 check_states=None, cycle_meta=None):
        super().__init__(parent, "预览执行（智能编排）", 640)
        st = qe.load_queue_state()
        tag_ids = [filter_tag_id] if filter_tag_id else None
        if cycle_meta is not None:
            entries, skipped = qe.build_execution_plan(
                cfg, st=st, tag_ids=tag_ids, check_states=check_states,
                cycle_meta=cycle_meta, manual=True)
        else:
            entries, skipped = qe.build_execution_plan(
                cfg, st=st, tag_ids=tag_ids, check_states=check_states)
        settings = qe.queue_cfg(cfg)["settings"]

        # 预估时长：上次实际运行秒数优先，否则按超时上限
        last_elapsed = {}
        lr = (st.get("last_run") or {})
        for e in (lr.get("entries") or []):
            if isinstance(e, dict) and e.get("item_id"):
                last_elapsed[e["item_id"]] = float(e.get("elapsed_sec") or 0)

        def est(e: dict) -> float:
            prev = last_elapsed.get(e.get("item_id") or "", 0.0)
            if prev > 0:
                return prev
            tmo = float(e.get("timeout_min") or 0) or float(
                settings.get("default_timeout_min")
                or qe.DEFAULT_SETTINGS["default_timeout_min"])
            return max(60.0, tmo * 60.0)

        order = qe.simulate_schedule(entries, settings, est)
        total = max([o["start_sec"] + o["est_sec"] for o in order], default=0.0)

        self.body.addWidget(_label(
            "按真实调度规则模拟（并发上限 %d、后台优先启动并等游戏进程拉起后配前台"
            "（至少 %d 秒）、前台结束接下一个、后台结束等前台结束再起下一个、"
            "无前台时不同设备/游戏后台可并发）；"
            "执行列表按「手动执行」口径生成：已按各任务刷新时间核对该周期日志，"
            "已完成的任务跳过，本周期未完成的任务全部参与（含本周期已执行过的）；"
            "用时按上次运行估算，没有记录的任务按超时上限估算。"
            % (max(1, min(2, int(settings.get("concurrency") or 2))),
               max(0, int(settings.get("bg_delay_sec")
                          or qe.DEFAULT_SETTINGS["bg_delay_sec"]))),
            11, "text_muted", wrap=True))

        card = QFrame()
        card.setStyleSheet(f"QFrame{{background:{rgba(THEME.p.text,0.05)};"
                           f"border-radius:10px;}}")
        v = QVBoxLayout(card)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(7)
        if not order:
            v.addWidget(_label("当前没有可执行任务（全部已完成 / 被筛掉）。"
                               "等刷新点过后再执行，或调整任务。", 12, "text_muted",
                               wrap=True))
        h, m = int(total) // 60, int(total) % 60
        v.addWidget(_label("预计总用时约 %d 分 %d 秒（顺序如下）" % (h, m),
                           13, "text", bold=True))
        for o in order:
            kind_txt = {"fg": "前台", "bg": "后台", "solo": "单独运行"}.get(
                o["kind"], "前台")
            prio = ("[%s] " % o["priority_txt"]) if o.get("priority_txt") else ""
            row = _label(
                "%02d. %s[%s] %s — %d:%02d 启动，约 %d:%02d 完成 · %s"
                % (o["seq"], prio, kind_txt, o["name"],
                   int(o["start_sec"]) // 60, int(o["start_sec"]) % 60,
                   int(o["est_sec"]) // 60, int(o["est_sec"]) % 60,
                   o["note"]),
                11, "text", wrap=True)
            v.addWidget(row)
        self.body.addWidget(card)

        if skipped:
            v2 = QVBoxLayout()
            v2.setSpacing(4)
            v2.addWidget(_label("不参与本轮执行：%d 项" % len(skipped),
                                12, "text_muted", bold=True))
            for s in skipped[:12]:
                v2.addWidget(_label("· %s：%s" % (s.get("name") or "未命名",
                                                  s.get("reason") or ""),
                                    10, "text_muted", wrap=True))
            if len(skipped) > 12:
                v2.addWidget(_label("…其余 %d 项同理" % (len(skipped) - 12),
                                    10, "text_muted"))
            self.body.addLayout(v2)
        self.add_footer()


# ============================================================ 标签管理对话框

_KIND_TXT = {qe.KIND_NORMAL: "后台", qe.KIND_SPECIAL: "前台",
             qe.KIND_EXCLUSIVE: "单独运行"}
_KIND_NEXT = {qe.KIND_NORMAL: qe.KIND_SPECIAL,
              qe.KIND_SPECIAL: qe.KIND_EXCLUSIVE,
              qe.KIND_EXCLUSIVE: qe.KIND_NORMAL}

class TagManagerDialog(ThemedDialog):
    """标签管理：内置锁死，自定义可改名/改类型/删除；变更立即写盘并 emit changed。"""

    changed = Signal()

    def __init__(self, parent, cfg: dict):
        super().__init__(parent, "标签管理", 580)
        self.cfg = cfg
        self.body.addWidget(_label(
            "内置标签名称/运行状态锁定、不可删除；系统按运行状态识别（后台 = 优先启动、"
            "无前台时不同设备/游戏可并发，前台 = 逐个运行，单独运行 = 独占），不靠名字。"
            "同一任务的运行状态三类互斥；"
            "删除自定义标签会自动从任务上移除。",
            11, "text_muted", wrap=True))

        self.list_holder = QWidget()
        self.list_lay = QVBoxLayout(self.list_holder)
        self.list_lay.setContentsMargins(0, 0, 2, 0)
        self.list_lay.setSpacing(6)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sc.setWidget(self.list_holder)
        sc.setMinimumHeight(190)
        sc.setMaximumHeight(270)
        self.body.addWidget(sc)

        arow = QHBoxLayout()
        arow.setSpacing(6)
        self.ed_new = _line_edit("新标签名称")
        arow.addWidget(self.ed_new, 1)
        self.combo_kind = ThemedCombo(
            [(qe.KIND_NORMAL, "后台（优先启动 / 不同设备可并发）"),
             (qe.KIND_SPECIAL, "前台（逐个运行）"),
             (qe.KIND_EXCLUSIVE, "单独运行（独占）")],
            qe.KIND_NORMAL, 170)
        arow.addWidget(self.combo_kind)
        btn_add = _btn("添加", primary=True)
        btn_add.clicked.connect(self._add)
        arow.addWidget(btn_add)
        self.body.addLayout(arow)

        self.lbl_err = _label("", 11, "danger", wrap=True)
        self.body.addWidget(self.lbl_err)

        self._rebuild()
        self.add_footer(ok_text="完成")

    def _err(self, msg: str) -> None:
        self.lbl_err.setText(msg or "")

    def _commit(self) -> None:
        core.save_config(self.cfg)
        self._err("")
        self.changed.emit()
        self._rebuild()

    def _rebuild(self) -> None:
        while self.list_lay.count():
            item = self.list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        q = qe.queue_cfg(self.cfg)
        for t in q["tags"]:
            row = QFrame()
            rl = QHBoxLayout(row)
            rl.setContentsMargins(10, 5, 8, 5)
            rl.setSpacing(6)
            rl.addWidget(_label(t["name"], 12, "text", bold=not t.get("builtin")))
            rl.addWidget(_TagBadge(_KIND_TXT.get(t.get("kind"), "前台"),
                                   t.get("kind")))
            if t.get("builtin"):
                rl.addWidget(_label("内置 · 锁定", 10, "text_muted"))
            rl.addStretch(1)
            if not t.get("builtin"):
                b_ren = _small_btn("改名")
                b_kind = _small_btn("改为%s" % _KIND_NEXT.get(t.get("kind"), "后台"))
                b_del = _small_btn("删除", danger=True)
                b_ren.clicked.connect(lambda _=False, tid=t["id"]: self._rename(tid))
                b_kind.clicked.connect(lambda _=False, tid=t["id"]: self._change_kind(tid))
                b_del.clicked.connect(lambda _=False, tid=t["id"]: self._delete(tid))
                rl.addWidget(b_ren)
                rl.addWidget(b_kind)
                rl.addWidget(b_del)
            self.list_lay.addWidget(row)
        self.list_lay.addStretch(1)

    def _add(self) -> None:
        ok, res = qe.add_tag(self.cfg, self.ed_new.text(), self.combo_kind.value())
        if not ok:
            self._err(str(res))
            return
        self.ed_new.setText("")
        self._commit()

    def _rename(self, tag_id: str) -> None:
        t = qe.find_tag(qe.queue_cfg(self.cfg)["tags"], tag_id)
        if t is None:
            return
        dlg = _TextDialog(self.window(), "标签改名", t.get("name", ""))
        if not dlg.exec():
            return
        ok, msg = qe.rename_tag(self.cfg, tag_id, dlg.value)
        if not ok:
            self._err(msg)
            return
        self._commit()

    def _change_kind(self, tag_id: str) -> None:
        t = qe.find_tag(qe.queue_cfg(self.cfg)["tags"], tag_id)
        if t is None:
            return
        target = qe.KIND_NORMAL if t.get("kind") == qe.KIND_SPECIAL else qe.KIND_SPECIAL
        ok, msg = qe.change_tag_kind(self.cfg, tag_id, target)
        if not ok:
            self._err(msg)
            return
        self._commit()

    def _delete(self, tag_id: str) -> None:
        t = qe.find_tag(qe.queue_cfg(self.cfg)["tags"], tag_id)
        if t is None:
            return
        dlg = _ConfirmDialog(
            self.window(), "删除标签",
            "确定删除标签「%s」？引用它的任务会自动移除该标签。" % t.get("name", ""))
        if not dlg.exec():
            return
        ok, msg = qe.delete_tag(self.cfg, tag_id)
        if not ok:
            self._err(msg)
            return
        self._commit()


# ============================================================ 全局设置对话框

class ForcePauseSettingsDialog(ThemedDialog):
    """定时强制暂停规则编辑（时间点 + 动作），主设置弹窗里点「编辑…」打开。"""

    def __init__(self, parent, rules=None, delay: int = 30):
        super().__init__(parent, "定时强制暂停", 540)
        self.result_rules = [dict(r) for r in (rules or []) if isinstance(r, dict)]
        self.result_delay = int(delay or 30)
        self._rows = []

        self.body.addWidget(_label(
            "到设定时间点后立即强制停止正在执行的队列任务（强杀脚本进程树并关闭游戏/模拟器），"
            "随后按倒计时执行所选动作；等待刷新点、结束后检查日志时到点同样生效。"
            "倒计时可在弹窗里取消，倒计时期间不启动新任务。",
            11, "text_muted", wrap=True))

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setMaximumHeight(250)
        self._scroll.setMinimumHeight(90)
        wrap = QWidget()
        self._rows_lay = QVBoxLayout(wrap)
        self._rows_lay.setContentsMargins(0, 0, 4, 0)
        self._rows_lay.setSpacing(6)
        self._rows_lay.addStretch(1)
        self._scroll.setWidget(wrap)
        self.body.addWidget(self._scroll)

        for r in self.result_rules:
            self._add_row(str(r.get("time") or ""), str(r.get("action") or "shutdown"))

        arow = QHBoxLayout()
        arow.setSpacing(8)
        self.btn_add = _btn("＋ 添加时间点", ghost=True)
        self.btn_add.setFixedHeight(28)
        self.btn_add.clicked.connect(lambda: self._add_row("", "stop"))
        arow.addWidget(self.btn_add)
        arow.addStretch(1)
        self.body.addLayout(arow)

        delay_opts = [(str(v), "%d 秒" % v) for v in (5, 10, 15, 30, 60, 120, 300, 600)]
        cur_delay = str(max(5, min(600, int(self.result_delay))))
        if cur_delay not in [k for k, _ in delay_opts]:
            delay_opts.append((cur_delay, cur_delay + " 秒"))
            delay_opts.sort(key=lambda kv: int(kv[0]))
        drow = QHBoxLayout()
        drow.setSpacing(8)
        drow.addWidget(_label("动作前倒计时", 12), 1)
        self.combo_delay = ThemedCombo(delay_opts, cur_delay, 118)
        drow.addWidget(self.combo_delay)
        self.body.addLayout(drow)
        self.body.addWidget(_label(
            "到点后先停止并清理队列，再进入倒计时；倒计时结束自动执行动作，也可点「立即执行」或「取消」。",
            10, "text_muted", wrap=True))

        self.lbl_err = _label("", 11, "danger", wrap=True)
        self.body.addWidget(self.lbl_err)
        self.add_footer()

    def _add_row(self, time_txt: str, action: str) -> None:
        row_w = QWidget()
        lay = QHBoxLayout(row_w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        ed = _line_edit("HH:MM", time_txt)
        ed.setFixedWidth(86)
        combo = ThemedCombo(list(qe.PAUSE_ACTIONS),
                            action if action in qe.PAUSE_ACTION_TEXT else "stop", 132)
        btn_del = _btn("移除", ghost=True)
        btn_del.setFixedHeight(28)
        lay.addWidget(_label("时间", 11, "text_muted"))
        lay.addWidget(ed)
        lay.addWidget(_label("动作", 11, "text_muted"))
        lay.addWidget(combo)
        lay.addStretch(1)
        lay.addWidget(btn_del)
        entry = {"widget": row_w, "ed": ed, "combo": combo}
        self._rows.append(entry)
        btn_del.clicked.connect(lambda _=False, e=entry: self._remove_row(e))
        self._rows_lay.insertWidget(self._rows_lay.count() - 1, row_w)

    def _remove_row(self, entry: dict) -> None:
        if entry in self._rows:
            self._rows.remove(entry)
        w = entry.get("widget")
        if w is not None:
            w.hide()
            w.setParent(None)
            w.deleteLater()

    def accept(self) -> None:
        rules = []
        seen = {}
        for e in self._rows:
            raw = e["ed"].text().strip()
            t = qe.norm_hhmm(raw)
            if not t:
                self.lbl_err.setText("时间格式应为 HH:MM（如 23:00）")
                return
            act = e["combo"].value()
            if act not in qe.PAUSE_ACTION_TEXT:
                self.lbl_err.setText("动作无效")
                return
            if t in seen:
                if seen[t] == act:
                    continue
                self.lbl_err.setText("同一时间点只能设置一个动作：%s" % t)
                return
            seen[t] = act
            rules.append({"time": t, "action": act})
        if len(rules) > qe.PAUSE_RULES_MAX:
            self.lbl_err.setText("最多设置 %d 条规则" % qe.PAUSE_RULES_MAX)
            return
        self.lbl_err.setText("")
        self.result_rules = rules
        self.result_delay = int(self.combo_delay.value() or 30)
        super().accept()


class GlobalSettingsDialog(ThemedDialog):
    """队列全局设置（默认值）。"""

    def __init__(self, parent, cfg: dict):
        super().__init__(parent, "队列全局设置", 500)
        self.cfg = cfg
        s = qe.queue_cfg(cfg)["settings"]
        # 配置项较多：内容放进滚动区，保证 768/860 高屏幕底部按钮仍可见
        outer_body = self.body
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setMinimumHeight(360)
        self._scroll.setMaximumHeight(520)
        # 顶部分段切换：常用 / 高级，避免一长串配置挤满屏幕
        tab_row = QHBoxLayout()
        tab_row.setSpacing(10)
        self.seg_tab = SegmentedControl([("common", "常用"), ("advanced", "高级")], "common")
        self.seg_tab.changed.connect(self._switch_tab)
        tab_row.addWidget(self.seg_tab)
        tab_row.addStretch(1)
        outer_body.addLayout(tab_row)
        outer_body.addWidget(self._scroll)

        # 两页挂在同一容器里切换显隐：若用 QScrollArea.setWidget 反复替换，
        # Qt 会析构旧页，切回「常用」时控件全部失效（C++ 对象已删除）。
        self.page_common = QWidget()
        flat(self.page_common)
        self.page_advanced = QWidget()
        flat(self.page_advanced)
        holder = QWidget()
        flat(holder)
        holder_lay = QVBoxLayout(holder)
        holder_lay.setContentsMargins(0, 0, 6, 0)
        holder_lay.setSpacing(0)
        holder_lay.addWidget(self.page_common)
        holder_lay.addWidget(self.page_advanced)
        self._scroll.setWidget(holder)

        common = QVBoxLayout(self.page_common)
        common.setContentsMargins(0, 0, 0, 0)
        common.setSpacing(8)
        advanced = QVBoxLayout(self.page_advanced)
        advanced.setContentsMargins(0, 0, 0, 0)
        advanced.setSpacing(8)
        self.body = common

        def _row(lay: QVBoxLayout, title: str, widget: QWidget, hint: str = ""):
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addWidget(_label(title, 12), 1)
            if hint:
                row.addWidget(_label(hint, 10, "text_muted"))
            row.addWidget(widget)
            lay.addLayout(row)

        self.body.addWidget(_label("全局刷新时间（仅对未单独设置刷新时间的任务生效；HH:MM）",
                                   11, "text_muted"))
        self.ed_refresh = _line_edit("04:00", s.get("default_refresh_time", "04:00"))
        self.body.addWidget(self.ed_refresh)

        # v1.10.46：队列每天固定时刻自动执行（空 = 关闭）
        qarow = QHBoxLayout()
        qarow.setSpacing(8)
        qarow.addWidget(_label("队列每天自动执行时刻", 12), 1)
        self.ed_queue_auto = _line_edit("HH:MM（留空=关闭）",
                                        s.get("queue_auto_time", ""))
        self.ed_queue_auto.setMaximumWidth(170)
        qarow.addWidget(self.ed_queue_auto)
        self.body.addLayout(qarow)
        self.body.addWidget(_label(
            "到点自动执行一轮队列（当天只执行一次；正在运行或等待刷新点时跳过）。",
            10, "text_muted", wrap=True))

        # 合并原「结束后自动检查日志 / 队列结束时触发一次日常检查」两个开关
        self.seg_end_check = SegmentedControl(
            [("none", "不检查"), ("final", "仅日常检查"), ("rerun", "检查并自动重跑")],
            "rerun" if s.get("auto_rerun", True)
            else ("final" if s.get("final_check", True) else "none"))
        self.seg_end_check.changed.connect(self._sync_end_check)
        erow = QHBoxLayout()
        erow.setSpacing(8)
        erow.addWidget(_label("结束后检查", 12), 1)
        erow.addWidget(self.seg_end_check)
        self.body.addLayout(erow)
        self.body.addWidget(_label(
            "启动队列前按各任务刷新时间核对该周期日志：已完成跳过、未完成执行；"
            "自动重跑每项每周期 1 次（最多），手动执行时所有未完成项全部再跑一次；"
            "运行中可继续编辑，到刷新点的任务每 30 秒自动重估并入队。",
            10, "text_muted", wrap=True))

        frow = QHBoxLayout()
        frow.setSpacing(10)
        self.sw_final_notify = ToggleSwitch(bool(s.get("final_check_notify", False)))
        self.sw_final_notify.toggled.connect(self._sync_end_check)
        frow.addWidget(self.sw_final_notify)
        frow.addWidget(_label("结束后发送通知（日常检查）", 12))
        frow.addStretch(1)
        self.body.addLayout(frow)

        # 任务失败本地弹窗提醒（v1.10.45）
        self.sw_win_notify = ToggleSwitch(bool(s.get("win_notify_failed", True)))
        wrow = QHBoxLayout()
        wrow.setSpacing(10)
        wrow.addWidget(self.sw_win_notify)
        wrow.addWidget(_label("任务失败时 Windows 弹窗提醒", 12))
        wrow.addStretch(1)
        self.body.addLayout(wrow)
        self.body.addWidget(_label(
            "任务最终失败（重跑耗尽）时在系统托盘弹窗提醒，不用一直盯着窗口；"
            "远程推送（如钉钉）不受影响，两者可同时开。", 10, "text_muted", wrap=True))

        # WeGame 需要重新登录时推送提醒（v1.10.51）
        self.sw_wegame_notify = ToggleSwitch(bool(s.get("wegame_login_notify", True)))
        wgrow = QHBoxLayout()
        wgrow.setSpacing(10)
        wgrow.addWidget(self.sw_wegame_notify)
        wgrow.addWidget(_label("WeGame 需要重新登录时推送提醒", 12))
        wgrow.addStretch(1)
        self.body.addLayout(wgrow)
        self.body.addWidget(_label(
            "龙息神迹任务检测到 WeGame 登录窗口并提前结束时，发托盘气泡与钉钉消息"
            "提醒你重新登录；关闭后只在队列日志里记录。", 10, "text_muted", wrap=True))

        # 调度异常中止推送提醒（v1.10.55）
        self.sw_abort_notify = ToggleSwitch(bool(s.get("abort_notify", True)))
        arow = QHBoxLayout()
        arow.setSpacing(10)
        arow.addWidget(self.sw_abort_notify)
        arow.addWidget(_label("队列调度异常中止时推送提醒", 12))
        arow.addStretch(1)
        self.body.addLayout(arow)
        self.body.addWidget(_label(
            "调度主循环连续异常熔断中止本轮队列时，立即发托盘气泡与钉钉消息"
            "（附最后错误摘要）；凌晨无人值守发生异常也能第一时间收到。"
            "关闭后只在队列日志里记录。", 10, "text_muted", wrap=True))
        self.lbl_final_notify = _label(
            "开启后队列结束时的日常检查会按「设置 → 通知」里的渠道与"
            "「额外通知」档位发送一次最终结果汇总；即使当天此前已推送过，"
            "会话结束时仍会再发一次（额外通知档位为「不发送」时除外）。"
            "自动化的结束汇总通知不受影响。",
            10, "text_muted", wrap=True)
        self.body.addWidget(self.lbl_final_notify)

        qrow = QHBoxLayout()
        qrow.setSpacing(10)
        self.sw_quit_after = ToggleSwitch(bool(s.get("quit_after_run", True)))
        qrow.addWidget(self.sw_quit_after)
        qrow.addWidget(_label("队列执行结束后自动退出程序", 12))
        qrow.addStretch(1)
        self.body.addLayout(qrow)

        srow = QHBoxLayout()
        srow.setSpacing(10)
        self.sw_show = ToggleSwitch(bool(s.get("show_completed", False)))
        srow.addWidget(self.sw_show)
        srow.addWidget(_label("执行窗口默认显示已完成任务", 12))
        srow.addStretch(1)
        self.body.addLayout(srow)

        self._pause_rules = [dict(r) for r in (s.get("force_pause_rules") or [])
                             if isinstance(r, dict)]
        self._pause_delay = int(s.get("force_pause_delay_sec", 30) or 30)
        prow = QHBoxLayout()
        prow.setSpacing(8)
        prow.addWidget(_label("定时强制暂停", 12), 1)
        self.lbl_pause = _label("", 10, "text_muted")
        prow.addWidget(self.lbl_pause)
        self.btn_pause = _btn("编辑", ghost=True)
        self.btn_pause.setFixedHeight(28)
        self.btn_pause.clicked.connect(self._edit_pause_rules)
        prow.addWidget(self.btn_pause)
        self.body.addLayout(prow)
        self._refresh_pause_label()

        # ---------- 高级：调度与重试参数 ----------
        self.body = advanced
        self.body.addWidget(_label("调度与超时（一般保持默认）", 11, "text_muted"))
        self.spin_timeout = NumberStepper(int(s.get("default_timeout_min") or 30),
                                          1, 1440, 1, " 分钟", 116)
        _row(self.body, "默认超时时间", self.spin_timeout, "单任务留空/0 时使用")
        self.spin_delay = NumberStepper(int(s.get("bg_delay_sec") or 0),
                                        0, 60, 1, " 秒", 116)
        _row(self.body, "后台启动后延迟", self.spin_delay, "后台进程起成功后至少等多久再起前台")
        self.spin_bg_ready = NumberStepper(
            int(s.get("bg_ready_timeout_sec")
                if s.get("bg_ready_timeout_sec") is not None else 60),
            0, 600, 5, " 秒", 116)
        _row(self.body, "后台就绪等待上限", self.spin_bg_ready,
             "等后台程序与游戏进程全部拉起再起前台；超时则继续")
        self.spin_retries = NumberStepper(int(s.get("max_retries") or 0),
                                          0, 10, 1, " 次", 116)
        _row(self.body, "失败自动重跑上限", self.spin_retries, "每次执行会话内")
        self.spin_retry_delay = NumberStepper(
            int(s.get("retry_delay_sec") if s.get("retry_delay_sec") is not None else 30),
            0, 600, 5, " 秒", 116)
        _row(self.body, "重跑前等待", self.spin_retry_delay,
             "失败后先等多久再二次启动（0 = 立即重跑）")
        self.spin_conc = NumberStepper(int(s.get("concurrency") or 2),
                                       1, 2, 1, " 个", 116)
        _row(self.body, "并发上限", self.spin_conc, "默认 2（预留可配）")
        self.combo_finish_mode = ThemedCombo(
            [(k, qe.FINISH_MODE_TEXT[k]) for k in qe.FINISH_MODES],
            s.get("finish_mode", "script_closed"), 210)
        _row(self.body, "结束判定", self.combo_finish_mode, "任务何时算结束")
        self.body.addWidget(_label(
            "结束判定：脚本进程退出 = 任务程序退出即算结束（不看返回码，"
            "启动后秒退且返回码非 0 判失败）；游戏退出 = 盯游戏进程，程序运行时"
            "游戏进程退出即算结束（至少运行 5 秒）；游戏或脚本进程退出 = 任一满足"
            "即结束。任务结束（完成/失败/超时/停止）后都会关闭该任务对应的游戏或"
            "模拟器（模拟器按 M9A 配置的多开号精确关闭）。",
            10, "text_muted", wrap=True))

        # ---------- 高级：智能看护（v1.10.53） ----------
        self.body.addWidget(_label("智能看护（队列执行自动止损与现场留证）",
                                   11, "text_muted"))
        self.sw_adaptive = ToggleSwitch(bool(s.get("adaptive_timeout", True)))
        arow = QHBoxLayout()
        arow.setSpacing(10)
        arow.addWidget(self.sw_adaptive)
        arow.addWidget(_label("按历史成功耗时自适应超时", 12))
        arow.addStretch(1)
        self.body.addLayout(arow)
        self.body.addWidget(_label(
            "任务有 3 次以上成功耗时记录时取 2×P90 估算（下限 20 分钟、不超过默认超时）；"
            "单独设置了超时时间的任务始终按手动值。", 10, "text_muted", wrap=True))
        self.spin_silence = NumberStepper(
            int(s.get("silence_timeout_min")
                if s.get("silence_timeout_min") is not None else 3),
            0, 240, 1, " 分钟", 116)
        _row(self.body, "日志静默看门狗", self.spin_silence,
             "0 = 关闭；输出流+自动化日志均无变化才判卡死")
        self.spin_repeat = NumberStepper(
            int(s.get("repeat_line_limit")
                if s.get("repeat_line_limit") is not None else 50),
            0, 1000, 10, " 行", 116)
        _row(self.body, "连续重复行判失败", self.spin_repeat,
             "0 = 关闭；连续相同行数达阈值且持续 3 分钟才终止任务")
        self.sw_fail_detect = ToggleSwitch(bool(s.get("fail_detect", True)))
        fdrow = QHBoxLayout()
        fdrow.setSpacing(10)
        fdrow.addWidget(self.sw_fail_detect)
        fdrow.addWidget(_label("失败输出早判", 12))
        fdrow.addStretch(1)
        self.body.addLayout(fdrow)
        self.spin_fail_grace = NumberStepper(
            int(s.get("fail_detect_grace_sec")
                if s.get("fail_detect_grace_sec") is not None else 30),
            5, 600, 5, " 秒", 116)
        _row(self.body, "失败输出早判宽限", self.spin_fail_grace,
             "输出命中失败标记后等进程自退的时间")
        self.body.addWidget(_label(
            "输出中出现「任务流程失败」「停止前状态：FAILED/NOT_STARTED」等标记时，"
            "等宽限秒数后进程仍未退出即提前结束并按失败记（不等超时）；"
            "静默看门狗同时监控队列输出流与任务自身自动化日志，两者都超过阈值无变化才判卡死，"
            "任一通道只要产出过内容即启用；连续重复行按去时间戳/进程号/数字后的行文本计数，"
            "且须持续 3 分钟（MuMu 高频轮询行须连续 500 行并持续 3 分钟）才判卡死，"
            "避免启动阶段高速刷屏误杀。",
            10, "text_muted", wrap=True))
        self.sw_failshot = ToggleSwitch(bool(s.get("failshot", True)))
        fsrow = QHBoxLayout()
        fsrow.setSpacing(10)
        fsrow.addWidget(self.sw_failshot)
        fsrow.addWidget(_label("失败 / 超时现场取证", 12))
        fsrow.addStretch(1)
        self.body.addLayout(fsrow)
        self.body.addWidget(_label(
            "失败或超时时截一张桌面图（queue_logs/failshots，保留 7 天），并在日志记录"
            "当时的前台窗口、可见窗口、ACE 反作弊驻留与相关进程。",
            10, "text_muted", wrap=True))
        self.sw_ace = ToggleSwitch(bool(s.get("ace_cleanup", True)))
        acrow = QHBoxLayout()
        acrow.setSpacing(10)
        acrow.addWidget(self.sw_ace)
        acrow.addWidget(_label("ACE 反作弊残留自动清理", 12))
        acrow.addStretch(1)
        self.body.addLayout(acrow)
        self.body.addWidget(_label(
            "终末地任务结束后、以及前台任务启动前，检查 ACE 服务/驱动是否残留并尝试停止；"
            "清不掉时写告警日志提醒重启电脑。", 10, "text_muted", wrap=True))

        self._sync_end_check()
        self._switch_tab("common")
        self.body = outer_body
        self.lbl_err = _label("", 11, "danger", wrap=True)
        self.body.addWidget(self.lbl_err)
        self.add_footer()

    def _switch_tab(self, key: str) -> None:
        show_common = key == "common"
        self.page_common.setVisible(show_common)
        self.page_advanced.setVisible(not show_common)

    def _sync_end_check(self, *_):
        enabled = self.seg_end_check.value() != "none"
        self.sw_final_notify.setEnabled(enabled)
        self.lbl_final_notify.setEnabled(enabled)

    def _refresh_pause_label(self) -> None:
        if not self._pause_rules:
            self.lbl_pause.setText("未设置")
            return
        parts = []
        for r in self._pause_rules[:3]:
            parts.append("%s %s" % (r.get("time") or "",
                                    qe.PAUSE_ACTION_TEXT.get(r.get("action"), "?")))
        txt = "；".join(parts)
        if len(self._pause_rules) > 3:
            txt += " 等 %d 条" % len(self._pause_rules)
        self.lbl_pause.setText(txt)

    def _edit_pause_rules(self) -> None:
        dlg = ForcePauseSettingsDialog(self, self._pause_rules, self._pause_delay)
        if dlg.exec():
            self._pause_rules = dlg.result_rules
            self._pause_delay = int(dlg.result_delay)
            self._refresh_pause_label()

    def accept(self) -> None:
        rt = qe.norm_hhmm(self.ed_refresh.text())
        if not rt:
            self.lbl_err.setText("全局刷新时间格式应为 HH:MM（如 04:00）")
            return
        qa_raw = self.ed_queue_auto.text().strip()
        qa = qe.norm_hhmm(qa_raw) if qa_raw else ""
        if qa_raw and not qa:
            self.lbl_err.setText("队列自动执行时刻格式应为 HH:MM（如 03:00），留空关闭")
            return
        s = qe.queue_cfg(self.cfg)["settings"]
        s["queue_auto_time"] = qa
        s["default_refresh_time"] = rt
        s["default_timeout_min"] = int(self.spin_timeout.value())
        s["bg_delay_sec"] = int(self.spin_delay.value())
        s["bg_ready_timeout_sec"] = int(self.spin_bg_ready.value())
        s["max_retries"] = int(self.spin_retries.value())
        s["retry_delay_sec"] = int(self.spin_retry_delay.value())
        s["concurrency"] = int(self.spin_conc.value())
        s["finish_mode"] = self.combo_finish_mode.value()
        s["show_completed"] = bool(self.sw_show.isChecked())
        s["quit_after_run"] = bool(self.sw_quit_after.isChecked())
        end_check = self.seg_end_check.value()
        s["auto_rerun"] = end_check == "rerun"
        s["final_check"] = end_check in ("final", "rerun")
        s["final_check_notify"] = (end_check != "none"
                                   and bool(self.sw_final_notify.isChecked()))
        s["win_notify_failed"] = bool(self.sw_win_notify.isChecked())
        s["wegame_login_notify"] = bool(self.sw_wegame_notify.isChecked())
        s["abort_notify"] = bool(self.sw_abort_notify.isChecked())
        s["force_pause_rules"] = [dict(r) for r in self._pause_rules]
        s["force_pause_delay_sec"] = int(self._pause_delay)
        # v1.10.53 智能看护
        s["adaptive_timeout"] = bool(self.sw_adaptive.isChecked())
        s["silence_timeout_min"] = int(self.spin_silence.value())
        s["repeat_line_limit"] = int(self.spin_repeat.value())
        s["fail_detect"] = bool(self.sw_fail_detect.isChecked())
        s["fail_detect_grace_sec"] = int(self.spin_fail_grace.value())
        s["failshot"] = bool(self.sw_failshot.isChecked())
        s["ace_cleanup"] = bool(self.sw_ace.isChecked())
        super().accept()


class ManualRunDialog(ThemedDialog):
    """手动启动队列的执行选项：本次会话的失败自动重跑上限（不改全局设置）。"""

    def __init__(self, parent, settings: dict, n_executable: int = 0,
                 tag_label: str = ""):
        super().__init__(parent, "启动队列 · 本次执行选项", 470)
        s = settings or {}
        self.body.setSpacing(12)
        self.body.addWidget(_label(
            "本次手动执行可单独调整失败自动重跑上限，仅对这一轮生效，不会改动全局设置。",
            11, "text_muted", wrap=True))
        scope = " · 已选标签：%s" % tag_label if tag_label else ""
        self.body.addWidget(_label(
            "本轮预计参与：%d 项可执行任务%s" % (n_executable, scope),
            12, "text", bold=True))

        retry = QWidget()
        rl = QHBoxLayout(retry)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(10)
        rl.addWidget(_label("失败自动重跑上限", 12), 1)
        self.spin_retries = NumberStepper(
            int(s.get("max_retries") if s.get("max_retries") is not None else 1),
            0, 10, 1, " 次", 116)
        rl.addWidget(self.spin_retries)
        self.body.addWidget(retry)
        self.body.addWidget(_label(
            "每次执行会话内，单个任务失败后最多自动重跑的次数（0 = 不自动重跑）。",
            10, "text_muted", wrap=True))

        delay_w = QWidget()
        dl = QHBoxLayout(delay_w)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(10)
        dl.addWidget(_label("重跑前等待", 12), 1)
        self.spin_delay = NumberStepper(
            int(s.get("retry_delay_sec") if s.get("retry_delay_sec") is not None else 30),
            0, 600, 5, " 秒", 116)
        dl.addWidget(self.spin_delay)
        self.body.addWidget(delay_w)
        self.body.addWidget(_label("失败后先等多久再二次启动（0 = 立即重跑）。",
                                   10, "text_muted", wrap=True))
        self.add_footer(ok_text="开始执行")

    def options(self) -> dict:
        return {"max_retries": int(self.spin_retries.value()),
                "retry_delay_sec": int(self.spin_delay.value())}


# ============================================================ 队列项卡片

class QueueItemCard(Card):
    """手动列表里的一项。"""

    edited = Signal(str)
    removed = Signal(str)
    moved = Signal(str, int)
    toggled = Signal(str, bool)
    run_requested = Signal(str)

    def __init__(self, index: int, total: int, item: dict, tags: list, st: dict,
                 settings: dict, executable: bool, reason: str, cycle_done: bool = False,
                 deps_names: list | None = None, parent=None):
        super().__init__(parent, padding=0)
        self.item = item
        self.executable = bool(executable)
        self.cycle_done = bool(cycle_done)
        self._kind = qe.item_sched_kind(item.get("tags") or [], tags or [])
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        body = QVBoxLayout()
        body.setContentsMargins(16, 10, 14, 10)
        body.setSpacing(5)
        self.lay.addLayout(body)

        iid = item.get("id") or ""
        top = QHBoxLayout()
        top.setSpacing(5)
        idx_lbl = _label("%02d" % (index + 1), 11, "accent", bold=True)
        idx_lbl.setFixedWidth(22)
        top.addWidget(idx_lbl)
        top.addWidget(_label(item.get("name") or "未命名任务", 13, "text", bold=True))
        tag_ids = item.get("tags") or []
        for tid in tag_ids:
            t = qe.find_tag(tags, tid)
            if t is not None:
                top.addWidget(_TagBadge(t["name"], t.get("kind")))
        if not tag_ids:
            top.addWidget(_TagBadge("无标签 · 按前台", qe.KIND_SPECIAL))
        # v1.10.46 依赖可视化：前置任务以「前置：名称」小badge展示在标签后
        if deps_names:
            dep_badge = _TagBadge("前置：" + "、".join(deps_names), qe.KIND_SPECIAL)
            dep_badge.setToolTip("执行前需等待前置任务完成：" + "、".join(deps_names))
            self.dep_badge = dep_badge
            top.addWidget(dep_badge)
        if executable:
            top.addWidget(_StatusBadge("可执行", True))
            # 原因说明单行省略 + tooltip（长原因会把行顶宽）
            reason_lbl = ElideLabel(reason)
            rf = QFont("Microsoft YaHei UI")
            rf.setPixelSize(10)
            reason_lbl.setFont(rf)
            reason_lbl.setToolTip(reason)
            reason_lbl.setProperty("_fg_key", "text_dim")
            tint(reason_lbl, THEME.p.text_dim)
            top.addWidget(reason_lbl, 1)
        top.addStretch(1)

        # v1.10.36：单独运行按钮（不经过队列调度，立即启动该任务程序）
        btn_run = _mini_btn(GLYPH["play"], "单独运行此程序（不经过队列调度，立即启动）")
        btn_up = _mini_btn(GLYPH["chevron_up"], "上移")
        btn_down = _mini_btn(GLYPH["chevron_down"], "下移")
        btn_edit = _mini_btn(GLYPH["edit"], "编辑")
        btn_del = _mini_btn(GLYPH["delete"], "删除（有确认）", danger=True)
        self.btn_run = btn_run
        btn_up.setEnabled(index > 0)
        btn_down.setEnabled(index < total - 1)
        top.addWidget(btn_run)
        top.addWidget(btn_up)
        top.addWidget(btn_down)
        top.addWidget(btn_edit)
        top.addWidget(btn_del)
        self.sw = ToggleSwitch(bool(item.get("enabled", True)))
        self.sw.setToolTip("启用 / 停用该任务：停用后不参与队列执行，配置保留")
        top.addWidget(self.sw)
        btn_run.clicked.connect(lambda: self.run_requested.emit(iid))
        btn_up.clicked.connect(lambda: self.moved.emit(iid, -1))
        btn_down.clicked.connect(lambda: self.moved.emit(iid, 1))
        btn_edit.clicked.connect(lambda: self.edited.emit(iid))
        btn_del.clicked.connect(lambda: self.removed.emit(iid))
        self.sw.toggled.connect(lambda on: self.toggled.emit(iid, on))
        body.addLayout(top)

        # 次行：命令（左）+ 排期与运行记录（右），单行省略、完整内容进 tooltip
        path = item.get("path") or ""
        cmd_txt = path + ((" " + item.get("args")) if item.get("args") else "")
        mid = QHBoxLayout()
        mid.setSpacing(8)
        path_lbl = ElideLabel(cmd_txt)
        f = QFont("Consolas")
        f.setPixelSize(10)
        path_lbl.setFont(f)
        path_lbl.setToolTip(cmd_txt)
        path_lbl.setProperty("_fg_key", "text_dim")
        tint(path_lbl, THEME.p.text_dim)
        mid.addWidget(path_lbl, 1)

        settings = settings or {}
        rt = qe.item_refresh_time(item, settings)
        tmo = qe.item_timeout_min(item, settings)
        meta = ("刷新 %s · 超时 %g 分 · 上次成功 %s · 上次失败 %s · 失败 %d 次"
                % (rt, tmo,
                   st.get("last_success") or "从未成功",
                   st.get("last_failure") or "—",
                   int(st.get("fail_count") or 0)))
        tail = str(st.get("last_output_tail") or "")
        # 右侧运行信息：单行省略 + 完整内容 tooltip（窄窗口不再互相挤压）
        meta_lbl = ElideLabel(meta)
        mf2 = QFont("Microsoft YaHei UI")
        mf2.setPixelSize(10)
        meta_lbl.setFont(mf2)
        meta_lbl.setToolTip(meta + (("\n\n上次失败输出末尾：\n" + tail) if tail else ""))
        meta_lbl.setProperty("_fg_key", "text_muted")
        tint(meta_lbl, THEME.p.text_muted)
        mid.addWidget(meta_lbl)
        body.addLayout(mid)

        # 不可执行时才占第三行：状态原因一眼可见，可执行卡片保持两行紧凑
        if not executable:
            srow = QHBoxLayout()
            srow.setSpacing(6)
            srow.addWidget(_StatusBadge("不可执行", False))
            srow.addWidget(_label(reason, 10, "text_muted", wrap=True), 1)
            body.addLayout(srow)

    def bar_color(self) -> str:
        """左侧日常结果色条：已执行=绿 / 可执行=蓝 / 未完成=红。"""
        p = THEME.p
        return (p.success if self.cycle_done else
                p.accent if self.executable else p.danger)

    def paintEvent(self, e) -> None:
        """左侧日常结果色条：已执行=绿 / 可执行=蓝 / 未完成=红。"""
        super().paintEvent(e)
        col = self.bar_color()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        bar = QRectF(1.5, 9.0, 3.0, max(4.0, self.height() - 18.0))
        path = QPainterPath()
        path.addRoundedRect(bar, 1.5, 1.5)
        painter.fillPath(path, qc(col, 0.85))
        painter.end()


# ============================================================ 队列页

class QueuePage(QWidget):
    """队列执行页：手动添加列表 + 标签管理 + 全局设置 + 可执行状态。"""

    config_changed = Signal()
    run_requested = Signal(object)
    stop_requested = Signal()
    pause_requested = Signal(bool)          # v1.10.46：暂停 / 继续
    retry_failed_requested = Signal()       # v1.10.46：只重跑上一轮失败 / 超时任务
    toast_msg = Signal(str)

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._filter_tag_id = ""
        self._filter_sig = None
        self._sort_mode = "exec_first"
        self._n_executable = 0
        self._display_order: list[int] = []
        self._running = False
        self._paused = False
        self._cards: list = []
        self.check_states_provider = None    # v1.10.17：由 app 注入「最近检查结果」来源
        self.cycle_meta_provider = None      # v1.10.26：按周期日志判定的元信息
        self._build_ui()
        self.reload()

    # ---------- 结构 ----------
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(5)

        self._bar_card = QFrame()
        bc_lay = QVBoxLayout(self._bar_card)
        bc_lay.setContentsMargins(12, 8, 12, 8)
        bc_lay.setSpacing(0)
        self._bar = FlowLayout(spacing=5)
        # 摘要可省略收缩：按钮组最小总宽已经很满（1120 内宽 860，各控件
        # 最小宽合计 ~807），摘要再不可缩就差几像素把尾部按钮挤到第二行
        self.summary_lbl = ElideLabel("")
        sf = self.summary_lbl.font()
        sf.setPixelSize(12)
        sf.setBold(True)
        self.summary_lbl.setFont(sf)
        self.summary_lbl.setToolTip("")
        self._bar.addWidget(self.summary_lbl)
        self._bar.addStretch(1)
        self.combo_sort = ThemedCombo([("exec_first", "可执行优先"), ("custom", "自定义顺序")],
                                      "exec_first", 96, height=30)
        self.combo_sort.changed.connect(self._on_sort_changed)
        self._bar.addWidget(self.combo_sort)
        self.combo_filter = ThemedCombo([("", "全部标签")], "", 106, height=30)
        self.combo_filter.changed.connect(self._on_filter_changed)
        self._bar.addWidget(self.combo_filter)
        self.btn_add = _compact_btn("＋ 添加", ghost=True)
        self.btn_add.clicked.connect(self._add_item)
        self._bar.addWidget(self.btn_add)
        self.btn_import_prog = _compact_btn("导入", ghost=True)
        self.btn_import_prog.setToolTip("把「自动化 → 程序库」里的程序批量加入队列；"
                                        "填了模拟器进程名的自动打前台标签")
        self.btn_import_prog.clicked.connect(self._import_from_programs)
        self._bar.addWidget(self.btn_import_prog)
        self.btn_preview = _compact_btn("预览", ghost=True)
        self.btn_preview.setToolTip("按真实调度规则模拟执行顺序：谁先谁后、谁和谁并发、预计用时")
        self.btn_preview.clicked.connect(self._open_preview)
        self._bar.addWidget(self.btn_preview)
        # 标签 / 设置收进「配置」下拉（低频配置不占顶栏一席）
        self.btn_more = _compact_btn("配置 ▾", ghost=True)
        self.btn_more.setToolTip("标签管理 / 队列全局设置")
        self.btn_more.clicked.connect(self._open_config_menu)
        self._bar.addWidget(self.btn_more)
        self.btn_run = _compact_btn("▶ 执行", primary=True)
        self.btn_run.clicked.connect(self._on_run_clicked)
        self._bar.addWidget(self.btn_run)
        self.btn_stop = _compact_btn("■ 停止", danger=True)
        self.btn_stop.clicked.connect(self.stop_requested.emit)
        self.btn_stop.setVisible(False)
        self._bar.addWidget(self.btn_stop)
        self.btn_pause = _compact_btn("⏸ 暂停", ghost=True)
        self.btn_pause.setToolTip("暂停调度：运行中的任务照常结束，待跑任务保留，继续后接着执行")
        self.btn_pause.clicked.connect(self._on_pause_clicked)
        self.btn_pause.setVisible(False)
        self._bar.addWidget(self.btn_pause)
        self.btn_retry_failed = _compact_btn("重试失败", ghost=True)
        self.btn_retry_failed.setToolTip("只重跑上一轮失败 / 超时的任务（不重跑全部）")
        self.btn_retry_failed.clicked.connect(self.retry_failed_requested.emit)
        self._bar.addWidget(self.btn_retry_failed)
        bc_lay.addLayout(self._bar)
        outer.addWidget(self._bar_card)

        # 状态行仅在有运行/筛选提示时显示，平时收起避免常驻空白
        self.status_lbl = _label("", 11, "text_muted")
        self.status_lbl.setVisible(False)
        outer.addWidget(self.status_lbl)

        # 列表区块标题（层次分隔）
        head_row = QHBoxLayout()
        head_row.setContentsMargins(4, 6, 4, 0)
        head_row.setSpacing(6)
        self._list_bar = QFrame()
        self._list_bar.setFixedSize(4, 14)
        head_row.addWidget(self._list_bar)
        head_row.addWidget(_label("任务列表", 13, "text", bold=True))
        self.list_hint_lbl = _label("按从上到下顺序调度 · 支持单独运行与运行中热加入",
                                    10, "text_muted")
        head_row.addWidget(self.list_hint_lbl)
        head_row.addStretch(1)
        outer.addLayout(head_row)

        self.list_holder = QWidget()
        self.list_lay = QVBoxLayout(self.list_holder)
        self.list_lay.setContentsMargins(0, 0, 2, 0)
        self.list_lay.setSpacing(5)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        # v1.10.49：窗口收窄时显示横向滚动条而不是静默裁掉行尾开关/按钮
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        sc.setWidget(self.list_holder)
        outer.addWidget(sc, 1)
        self._style_hierarchy()

    def _style_hierarchy(self) -> None:
        """工具栏卡片 / 列表标题色条层级样式（v1.10.36）。"""
        p = THEME.p
        scoped(self._bar_card,
               f"background:{rgba(p.text, 0.032)};"
               f"border:1px solid {rgba(p.border, 0.10)};border-radius:10px;")
        scoped(self._list_bar, f"background:{p.accent};border-radius:2px;")

    # ---------- 数据 / 刷新 ----------
    def _rebuild_filter_combo(self) -> None:
        q = qe.queue_cfg(self.cfg)
        items = [("", "全部标签")] + [(t["id"], t["name"]) for t in q["tags"]]
        ids = [i for i, _ in items]
        if self._filter_tag_id not in ids:
            self._filter_tag_id = ""
        old = self.combo_filter
        idx = self._bar.indexOf(old)
        new = ThemedCombo(items, self._filter_tag_id, 106, height=30)
        new.changed.connect(self._on_filter_changed)
        self._bar.removeWidget(old)
        old.deleteLater()
        self._bar.insertWidget(idx, new)
        self.combo_filter = new

    def reload(self) -> None:
        """重建列表卡片与摘要（保存 / 切换筛选 / 状态变化后调用）。"""
        q = qe.queue_cfg(self.cfg)
        tags = q["tags"]
        settings = q["settings"]
        sig = tuple((t["id"], t["name"]) for t in tags)
        if sig != self._filter_sig:
            self._filter_sig = sig
            self._rebuild_filter_combo()

        # 占位提示是 QLabel，先隐藏再 deleteLater，避免重建瞬间旧字残留
        while self.list_lay.count():
            item = self.list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._cards = []

        st = qe.load_queue_state()
        now = time.time()
        items = q["items"]
        n_exec = 0
        rows = []
        if not items:
            empty = QFrame()
            scoped(empty,
                   f"background:{rgba(THEME.p.text, 0.028)};"
                   f"border:1px solid {rgba(THEME.p.border, 0.09)};border-radius:10px;")
            el = QVBoxLayout(empty)
            el.setContentsMargins(16, 14, 16, 14)
            el.setSpacing(5)
            el.addWidget(_label("还没有任务", 13, "text", bold=True))
            el.addWidget(_label(
                "点「添加」把要自动执行的程序加进来：新任务默认打「前台标签」"
                "（等后台程序与游戏进程全部拉起后逐个运行、结束立刻接下一个）；"
                "打「后台标签」的任务优先启动，结束后等前台结束再起下一个，"
                "无前台时不同设备/游戏的后台可并发（上限 2）。",
                12, "text_dim", wrap=True))
            self.list_lay.addWidget(empty)
        cmeta_all = self._cycle_meta() if callable(getattr(self, "cycle_meta_provider", None)) else None
        id_name = {str(x.get("id") or ""): str(x.get("name") or "未命名任务")
                   for x in items}
        for i, it in enumerate(items):
            iid = it.get("id") or ""
            ist = qe.item_state(st, iid)
            meta = (cmeta_all or {}).get(iid) if cmeta_all is not None else None
            if meta:
                ok, reason = qe.describe_item_status(self.cfg, it, ist, settings, now, meta)
            else:
                ok, reason = qe.judge_executable(it, ist, settings, now)
            if ok and self._filter_tag_id and self._filter_tag_id not in (it.get("tags") or []):
                ok, reason = False, "不满足当前标签筛选"
            if ok:
                n_exec += 1
            rp = qe.latest_refresh_point(now, qe.item_refresh_time(it, settings))
            m = (cmeta_all or {}).get(iid) or {}
            cycle_done = (str(m.get("source") or "") == "log"
                          and float(m.get("match_ts") or 0) >= rp)
            if not cycle_done and str(m.get("source") or "") == "state":
                ls = qe.parse_time(str(ist.get("last_success") or ""))
                cycle_done = ls is not None and ls >= rp
            rows.append((i, it, ist, ok, reason, cycle_done))
        order = (sorted(range(len(rows)), key=lambda k: (not rows[k][3], k))
                 if self._sort_mode == "exec_first" else list(range(len(rows))))
        self._display_order = list(order)
        for disp, k in enumerate(order):
            _orig, it, ist, ok, reason, cycle_done = rows[k]
            deps_names = [id_name.get(str(d), str(d))
                          for d in (it.get("deps") or []) if str(d or "").strip()]
            card = QueueItemCard(disp, len(rows), it, tags, ist, settings,
                                 ok, reason, cycle_done, deps_names=deps_names)
            card.edited.connect(self._edit_item)
            card.removed.connect(self._remove_item)
            card.moved.connect(self._move_item)
            card.toggled.connect(self._toggle_item)
            card.run_requested.connect(self._run_single)
            self.list_lay.addWidget(card)
            self._cards.append(card)
        self._n_executable = n_exec
        self.list_lay.addStretch(1)
        self.summary_lbl.setText("共 %d 项 · 可执行 %d 项" % (len(items), n_exec))
        self.summary_lbl.setToolTip(
            "可执行判定：按各任务日常刷新时间核对当周期日志——日志已完成的跳过；"
            "未完成的执行；自动重跑每项每周期最多 1 次，手动执行可把未完成项全部再跑一次；"
            "点「预览」可模拟真实调度顺序。")
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        has_items = bool(qe.queue_cfg(self.cfg)["items"])
        self.btn_run.setVisible(not self._running)
        self.btn_run.setEnabled(has_items)
        self.btn_stop.setVisible(self._running)
        self.btn_pause.setVisible(self._running)
        self.btn_pause.setText("▶ 继续" if self._paused else "⏸ 暂停")
        self.btn_retry_failed.setEnabled(not self._running and has_items
                                         and self._failed_count() > 0)
        self.btn_retry_failed.setToolTip(
            "只重跑上一轮失败 / 超时的任务（不重跑全部）"
            if self._failed_count() else "上一轮没有失败 / 超时的任务")
        self.btn_preview.setEnabled(not self._running)
        self.btn_more.setEnabled(not self._running)
        # v1.10.24：运行中仍可编辑队列（新增/启用/修改任务会热加入当前轮次），
        # 只有预览与全局设置这类影响规划/调度的入口运行中禁用
        for b in (self.btn_add, self.btn_import_prog):
            b.setEnabled(True)
        self.combo_filter.setEnabled(True)
        for c in self._cards:
            c.setEnabled(True)

    def _failed_count(self) -> int:
        """上一轮队列失败 / 超时的任务数（重试失败按钮的启用条件）。"""
        try:
            recs = qe.last_queue_run_records() or {}
        except Exception:
            return 0
        return sum(1 for r in recs.values()
                   if str(r.get("status") or "") in ("failed", "timeout"))

    def save(self) -> None:
        core.save_config(self.cfg)
        self.config_changed.emit()

    # ---------- 运行状态（由 app.py 调用） ----------
    def set_running(self, running: bool) -> None:
        self._running = bool(running)
        if not running:
            self._paused = False
            self.reload()
        else:
            self._sync_buttons()

    def _on_pause_clicked(self) -> None:
        self._paused = not self._paused
        self.pause_requested.emit(self._paused)
        self._sync_buttons()

    def set_paused(self, paused: bool) -> None:
        """app 侧状态回写（暂停 / 继续）。"""
        self._paused = bool(paused)
        self._sync_buttons()

    def set_status(self, text: str) -> None:
        self.status_lbl.setText(text)
        self.status_lbl.setVisible(bool(text))

    # ---------- 筛选 ----------
    def _on_filter_changed(self, key: str) -> None:
        self._filter_tag_id = key or ""
        self.reload()

    def current_filter_tag_id(self) -> str:
        return self._filter_tag_id

    # ---------- 任务 CRUD ----------
    def _add_item(self) -> None:
        dlg = QueueItemDialog(self.window(), self.cfg)
        if not dlg.exec():
            return
        ok, res = qe.add_item(self.cfg, dlg.data)
        if not ok:
            _NoticeDialog(self.window(), "添加失败", str(res)).exec()
            return
        self.save()
        self.reload()

    def _edit_item(self, item_id: str) -> None:
        it = qe.get_item(self.cfg, item_id)
        if it is None:
            return
        dlg = QueueItemDialog(self.window(), self.cfg, it)
        if not dlg.exec():
            return
        ok, msg = qe.update_item(self.cfg, item_id, dlg.data)
        if not ok:
            _NoticeDialog(self.window(), "保存失败", str(msg)).exec()
            return
        self.save()
        self.reload()

    def _remove_item(self, item_id: str) -> None:
        it = qe.get_item(self.cfg, item_id)
        if it is None:
            return
        dlg = _ConfirmDialog(
            self.window(), "删除任务",
            "确定删除任务「%s」？它的运行状态（上次成功/失败/失败次数）也会一并清除。"
            % (it.get("name") or ""))
        if not dlg.exec():
            return
        qe.delete_item(self.cfg, item_id)
        self.save()
        self.reload()

    def _on_sort_changed(self, *_args) -> None:
        self._sort_mode = self.combo_sort.value()
        self.reload()

    def _on_run_clicked(self) -> None:
        """手动启动队列：弹出本次执行选项（可改重跑上限）。"""
        s = qe.queue_cfg(self.cfg)["settings"]
        tag_obj = qe.find_tag(qe.queue_cfg(self.cfg)["tags"], self._filter_tag_id)
        dlg = ManualRunDialog(
            self.window(), s, n_executable=self._n_executable,
            tag_label=(tag_obj or {}).get("name", ""))
        if dlg.exec():
            self.run_requested.emit(dlg.options())

    def _move_item(self, item_id: str, delta: int) -> None:
        """按当前展示顺序移动；可执行优先时首次手动移动自动切自定义顺序。"""
        q = qe.queue_cfg(self.cfg)
        items = q["items"]
        idx = next((i for i, x in enumerate(items) if str(x.get("id") or "") == item_id), -1)
        if idx < 0:
            return
        order = list(self._display_order) if len(self._display_order) == len(items) else list(range(len(items)))
        pos = order.index(idx)
        tgt = pos + delta
        if tgt < 0 or tgt >= len(order):
            return
        other = order[tgt]
        if self._sort_mode == "exec_first":
            self._sort_mode = "custom"
            self.combo_sort.set_value("custom")
        items[idx], items[other] = items[other], items[idx]
        self.save()
        self.reload()

    def _run_single(self, item_id: str) -> None:
        """单独运行任务程序：不经过队列调度 / 日志判定，立即启动（v1.10.36）。"""
        it = qe.get_item(self.cfg, item_id)
        if it is None:
            return
        pn = str(it.get("program") or "").strip()
        prog = qe.resolve_program_ref(self.cfg, pn) if pn else None
        if pn and prog is None:
            msg = "程序库中不存在「%s」，无法单独运行" % pn
            self.set_status(msg)
            self.toast_msg.emit(msg)
            return
        path = str((prog or {}).get("path") or it.get("path") or "").strip()
        if not path:
            msg = "未填写程序路径，无法单独运行"
            self.set_status(msg)
            self.toast_msg.emit(msg)
            return
        typ = str((prog or {}).get("type") or it.get("type") or "exe")
        if typ == "py":
            typ = "python"
        entry = {
            "name": str(it.get("name") or (prog or {}).get("name") or path),
            "path": path,
            "type": typ,
            "args": str((prog or {}).get("args") if prog is not None else (it.get("args") or "")),
            "interpreter": str((prog or {}).get("interpreter") or "") if prog is not None else "",
        }
        ok, info, pid = automation.launch_program(entry)
        msg = info + (("（PID=%d，不经过队列调度）" % pid) if ok and pid else "")
        self.set_status(msg if ok else ("单独运行失败：" + info))
        self.toast_msg.emit(msg)
        if ok:
            qe.log.write("单独运行任务「%s」：%s（PID=%d，不经过队列调度）"
                         % (entry["name"], path, pid))

    def _toggle_item(self, item_id: str, on: bool) -> None:
        if qe.set_item_enabled(self.cfg, item_id, on):
            self.save()
            self.reload()

    # ---------- 标签 / 全局设置 ----------
    def _open_config_menu(self) -> None:
        """「配置」下拉：标签管理 / 队列全局设置。"""
        from widgets import ThemedMenu
        m = ThemedMenu(self.btn_more)
        a_tags = m.addAction("标签管理…")
        a_set = m.addAction("队列设置…")
        try:
            act = m.exec(self.btn_more.mapToGlobal(
                self.btn_more.rect().bottomLeft()))
        finally:
            m.deleteLater()
        if act is a_tags:
            self._open_tags()
        elif act is a_set:
            self._open_settings()

    def _open_tags(self) -> None:
        dlg = TagManagerDialog(self.window(), self.cfg)
        dlg.changed.connect(self._on_tags_changed)
        dlg.exec()
        self.reload()

    # ---------- 程序库导入 / 预览（v1.10.11） ----------
    def _import_from_programs(self) -> None:
        dlg = _ProgImportQueueDialog(self.window(), self.cfg)
        if not dlg.exec():
            return
        picked = dlg.selected()
        if not picked:
            return
        n, skip = 0, []
        for p in picked:
            data = dlg.planned_item(p)
            ok, res = qe.add_item(self.cfg, data)
            if ok:
                n += 1
            else:
                skip.append("%s：%s" % (p["name"], res))
        self.save()
        self.reload()
        if n:
            msg = "已从程序库导入 %d 个任务（引用条目，路径参数实时同步）" % n
            if skip:
                msg += "；%d 个导入失败（%s）" % (len(skip), "；".join(skip[:3]))
            self.set_status(msg)

    def _open_preview(self) -> None:
        _PlanPreviewDialog(self.window(), self.cfg,
                           self._filter_tag_id,
                           check_states=self._check_states(),
                           cycle_meta=self._cycle_meta()).exec()

    def _cycle_meta(self):
        """按周期日志判定的元信息；没有来源返回 None。"""
        fn = getattr(self, "cycle_meta_provider", None)
        if not callable(fn):
            return None
        try:
            return fn()
        except Exception:
            return None

    def _check_states(self):
        """最近一次日志检查结果 {游戏名: done/failed/unknown}；没有来源返回 None。"""
        fn = getattr(self, "check_states_provider", None)
        if not callable(fn):
            return None
        try:
            return fn()
        except Exception:
            return None

    def _on_tags_changed(self) -> None:
        self.config_changed.emit()
        self.reload()

    def _open_settings(self) -> None:
        dlg = GlobalSettingsDialog(self.window(), self.cfg)
        if dlg.exec():
            self.save()
            self.reload()

    def refresh_theme(self) -> None:
        self._style_hierarchy()
        retint_subtree(self)
        self.reload()

# ============================================================ 定时强制暂停后的电源动作倒计时窗

class _Progress(QWidget):
    """倒计时进度条（0..1）：细圆角条，底色淡、进度用主题强调色。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ratio = 0.0
        self.setFixedHeight(6)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_ratio(self, r: float) -> None:
        try:
            r = float(r)
        except (TypeError, ValueError):
            r = 0.0
        self._ratio = max(0.0, min(1.0, r))
        self.update()

    def paintEvent(self, e):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        rect = QRectF(self.rect())
        painter.setBrush(qc(THEME.p.text, 0.10))
        painter.drawRoundedRect(rect, 3, 3)
        w = rect.width() * self._ratio
        if w > 0.5:
            painter.setBrush(qc(THEME.p.accent, 0.95))
            painter.drawRoundedRect(
                QRectF(rect.left(), rect.top(), max(2.0, w), rect.height()), 3, 3)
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
