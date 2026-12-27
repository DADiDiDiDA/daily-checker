# -*- coding: utf-8 -*-
"""链编排大窗：独立顶层窗，专注步骤编排（v1.10.10）。

- 左侧：链列表（选中/新建/重命名/删除）+ 当前链概览（步骤数、接力配置）；
- 右侧：大卡片步骤时间轴（拖拽排序 / 编辑 / 删除 / 启停 / ▶ 从此步开始）；
- 复用 AutomationPage 的 StepCard / StepDialog / _ChainNameDialog 等组件，
  编辑保存直接写 cfg + 落盘，关窗后主页 reload 同步。
- 运行操作不放在这里：编辑期间运行链应回主页点「运行」（避免双入口竞态）。
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLabel, QPushButton,
                               QVBoxLayout, QWidget)

from theme import GLYPH, THEME, glyph_font, rgba, scoped, tint
from pages import retint_subtree
from widgets import ElideLabel

from queue_page import _btn as q_btn, _label as q_label
from automation_page import (_Badge, _ChainNameDialog, _ConfirmDialog,
                             _EmptyState, _IconBtn, _SectionCard,
                             _restyle_auto_ui, StepCard, StepDialog)

import automation
import chain_relay
import core


def _label(text: str, size: int = 13, color_key: str = "text", bold: bool = False,
           wrap: bool = False) -> QLabel:
    lbl = q_label(text, size, color_key, bold, wrap)
    return lbl


class ChainEditorWindow(QWidget):
    """脚本链编排大窗（独立顶层，非模态）。"""

    config_changed = Signal()        # 保存后通知主页 reload
    run_from_requested = Signal(int)  # ▶ 从某步开始运行（转发给 app）

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent, Qt.Window)
        self.cfg = cfg
        self.setWindowTitle("%s · 链编排" % core.APP_NAME)
        self.setMinimumSize(980, 620)
        self.resize(1180, 800)
        self._current_index = 0
        self._cards: list[StepCard] = []
        self._build_ui()
        self.reload()

    # ---------- 结构 ----------
    def _build_ui(self) -> None:
        self.setAttribute(Qt.WA_StyledBackground, True)
        scoped(self, f"background:{THEME.p.bg};color:{THEME.p.text};")
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 16)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(10)
        self.title_lbl = _label("链编排", 16, "text", bold=True)
        head.addWidget(self.title_lbl)
        head.addWidget(_label(
            "编辑直接生效并保存；「▶」从此步开始运行会回主页启动链并弹出执行窗口。",
            11, "text_muted", wrap=True), 1)
        self.btn_close = q_btn("完成", primary=True)
        self.btn_close.clicked.connect(self.close)
        head.addWidget(self.btn_close)
        root.addLayout(head)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(14)
        root.addLayout(body, 1)

        # 左：链列表
        left_card = _SectionCard("脚本链", "rocket", parent=None, pad=14)
        left_card.setFixedWidth(280)
        self.chain_count_badge = _Badge("0 条", "accent")
        left_card.head_row.addWidget(self.chain_count_badge)
        self.chain_list = QWidget()
        self.chain_lay = QVBoxLayout(self.chain_list)
        self.chain_lay.setContentsMargins(0, 0, 0, 0)
        self.chain_lay.setSpacing(8)
        self.chain_lay.addStretch(1)
        left_card.lay.addWidget(self._wrap_scroll(self.chain_list), 1)
        brow = QHBoxLayout()
        brow.setSpacing(6)
        self.btn_add_chain = q_btn("＋ 新建链", primary=True)
        self.btn_add_chain.setFixedHeight(36)
        self.btn_add_chain.clicked.connect(self._add_chain)
        brow.addWidget(self.btn_add_chain, 1)
        self.btn_rename_chain = _IconBtn(GLYPH["edit"], "重命名当前链")
        self.btn_rename_chain.clicked.connect(self._rename_chain)
        brow.addWidget(self.btn_rename_chain)
        self.btn_del_chain = _IconBtn(GLYPH["delete"], "删除当前链", danger=True)
        self.btn_del_chain.clicked.connect(self._del_chain)
        brow.addWidget(self.btn_del_chain)
        left_card.lay.addLayout(brow)
        body.addWidget(left_card)

        # 右：当前链概览 + 步骤时间轴
        right_w = QWidget()
        rl = QVBoxLayout(right_w)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(10)

        info_card = _SectionCard("", pad=14)
        irow = QHBoxLayout()
        irow.setSpacing(10)
        self.title_chain_lbl = _label("", 17, "text", bold=True)
        irow.addWidget(self.title_chain_lbl, 1)
        self.summary_lbl = _Badge("", "text_dim")
        irow.addWidget(self.summary_lbl)
        self.btn_chain_settings = q_btn("本链设置", ghost=True)
        self.btn_chain_settings.clicked.connect(self._open_chain_settings)
        irow.addWidget(self.btn_chain_settings)
        info_card.lay.addLayout(irow)
        self.relay_lbl = _label("", 11, "text_dim", wrap=True)
        self.relay_lbl.setProperty("_fg_key", "text_dim")
        info_card.lay.addWidget(self.relay_lbl)
        rl.addWidget(info_card)

        steps_card = _SectionCard("步骤编排", "apps",
                                  "按住左侧 ⋮⋮ 拖拽调整顺序", pad=14)
        self.steps_holder = QWidget()
        self.steps_lay = QVBoxLayout(self.steps_holder)
        self.steps_lay.setContentsMargins(0, 0, 0, 0)
        self.steps_lay.setSpacing(10)
        self.steps_scroll = self._wrap_scroll(self.steps_holder)
        steps_card.lay.addWidget(self.steps_scroll, 1)
        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.btn_add_step = q_btn("＋ 添加步骤", primary=True)
        self.btn_add_step.setFixedHeight(38)
        self.btn_add_step.clicked.connect(self._add_step)
        foot.addWidget(self.btn_add_step)
        foot.addStretch(1)
        steps_card.lay.addLayout(foot)
        rl.addWidget(steps_card, 1)

        body.addWidget(right_w, 1)

    def _wrap_scroll(self, inner: QWidget):
        from PySide6.QtWidgets import QFrame, QScrollArea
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
        pending_chain, pending_idx = automation.pending_resume()
        for i, c in enumerate(chains):
            name = str(c.get("name") or "未命名链")
            from automation_page import ChainRow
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
            self.title_chain_lbl.setText("还没有脚本链")
            self.relay_lbl.setText("")
            self.summary_lbl.setText("")
            self.summary_lbl.setVisible(False)
            self.steps_lay.addWidget(_EmptyState(
                "rocket", "创建第一条脚本链",
                "把多个自动化程序按顺序串起来，支持断点续跑、定时触发与完成后通知。",
                action_text="＋ 新建链", action_cb=self._add_chain))
            self.steps_lay.addStretch(1)
            self._sync_buttons()
            return
        self.title_chain_lbl.setText(str(c.get("name") or "未命名链"))
        self.relay_lbl.setText("启动前：%s   ｜   结束后：%s"
                               % (chain_relay.pre_action_desc(c),
                                  chain_relay.post_action_desc(c)))
        steps = c.get("steps") or []
        if not steps:
            self.steps_lay.addWidget(_EmptyState(
                "add", "这条链还没有步骤",
                "按顺序把要依次运行的自动化程序、脚本或等待时间加进来。",
                action_text="＋ 添加第一步", action_cb=self._add_step))
        else:
            for i, d in enumerate(steps):
                card = StepCard(
                    i, automation.ScriptStep.from_dict(d), len(steps),
                    drag_cb=lambda idx=i: self._start_step_drag(idx))
                card.edited.connect(self._edit_step)
                card.removed.connect(self._remove_step)
                card.moved.connect(self._move_step)
                card.toggled.connect(self._toggle_step)
                card.dropped.connect(self._drop_step)
                card.run_from.connect(self._run_from_step)
                self.steps_lay.addWidget(card)
                self._cards.append(card)
        self.steps_lay.addStretch(1)

        n_enabled = sum(1 for d in steps if isinstance(d, dict) and d.get("enabled", True))
        if steps:
            self.summary_lbl.setText("共 %d 步 · 启用 %d 步" % (len(steps), n_enabled))
            self.summary_lbl.setVisible(True)
        else:
            self.summary_lbl.setText("")
            self.summary_lbl.setVisible(False)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        has_chain = bool(self.chains())
        self.btn_add_step.setEnabled(has_chain)
        self.btn_rename_chain.setEnabled(has_chain)
        self.btn_del_chain.setEnabled(has_chain and len(self.chains()) > 1)
        self.btn_chain_settings.setEnabled(has_chain)

    # ---------- 链管理 ----------
    def _select_chain(self, index: int) -> None:
        self._current_index = index
        self.reload()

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

    def _open_chain_settings(self) -> None:
        c = self.current_chain()
        if c is None:
            return
        from automation_page import ChainSettingsDialog
        dlg = ChainSettingsDialog(self.window(), self.cfg, c)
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

    def _run_from_step(self, idx: int) -> None:
        c = self.current_chain()
        steps = (c or {}).get("steps") or []
        if not c or not (0 <= idx < len(steps)):
            return
        self.run_from_requested.emit(idx)

    # ---------- 拖拽排序 ----------
    def _start_step_drag(self, idx: int) -> None:
        from PySide6.QtCore import QMimeData
        from PySide6.QtGui import QDrag
        if not (0 <= idx < len(self._cards)):
            return
        drag = QDrag(self._cards[idx])
        md = QMimeData()
        md.setText("dc-step:%d" % idx)
        drag.setMimeData(md)
        drag.exec(Qt.MoveAction)

    def _drop_step(self, src: int, target: int, before: bool) -> None:
        if not self._reorder_step(src, target, before):
            return
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self.reload)

    def _reorder_step(self, src: int, target: int, before: bool = True) -> bool:
        c = self.current_chain()
        if c is None:
            return False
        steps = c.setdefault("steps", [])
        n = len(steps)
        if not (0 <= src < n and 0 <= target < n) or src == target:
            return False
        moved = steps.pop(src)
        t = target if target < src else target - 1
        insert_at = t if before else t + 1
        insert_at = max(0, min(len(steps), insert_at))
        steps.insert(insert_at, moved)
        self.save()
        return True

    # ---------- 主题 ----------
    def refresh_theme(self) -> None:
        scoped(self, f"background:{THEME.p.bg};color:{THEME.p.text};")
        retint_subtree(self)
        _restyle_auto_ui(self)
        self.reload()
