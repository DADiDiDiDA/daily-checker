# -*- coding: utf-8 -*-
"""程序库独立页（v1.10.7 从自动化页拆分）。

与「游戏列表」共用同一份配置：可从游戏列表一键导入，也可手动添加任意程序；
加入后脚本链每一步的「完成后执行程序」均可选择。
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QScrollArea,
                               QVBoxLayout, QWidget)

from theme import GLYPH, THEME, glyph_font, rgba, scoped, tint
from widgets import ThemedCombo

import automation
import core
import history
import queue_engine as qe
from automation_page import (
    _Badge, _ConfirmDialog, _EmptyState, _IconBtn, _ProgramDialog,
    _ProgImportDialog, _SectionCard, _btn, _label, _line_edit,
    _restyle_auto_ui, ProgramRow,
)


class ProgramsPage(QWidget):
    """程序库：搜索 / 类型筛选 / 卡片展开 / 单独启动 / 导入与编辑。"""

    config_changed = Signal()
    toast_msg = Signal(str)
    open_logs_requested = Signal()

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._query = ""
        self._type = "all"
        self._build_ui()
        self.reload()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(10)
        ico = QLabel(GLYPH["apps"])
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
        self.title_lbl = _label("程序库", 16, "text", bold=True)
        title_col.addWidget(self.title_lbl)
        title_col.addWidget(_label(
            "与游戏列表共用：添加游戏时可一并加入，也可手动添加；脚本链的「完成后执行程序」从这里选取。",
            11, "text_muted", wrap=True))
        head.addLayout(title_col, 1)
        self.btn_add = _btn("＋ 手动添加程序", ghost=True)
        self.btn_add.clicked.connect(self._prog_add)
        head.addWidget(self.btn_add)
        self.btn_import = _btn("从游戏列表导入…", primary=True)
        self.btn_import.clicked.connect(self._prog_import)
        head.addWidget(self.btn_import)
        root.addLayout(head)

        filter_card = _SectionCard("", pad=12)
        frow = QHBoxLayout()
        frow.setSpacing(8)
        self.ed_search = _line_edit("搜索名称 / 路径 / 参数 / 解释器…")
        self.ed_search.textChanged.connect(self._on_filter)
        frow.addWidget(self.ed_search, 1)
        self.combo_type = ThemedCombo(
            [("all", "全部类型"), ("exe", "程序/快捷方式"),
             ("python", "Python 脚本"), ("bat", "批处理")], "all", 140)
        self.combo_type.changed.connect(self._on_filter)
        frow.addWidget(self.combo_type)
        self.btn_clear = _btn("清除筛选", ghost=True, height=32)
        self.btn_clear.clicked.connect(self._clear_filter)
        frow.addWidget(self.btn_clear)
        filter_card.lay.addLayout(frow)
        root.addWidget(filter_card)

        head_row = QHBoxLayout()
        head_row.setContentsMargins(2, 2, 2, 0)
        head_row.setSpacing(6)
        self._sec_bar = QFrame()
        self._sec_bar.setFixedSize(4, 14)
        head_row.addWidget(self._sec_bar)
        head_row.addWidget(_label("程序列表", 13, "text", bold=True))
        self.sec_hint_lbl = _label("最近检查来自日常记录 · 最近运行合并脚本链与队列执行",
                                   10, "text_muted")
        head_row.addWidget(self.sec_hint_lbl)
        head_row.addStretch(1)
        root.addLayout(head_row)

        holder = QWidget()
        self.prog_lay = QVBoxLayout(holder)
        self.prog_lay.setContentsMargins(0, 0, 2, 0)
        self.prog_lay.setSpacing(8)
        self.prog_lay.addStretch(1)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sc.setWidget(holder)
        root.addWidget(sc, 1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.count_lbl = _label("", 11, "text_muted")
        foot.addWidget(self.count_lbl, 1)
        self.btn_view_logs = _btn("查看运行日志", ghost=True)
        self.btn_view_logs.clicked.connect(self.open_logs_requested.emit)
        foot.addWidget(self.btn_view_logs)
        root.addLayout(foot)
        self._style_hierarchy()

    def _style_hierarchy(self) -> None:
        p = THEME.p
        scoped(self._sec_bar, f"background:{p.accent};border-radius:2px;")

    def _on_filter(self, *_args) -> None:
        self._query = self.ed_search.text().strip().lower()
        self._type = self.combo_type.value()
        self.reload()

    def _clear_filter(self) -> None:
        self.ed_search.blockSignals(True)
        self.ed_search.setText("")
        self.ed_search.blockSignals(False)
        self.combo_type.set_value("all")
        self._on_filter()

    def reload(self) -> None:
        while self.prog_lay.count():
            item = self.prog_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        all_progs = automation.get_programs(self.cfg)
        q, t = self._query, self._type
        progs = [p for p in all_progs
                 if (t == "all" or str(p.get("type") or "exe") == t)
                 and (not q or q in " ".join(str(p.get(k) or "")
                                             for k in ("name", "path", "args", "interpreter")).lower())]
        if not all_progs:
            self.prog_lay.addWidget(_EmptyState(
                "apps", "程序库还是空的",
                "从游戏列表一键导入自动化程序，或手动添加任意程序；"
                "加入后，脚本链每一步都能选择「步骤完成后执行程序」。",
                action_text="从游戏列表导入…", action_cb=self._prog_import,
                alt_text="＋ 手动添加程序", alt_cb=self._prog_add))
        elif not progs:
            self.prog_lay.addWidget(_EmptyState(
                "search", "没有匹配的程序",
                "换个关键词，或清除类型筛选查看全部 %d 个程序。" % len(all_progs),
                action_text="清除筛选", action_cb=self._clear_filter))
        else:
            daily = history.latest_by_game()
            runs = self._merged_runs()
            for p in progs:
                stem = os.path.splitext(os.path.basename(str(p.get("path") or "")))[0]
                row = ProgramRow(p, daily=daily.get(p["name"]),
                                 last_run=runs.get(p["name"]) or runs.get(stem))
                row.edited.connect(self._prog_edit)
                row.deleted.connect(self._prog_delete)
                row.launched.connect(self._prog_launch)
                self.prog_lay.addWidget(row)
        self.prog_lay.addStretch(1)
        self.count_lbl.setText(
            "显示 %d / %d 个程序 · 步骤完成后可从中选择"
            % (len(progs), len(all_progs)) if all_progs else "")

    def showEvent(self, e) -> None:
        # v1.10.35：切到程序库页时即时刷新最近检查 / 最近运行，避免后台
        # 检查或队列轮次结束后仍显示旧结果
        super().showEvent(e)
        try:
            self.refresh_program_records()
        except Exception:
            pass

    def _merged_runs(self) -> dict:
        """脚本链运行记录 + 队列运行记录合并（v1.10.35 信息共享）。

        同名取时间较新的一条：队列记录来自 queue_state 的 last_run
        （queue_engine.last_queue_run_records），脚本链记录来自 auto-日期.log。"""
        runs = dict(automation.last_run_by_program())
        try:
            q_runs = qe.last_queue_run_records()
        except Exception:
            q_runs = {}
        for name, rec in q_runs.items():
            cur = runs.get(name)
            if cur is None or str(rec.get("time") or "") > str(cur.get("time") or ""):
                runs[name] = rec
        return runs

    def refresh_program_records(self) -> None:
        """检查/队列结束后刷新卡片的最近日常结果 / 最近运行（不重建、不丢展开态）。"""
        daily = history.latest_by_game()
        runs = self._merged_runs()
        for row in self.findChildren(ProgramRow):
            stem = os.path.splitext(os.path.basename(row._path))[0]
            row.set_records(daily.get(row.prog_name),
                            runs.get(row.prog_name) or runs.get(stem))

    def save(self) -> None:
        core.save_config(self.cfg)
        self.config_changed.emit()

    def _prog_launch(self, name: str) -> None:
        p = next((x for x in automation.get_programs(self.cfg)
                  if x["name"] == name), None)
        if p is None:
            return
        ok, info, _pid = automation.launch_program(p)
        self.toast_msg.emit(info)

    def _prog_add(self) -> None:
        taken = [p["name"] for p in automation.get_programs(self.cfg)]
        dlg = _ProgramDialog(self.window(), taken=taken, cfg=self.cfg)
        if dlg.exec():
            prog = dlg.value()
            automation.upsert_program(self.cfg, prog["name"], prog["path"],
                                      prog["args"], prog["type"],
                                      prog.get("interpreter", ""),
                                      prog.get("game_process", ""))
            self.save()
            self.reload()

    def _prog_edit(self, name: str) -> None:
        progs = {p["name"]: p for p in automation.get_programs(self.cfg)}
        cur = progs.get(name)
        if not cur:
            return
        taken = [p["name"] for p in automation.get_programs(self.cfg) if p["name"] != name]
        dlg = _ProgramDialog(self.window(), taken=taken, editing=cur,
                             cfg=self.cfg)
        if dlg.exec():
            prog = dlg.value()
            if prog["name"] != name:
                automation.delete_program(self.cfg, name)
                # 队列任务引用的是程序名（v1.10.11）：改名级联同步
                import queue_engine as _qe
                _qe.rename_program_ref(self.cfg, name, prog["name"])
            automation.upsert_program(self.cfg, prog["name"], prog["path"],
                                      prog["args"], prog["type"],
                                      prog.get("interpreter", ""),
                                      prog.get("game_process", ""))
            self.save()
            self.reload()

    def _prog_delete(self, name: str) -> None:
        chains = automation.automation_cfg(self.cfg).setdefault("chains", [])
        used = [c.get("name") for c in chains
                for s in (c.get("steps") or [])
                if isinstance(s, dict)
                and str(s.get("post_path") or "").strip()
                and (s.get("post_name") or "") == name
                and str(s.get("post_type") or "none") != "none"]
        import queue_engine as _qe
        q_refs = _qe.items_referencing_program(self.cfg, name)
        msg = "确定删除程序「%s」？" % name
        if used:
            msg += "\n%d 个步骤的「步骤完成后执行程序」正在引用它（引用将变成空，保存步骤时需重新选择）。" % len(used)
        if q_refs:
            msg += ("\n%d 个队列任务正在引用它：任务将显示「程序库中不存在」，"
                    "可在队列里编辑该任务解除关联或改填手动路径。" % len(q_refs))
        dlg = _ConfirmDialog(self.window(), "删除程序", msg)
        if not dlg.exec():
            return
        automation.delete_program(self.cfg, name)
        for c in chains:
            for s in (c.get("steps") or []):
                if isinstance(s, dict) and str(s.get("post_name") or "") == name:
                    s["post_type"] = "none"
                    s["post_path"] = ""
                    s["post_args"] = ""
                    s["post_name"] = ""
        self.save()
        self.reload()

    def _prog_import(self) -> None:
        cands = automation.importable_games(self.cfg)
        dlg = _ProgImportDialog(self.window(), cands)
        if not dlg.exec():
            return
        n = 0
        progs = {p["name"]: p for p in automation.get_programs(self.cfg)}
        for it in dlg.selected():
            args = automation.detect_args_for(it["path"])
            old = progs.get(it["name"])
            # 重复导入不覆盖用户已填的游戏进程名 / 解释器
            if automation.upsert_program(
                    self.cfg, it["name"], it["path"],
                    args, automation.type_of_path(it["path"]),
                    (old or {}).get("interpreter", ""),
                    (old or {}).get("game_process", "")):
                n += 1
        self.save()
        self.reload()
        if n:
            self.toast_msg.emit("已从游戏列表导入 %d 个程序（自动填入可识别的启动参数）" % n)

    def refresh_theme(self) -> None:
        self._style_hierarchy()
        _restyle_auto_ui(self)
        self.reload()
