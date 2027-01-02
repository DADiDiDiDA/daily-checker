# -*- coding: utf-8 -*-
"""主窗口与应用入口。"""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import queue as queue_mod
import subprocess
import sys
import threading
import time
import traceback
import winreg
from typing import Optional

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QGuiApplication, QIcon, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QFileDialog, QHBoxLayout, QLabel,
                               QPushButton, QStackedWidget, QVBoxLayout, QWidget)

import core
import diag
import autostart
import automation
import history
import notify_templates
import queue_engine as qe
from queue_window import QueueExecWindow
from queue_page import QueuePage, PowerActionDialog
from programs_page import ProgramsPage
from automation_log_page import AutomationLogPage
from backdrop import BACKDROP
from pages import (AddGameDialog, DashboardView, ExcludeDialog, FolderMapDialog, GamesPage,
                   GameRuleDialog, MethodsPages, NotifyPreviewDialog, NotifyTemplateDialog,
                   RuleDialog, ScanDirDialog, SettingsPage, ThresholdDialog)
from theme import build_qss, flat, qc, tint, GLYPH, THEME, glyph_font
from tray import TrayIcon
from widgets import NavButton, Toast


def mode_icon(to_dark: bool) -> QIcon:
    """自绘太阳 / 月亮图标：图标字体缺字时也不会变成怪字符。"""
    color = QColor(THEME.p.text_dim)
    pm = QPixmap(36, 36)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    c = QPointF(18, 18)
    if to_dark:
        outer = QPainterPath()
        outer.addEllipse(QRectF(7, 7, 22, 22))
        cut = QPainterPath()
        cut.addEllipse(QRectF(14, 3, 21, 21))
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPath(outer.subtracted(cut))
    else:
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawEllipse(c, 7.0, 7.0)
        p.setPen(QPen(color, 2.0, Qt.SolidLine, Qt.RoundCap))
        for i in range(8):
            a = i * math.pi / 4
            p.drawLine(QPointF(c.x() + math.cos(a) * 10, c.y() + math.sin(a) * 10),
                       QPointF(c.x() + math.cos(a) * 14, c.y() + math.sin(a) * 14))
    p.end()
    return QIcon(pm)


# ---------------------------------------------------------------- 亚克力模糊

class ACCENT_POLICY(ctypes.Structure):
    _fields_ = [("AccentState", ctypes.c_int), ("AccentFlags", ctypes.c_int),
                ("GradientColor", ctypes.c_uint), ("AnimationId", ctypes.c_int)]


class WINDOWCOMPOSITIONATTRIBDATA(ctypes.Structure):
    _fields_ = [("Attribute", ctypes.c_int), ("Data", ctypes.c_void_p),
                ("SizeOfData", ctypes.c_size_t)]


def _abgr(hex_color: str, alpha: int) -> int:
    c = QColor(hex_color)
    return (alpha << 24) | (c.blue() << 16) | (c.green() << 8) | c.red()


def apply_acrylic(hwnd: int, enabled: bool, tint_hex: str = "#15171C", alpha: int = 0xB4) -> bool:
    """给窗口加亚克力模糊（Win10/11）。返回是否成功。"""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        set_attr = user32.SetWindowCompositionAttribute
        set_attr.argtypes = [ctypes.c_void_p, ctypes.POINTER(WINDOWCOMPOSITIONATTRIBDATA)]
        policy = ACCENT_POLICY()
        policy.AccentState = 4 if enabled else 0        # 4 = ACRYLICBLURBEHIND
        policy.AccentFlags = 0
        policy.GradientColor = _abgr(tint_hex, alpha if enabled else 0)
        policy.AnimationId = 0
        data = WINDOWCOMPOSITIONATTRIBDATA(19, ctypes.cast(ctypes.pointer(policy), ctypes.c_void_p),
                                          ctypes.sizeof(policy))  # 19 = WCA_ACCENT_POLICY
        set_attr(ctypes.c_void_p(hwnd), ctypes.byref(data))
        return True
    except Exception:
        return False


def set_rounded_corners(hwnd: int) -> None:
    try:
        dwm = ctypes.windll.dwmapi
        pref = ctypes.c_int(2)      # DWMWCP_ROUND
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), ctypes.c_int(33),
                                  ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass


# ---------------------------------------------------------------- 后台线程

class CheckWorker(QThread):
    item_ready = Signal(object)
    progress = Signal(int, int, str)
    finished_all = Signal(object)       # dict 结果（含 cancelled 标记）

    def __init__(self, engine: core.Engine, items):
        super().__init__()
        self.engine = engine
        self.items = items

    def run(self):
        t0 = time.time()
        try:
            result = self.engine.run_check(
                self.items,
                on_item=lambda it: self.item_ready.emit(it),
                on_progress=lambda d, t, it: self.progress.emit(d, t, it),
            )
            if isinstance(result, dict):
                result.setdefault("elapsed", int(time.time() - t0))
            self.finished_all.emit(result)
        except Exception as e:
            self.finished_all.emit({"cancelled": False, "fatal": str(e)})


class TestDingWorker(QThread):
    """「发送测试」放到后台线程：urlopen 最多 10 秒，不能卡住 GUI。"""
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


def _auto_status_label(status: str) -> str:
    return {"done": "成功", "failed": "失败", "cancelled": "已停止",
            "stopped": "已停止", "timeout": "超时"}.get(str(status or ""), "失败")


def _queue_trigger_label(trigger: str) -> str:
    return {"manual": "手动执行", "cli": "命令行执行"}.get(
        str(trigger or ""), "手动执行")


def check_since_overrides(cfg: dict, now: Optional[float] = None) -> dict:
    """按队列任务的日常刷新时间，计算日常检查「当天」窗口起点 {游戏名: epoch}。

    v1.10.40：界面日常检查原先对所有游戏都用自然日 00:00 起算，刷新时间不在
    00:00 的程序（如 08:00 的剑与远征启程、众神派对）一过午夜就被误报「未完成」，
    与队列的「当周期日志」判定打架。这里复用队列的刷新时间与最近刷新点算法：
    08:00 刷新的程序在次日 07:59 之前，检查窗口起点仍为前一天 08:00。
    未配置刷新时间、刷新时间为 00:00 或映射不到检查项目的任务不放进 overrides，
    沿用自然日 00:00 窗口。
    """
    out: dict = {}
    now = time.time() if now is None else now
    try:
        q = qe.queue_cfg(cfg)
        settings = q["settings"]
        for it in q["items"]:
            rt = qe.item_refresh_time(it, settings)
            if not rt or rt == "00:00":
                continue
            rp = qe.latest_refresh_point(now, rt)
            prog_name = str(it.get("program") or "").strip()
            prog = qe.resolve_program_ref(cfg, prog_name) if prog_name else None
            cands = [it.get("name"), prog_name,
                     (prog or {}).get("name") if isinstance(prog, dict) else ""]
            paths = [it.get("path"),
                     (prog or {}).get("path") if isinstance(prog, dict) else ""]
            gname = core.match_game_name(cfg, cands, paths=paths)
            if not gname:
                continue
            prev = out.get(gname)
            out[gname] = rp if prev is None else min(prev, rp)
    except Exception:
        return out
    return out


class AutoNotifySender:
    """自动化通知（钉钉）顺序发送器：daemon 线程 + 队列，逐条发送不阻塞 GUI。

    v1.10.23：每步完成都会发通知，不能为每条消息都新建 QThread（旧实现局部变量
    没有持有引用，线程对象被 GC 会触发「QThread: Destroyed while thread is still
    running」）；这里由单个后台线程按入队顺序依次发送，失败写自动化日志。
    v1.10.51：发送失败自动退避重试（默认 3 / 8 / 15 秒），结果通过回调上报，
    首页据此显示/清除「通知发送失败」提示；全部重试仍失败才写 WARN 日志。
    """

    RETRY_DELAYS = (3.0, 8.0, 15.0)     # 失败后的重试等待（秒），共 1+3 次尝试

    def __init__(self, send_fn=None, retry_delays=None):
        self._send = send_fn or core.Engine.send_dingtalk
        self._q: "queue_mod.Queue" = queue_mod.Queue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._retry_delays = tuple(
            self.RETRY_DELAYS if retry_delays is None else retry_delays)
        self._state_cb = None
        self.fail_count = 0
        self.last_failure: dict | None = None

    def set_state_callback(self, cb) -> None:
        """注册投递结果回调：cb(ok, info, attempts)，在发送线程中调用。"""
        self._state_cb = cb

    def _emit_state(self, ok: bool, info: str, attempts: int) -> None:
        cb = self._state_cb
        if cb is None:
            return
        try:
            cb(bool(ok), str(info or ""), int(attempts))
        except Exception:
            pass

    def submit(self, webhook: str, secret: str, text: str) -> None:
        webhook = str(webhook or "").strip()
        if not webhook:
            return
        self._q.put((webhook, str(secret or "").strip(), str(text or "")))
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._loop, name="dc-auto-notify", daemon=True)
                self._thread.start()

    def _send_once(self, webhook: str, secret: str, text: str):
        """发一次，返回 (ok, info)。"""
        cfg_tmp = {"dingtalk": {"webhook": webhook, "secret": secret,
                                "enabled": True}}
        try:
            r = self._send(cfg_tmp, text)
            if isinstance(r, tuple) and len(r) >= 2:
                return bool(r[0]), str(r[1])
            return bool(r), ""
        except Exception as e:
            return False, str(e)

    def _loop(self) -> None:
        while True:
            item = self._q.get()
            try:
                if item is None:
                    return
                webhook, secret, text = item
                ok, info, attempts = False, "", 0
                for i in range(len(self._retry_delays) + 1):
                    attempts = i + 1
                    ok, info = self._send_once(webhook, secret, text)
                    if ok:
                        break
                    if i < len(self._retry_delays):
                        delay = float(self._retry_delays[i] or 0)
                        if delay > 0:
                            time.sleep(delay)
                if ok:
                    if attempts > 1:
                        try:
                            automation.log.write(
                                "自动化通知重试成功（第 %d 次尝试）" % attempts)
                        except Exception:
                            pass
                    self.last_failure = None
                else:
                    self.fail_count += 1
                    self.last_failure = {
                        "at": time.time(), "info": info,
                        "attempts": attempts, "text": text}
                    try:
                        automation.log.write(
                            "自动化通知发送失败（已重试 %d 次）：%s"
                            % (max(0, attempts - 1), info), "WARN")
                    except Exception:
                        pass
                self._emit_state(ok, info, attempts)
            finally:
                self._q.task_done()

    def pending(self) -> int:
        return self._q.unfinished_tasks

    def close(self, timeout: float = 2.0) -> None:
        """退出时投递哨兵并有限等待（不等待未发出的积压消息）。"""
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            self._q.put(None)
            try:
                t.join(timeout)
            except Exception:
                pass


class NotifyWorker(QThread):
    """按顺序发送钉钉通知（与原脚本一致，最后一条汇总前停 2 秒）。"""

    step = Signal(str)                  # 正在发送的消息标题
    done = Signal(int, int)             # 成功数 / 总数

    def __init__(self, engine: core.Engine, messages: list):
        super().__init__()
        self.engine = engine
        self.messages = messages
        # 通知与检查各用独立的取消标志：检查被「停止」后残留的 cancel
        # 不该让之后的通知一条都发不出去
        self.cancel = threading.Event()

    def run(self):
        ok = 0
        total = len(self.messages)
        try:
            for i, (title, content) in enumerate(self.messages):
                if self.cancel.is_set():
                    break
                self.step.emit(title)
                good, _ = core.Engine.send_dingtalk(self.engine.cfg, content)
                ok += 1 if good else 0
                # 原脚本：发完倒数第二条后、发最后一条（汇总）前停 2s
                if i == total - 2 and total >= 2:
                    if self.cancel.wait(2):
                        break
        finally:
            self.done.emit(ok, total)


class QueueWorker(QThread):
    """队列执行工作线程：同步跑 QueueRunner，事件/日志经 signal 回 GUI 线程。"""

    event = Signal(object)
    done = Signal(object)

    def __init__(self, entries: list, settings: dict, trigger: str = "manual"):
        super().__init__()
        self.entries = entries
        self.settings = settings
        self.trigger = trigger
        self.cancel = threading.Event()
        # v1.10.24：运行器在构造时建好，GUI 侧可线程安全地热加入新任务
        self.runner = qe.QueueRunner(self.entries, self.settings, self.cancel,
                                     trigger=self.trigger)

    def add_entries(self, entries: list) -> bool:
        """运行中加入任务（队列运行中编辑/刷新点到点自动加入）。"""
        return self.runner.add_entries(entries)

    def set_paused(self, on: bool) -> None:
        """v1.10.46：暂停 / 继续调度（运行中的任务照常结束）。"""
        self.runner.set_paused(on)

    def run(self):
        try:
            prev_sink = qe.log._sink
            qe.log.set_sink(
                lambda line: self.event.emit({"kind": "log", "line": line}))
        except Exception:
            prev_sink = None
        try:
            self.runner._emit = lambda ev: self.event.emit(ev)
            summary = self.runner.run()
        except Exception as e:
            # v1.10.54：队列线程任何未捕获异常都写完整堆栈，并拼一份含条目的失败
            # 汇总给主窗口收尾——否则 done 不发、界面永远停在「运行中」。
            try:
                qe.log.write("队列运行器异常：%s\n%s" % (e, traceback.format_exc()),
                             "ERROR")
            except Exception:
                pass
            last = getattr(self.runner, "last_run", None)
            entries = []
            if isinstance(last, dict) and isinstance(last.get("entries"), list):
                entries = [dict(x) for x in last["entries"] if isinstance(x, dict)]
            else:
                entries = [dict(x) for x in getattr(self.runner, "entries", [])
                           if isinstance(x, dict)]
            for x in entries:
                if x.get("status") in ("pending", "running"):
                    x["status"] = "failed"
                    x["detail"] = "队列运行器异常中止：%s" % e
            rid = str(getattr(self.runner, "run_id", "") or "")
            summary = {"run_id": rid, "trigger": self.trigger, "status": "failed",
                       "started_at": "", "ended_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "fatal": "%s: %s" % (type(e).__name__, e),
                       "entries": entries,
                       "last_run": {"run_id": rid, "trigger": self.trigger,
                                    "status": "failed", "entries": entries}}
        finally:
            try:
                qe.log.set_sink(prev_sink)
            except Exception:
                pass
        try:
            self.done.emit(summary)
        except Exception:
            pass


class SingleCheckWorker(QThread):
    """队列任务结束后的单程序日志检查（v1.10.50）。

    只读扫描对应游戏的当天日志，不跑全量检查、不写历史/无错天数；
    结果经信号回主线程后决定是否发送「程序日常已完成」。
    """

    checked = Signal(object)

    def __init__(self, cfg: dict, entry: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.entry = dict(entry or {})

    def run(self):
        info = None
        try:
            info = qe.check_item_cycle(self.cfg, self.entry, now=time.time())
        except Exception as e:
            info = {"source": "error", "match_ts": 0.0, "rp": 0.0,
                    "game": "", "detail": str(e),
                    "item_id": str(self.entry.get("item_id") or "")}
        info = dict(info or {})
        info.setdefault("task", str(self.entry.get("name") or ""))
        info.setdefault("item_id", str(self.entry.get("item_id") or ""))
        info["checked_ts"] = time.time()
        self.checked.emit(info)


# ---------------------------------------------------------------- 窗口按钮

class WinBtn(QPushButton):
    """自绘的窗口按钮（最小化 / 最大化 / 还原 / 关闭）。"""

    def __init__(self, kind: str, tip: str, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setToolTip(tip)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(38, 28)
        self.setFlat(True)
        self.setFocusPolicy(Qt.NoFocus)
        self._hover = False

    def set_kind(self, kind: str) -> None:
        if kind != self.kind:
            self.kind = kind
            self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()

    def leaveEvent(self, e):
        self._hover = False
        self.update()

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(r, 6, 6)
        if self._hover:
            if self.kind == "close":
                painter.fillPath(path, qc(p.danger, 0.92))
            else:
                painter.fillPath(path, qc("#FFFFFF" if p.dark else "#000000", 0.10))
        if self._hover and self.kind == "close":
            col = QColor("#FFFFFF")
        else:
            col = QColor(p.text if self._hover else p.text_dim)
        pen = QPen(col, 1.15)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        cx = r.center().x()
        cy = r.center().y()
        s = 4.2
        if self.kind == "min":
            painter.drawLine(QPointF(cx - s, cy + 0.6), QPointF(cx + s, cy + 0.6))
        elif self.kind == "max":
            painter.drawRect(QRectF(cx - s, cy - s, s * 2, s * 2))
        elif self.kind == "restore":
            painter.drawRect(QRectF(cx - s + 1.8, cy - s - 0.8, s * 2 - 1.8, s * 2 - 1.8))
            painter.drawRect(QRectF(cx - s - 0.8, cy - s + 1.8, s * 2 - 1.8, s * 2 - 1.8))
        elif self.kind == "close":
            painter.drawLine(QPointF(cx - s, cy - s), QPointF(cx + s, cy + s))
            painter.drawLine(QPointF(cx + s, cy - s), QPointF(cx - s, cy + s))
        painter.end()


# ---------------------------------------------------------------- 主窗口

class MainWindow(QWidget):
    notify_delivery = Signal(bool, str, int)   # 钉钉通知投递结果（成功/信息/尝试次数）

    def __init__(self, start_hidden: bool = False, cli: dict | None = None):
        super().__init__()
        self.cfg = core.load_config()
        THEME.set_preset(self.cfg.get("ui", {}).get("preset", "acrylic"))
        THEME.set_mode(self.cfg.get("ui", {}).get("theme", "auto"))
        THEME.set_blur(bool(self.cfg.get("ui", {}).get("blur", True)))

        # 启动清理：首页记号次日失效；旧格式手动状态升级；检测数据目录迁移
        core.migrate_manual_states(self.cfg)
        core.migrate_cache_state(self.cfg)
        if core.expire_marks(self.cfg):
            core.save_config(self.cfg)
        # v1.10.14 一次性迁移：程序库补齐链里推断的游戏进程名；已有队列任务
        # 的运行状态按「模拟器进程→后台、其余→前台」刷新一次（只动仅含内置
        # 前台/后台标签的任务，单独运行与自定义标签不动）。落盘标记防重复执行，
        # 之后用户手动改的标签不会再被覆盖。
        _qsec = self.cfg.get("queue") if isinstance(self.cfg.get("queue"), dict) else None
        if _qsec is not None and not _qsec.get("retag_v11014"):
            try:
                _n_gp = automation.backfill_game_processes(self.cfg)
                _n_tag = automation.retag_queue_items(self.cfg)
                qe.sanitize_queue(_qsec)   # 顺带补齐「单独运行」等内置标签
                _qsec["retag_v11014"] = True
                core.save_config(self.cfg)
                if _n_gp or _n_tag:
                    print("[migrate] v1.10.14: game_process +%d, retag %d"
                          % (_n_gp, _n_tag))
            except Exception as _e:
                print("[migrate] v1.10.14 failed: %r" % (_e,))
        # v1.10.56 一次性迁移：静默看门狗旧默认 30→3 分钟、补齐重复行阈值与
        # 程序库 priority 字段；落盘标记防覆盖用户之后手改的值。
        _qsec = self.cfg.get("queue") if isinstance(self.cfg.get("queue"), dict) else None
        if _qsec is not None and not _qsec.get("migrated_v11056"):
            try:
                _s = _qsec.get("settings") if isinstance(_qsec.get("settings"), dict) else {}
                if _s.get("silence_timeout_min") == 30:
                    _s["silence_timeout_min"] = 3
                _s.setdefault("repeat_line_limit", 50)
                _qsec["settings"] = _s
                qe.sanitize_queue(_qsec)
                _a = self.cfg.get("automation") if isinstance(self.cfg.get("automation"), dict) else None
                if _a and isinstance(_a.get("programs"), list):
                    for _p in _a["programs"]:
                        if isinstance(_p, dict) and "priority" not in _p:
                            _p["priority"] = "medium"
                _qsec["migrated_v11056"] = True
                core.save_config(self.cfg)
            except Exception as _e:
                print("[migrate] v1.10.56 failed: %r" % (_e,))
        # v1.10.19 迁移：M9A 检查关键字补自动模式成功标记（停止前状态：SUCCEEDED）；
        # 脚本链删除「程序退出（返回码 0）」结束判定（exit/pid → script_closed）
        try:
            _mig19 = False
            if core.migrate_check_rules_v11019(self.cfg):
                _mig19 = True
            if automation.migrate_finish_v11019(self.cfg):
                _mig19 = True
            if _mig19:
                core.save_config(self.cfg)
        except Exception as _e:
            print("[migrate] v1.10.19 failed: %r" % (_e,))
        # v1.10.22 迁移：绝区零 r_zzz 关键字与 .log\log.txt 扫描范围修正
        try:
            if core.migrate_check_rules_v11022(self.cfg):
                core.save_config(self.cfg)
        except Exception as _e:
            print("[migrate] v1.10.22 failed: %r" % (_e,))
        # v1.10.23 迁移：自动化通知升级（每步通知 + 队列通知 + 钉钉来源）
        try:
            if automation.migrate_notify_v11023(self.cfg):
                core.save_config(self.cfg)
        except Exception as _e:
            print("[migrate] v1.10.23 failed: %r" % (_e,))
        # v1.10.31 迁移：三档额外通知 + 分别设置通知方式 + 自动化独立渠道
        try:
            _m31 = core.migrate_notify_v11031(self.cfg)
            if automation.migrate_notify_v11031(self.cfg):
                _m31 = True
            if _m31:
                core.save_config(self.cfg)
        except Exception as _e:
            print("[migrate] v1.10.31 failed: %r" % (_e,))
        # 运行期日志/残留文件：只删超过 7 天没再写过的，不碰今天在用
        core.cleanup_runtime()

        self.engine = core.Engine(self.cfg)
        self.games: list[core.Game] = []
        self._default_mb_seen = core.as_int(
            (self.cfg.get("check") or {}).get("threshold_mb"),
            core.DEFAULT_LOG_THRESHOLD_MB)
        self.last_result: dict | None = None
        self.check_worker = None
        self.notify_worker = None
        self._auto_notify_sender = AutoNotifySender()
        # v1.10.51：发送线程里的投递结果经 Qt 信号回到主线程，刷新首页提示
        self._auto_notify_sender.set_state_callback(
            lambda ok, info, n: self.notify_delivery.emit(ok, info, n))
        self.notify_delivery.connect(self._on_notify_delivery)
        self._queue_notify_order: dict = {}
        self._queue_notify_total = 0
        self._queue_result_count = 0
        self._queue_trigger = "manual"
        # v1.10.24 运行中热加入：本轮标签筛选、已在执行列表里的任务 id、定时重估
        self._queue_tag_filter: list = []
        self._queue_known_ids: set = set()
        self._queue_only_ids: list = []      # v1.10.30：命令行 --item 限定的任务 id（UI 为空）
        self._queue_replan_timer = QTimer(self)
        self._queue_replan_timer.setInterval(30000)
        self._queue_replan_timer.timeout.connect(self._hot_add_from_plan)
        # v1.10.25：无可执行任务但当天还有刷新点未到 → 原地等待；每轮结束自动检查日志
        self._queue_waiting = False
        self._queue_wait_items: list = []
        self._queue_wait_until = 0.0
        self._queue_wait_timer = QTimer(self)
        self._queue_wait_timer.setInterval(1000)
        self._queue_wait_timer.timeout.connect(self._on_queue_wait_tick)
        self._queue_post_state = "idle"     # idle / checking（等待日志检查结果）
        self._queue_post_mode = ""          # rerun（自动重跑判定）/ final（结束前日常检查）
        self._queue_final_notified = False  # 本次队列会话是否已发过结束日常检查通知
        self._queue_last_entries: list = []
        self._queue_last_round_status = ""
        self._queue_cycle_meta_cache: dict = {}
        self._queue_cycle_meta_ts: float = 0.0    # v1.10.27：缓存时间（热加入每 60 秒重新核对日志）
        # v1.10.26：定时强制暂停（到点强停队列并执行动作）
        self._force_pause_pending: dict | None = None
        self._force_pause_fired: set = set()
        self._force_pause_day = ""
        self._force_pause_timer = QTimer(self)
        self._force_pause_timer.setInterval(1000)
        self._force_pause_timer.timeout.connect(self._on_force_pause_tick)
        self._force_pause_timer.start()
        # v1.10.46：队列每天固定时刻自动执行（queue_auto_time，当天闸门在 settings）
        self._queue_auto_timer = QTimer(self)
        self._queue_auto_timer.setInterval(60_000)
        self._queue_auto_timer.timeout.connect(self._on_queue_auto_tick)
        self._queue_auto_timer.start()
        self.queue_worker = None
        self.queue_win = None
        # 当前这轮推送的来源与「系统通知是否已弹」：发送完成时据此记录
        # 「今天已推送」以及来源文案
        self._notify_source = "manual"
        self._notify_win_sent = False
        self.tray: TrayIcon | None = None
        self._silent_check = start_hidden
        self._check_post = False        # v1.10.25：队列结束后触发的内部日志检查
        self._quitting = False
        self._cli = cli or {}
        # --quit-after 强制生效：不管检查/通知走没走单实例转发，一轮完成后必定退出。
        # _cli_waiters 里是转发指令的触发进程连接，完成后给它们回执，让触发进程
        # 等到检查+通知都结束再退出（调用方靠「进程退出」判断这步完成）。
        self._cli_waiters: list = []
        self._cli_quit_after = bool(self._cli.get("quit_after"))
        # H12：CLI 忙时排队的检查/通知轮次。常驻实例检查进行中收到转发 --check
        # 时，不能消费「正在跑的旧一轮」的 _cli_override（会把该轮自动推送吞掉），
        # 也不能立刻回执（触发进程会误以为新检查已完成）。统一排到当前轮彻底
        # 结束（含通知收发完）再补跑、再回执；带 --quit-after 的照常最后退出。
        self._cli_queue: list = []       # 排队待补跑的 CLI 检查参数（dict 栈为先进先出）
        self._cli_notify_queue = False   # 通知 worker 忙时转发的 --notify 是否在等补发
        # 队列执行 CLI 顺序编排（--run-queue / --check 按参数顺序）
        self._cli_seq: list = []
        self._cli_seq_tags: list = []
        self._cli_seq_ctx: dict = {}
        self._cli_seq_active = False
        self._cli_seq_items: list = []
        self._cli_close_exec_on_done = False
        self._cli_notify_after_check = False
        # 本进程由 --run-queue 启动（无常驻实例可转发）→ 顺序跑完后整个进程退出
        self._cli_owner_exit = bool(self._cli.get("run_queue"))
        self._cli_exit_code = 0
        self._queue_running = False
        self._dragging = False
        self._drag_pos = QPoint()
        self._bg = None
        self._bg_timer = QTimer(self)
        self._bg_timer.setSingleShot(True)
        self._bg_timer.timeout.connect(self._rebuild_backdrop)

        # 跨天刷新：胶囊「今日 09:12 已推送」只对当天有效。窗口长时间开着
        # （关到托盘）跨过 0 点后如果不刷新，用户会误以为今天已经推过而
        # 不再手动补发。每分钟对一次日期，代价只是读一个小 json。
        self._push_timer = QTimer(self)
        self._push_timer.setInterval(60_000)
        self._push_timer.timeout.connect(self._refresh_notify_ui)
        self._push_timer.start()

        self.setWindowTitle(core.APP_NAME)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window | Qt.WindowMinMaxButtonsHint)
        if os.environ.get("AM_TOPMOST") == "1":
            self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        # 最小尺寸按屏幕可用区自适应，避免高 DPI / 小屏笔记本上窗口超出屏幕
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        min_w = min(1020, max(720, int(avail.width() * 0.92))) if avail else 1020
        min_h = min(660, max(500, int(avail.height() * 0.88))) if avail else 660
        self.setMinimumSize(min_w, min_h)
        geo = (self.cfg.get("ui") or {}).get("geometry") or []
        # 几何数组被手改坏（含 null / 字符串）时裸 int() 会抛异常让窗口构建失败、
        # 程序白屏。取不到有效四元组就退回默认尺寸，和「没存过几何」一个行为。
        xywh = None
        if isinstance(geo, (list, tuple)) and len(geo) == 4:
            try:
                xywh = tuple(int(v) for v in geo)
            except (TypeError, ValueError, OverflowError):
                xywh = None
        if xywh is not None:
            x, y, w, h = xywh
            if avail:
                # 拔掉副屏后旧坐标可能整个落在屏幕外，先夹回当前屏幕
                w = max(min_w, min(w, avail.width()))
                h = max(min_h, min(h, avail.height()))
                x = max(avail.left(), min(x, avail.right() - w + 1))
                y = max(avail.top(), min(y, avail.bottom() - h + 1))
            self.setGeometry(x, y, w, h)
        else:
            self.resize(1120, 740)

        # 主题要先于 UI 构建同步，否则页面控件会拿旧调色板画字
        self._sync_system_theme()
        self._build_ui()
        self._apply_theme()
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_system_scheme)
        # 启动防闪烁（v1.10.58）：在窗口可见之前就预建原生窗口（winId）、
        # 应用圆角 / DWM 亚克力属性并渲染背景快照——show() 的第一帧直接是
        # 终态，不再出现「纯色底 → 切属性 → 再画背景」的多重闪变
        self._update_background()
        self._bg_ready = True

        self.toast = Toast(self)
        self._init_tray()
        self._init_scheduler()
        shot = os.environ.get("AM_SHOT", "").strip()
        if shot:
            QTimer.singleShot(2600, lambda: self._dev_shot(shot))
        if self._cli.get("run_queue"):
            seq = list(self._cli.get("sequence") or ["run_queue"])
            tags = list(self._cli.get("tags") or [])
            QTimer.singleShot(500, lambda: self._begin_cli_sequence(seq, tags, self._cli))
        elif self._cli.get("send_notify"):
            QTimer.singleShot(500, self._cli_send_notify_now)
        elif self._cli.get("check"):
            QTimer.singleShot(500, lambda: self.start_check(silent=True))
        elif not start_hidden:
            QTimer.singleShot(600, lambda: self.start_check(silent=False))
        else:
            QTimer.singleShot(4000, lambda: self.start_check(silent=True))

    # ---------- UI ----------
    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 侧边栏（v1.10.22 紧凑化：收窄宽度、收起二级导航、压缩留白）
        self.side = QWidget(self)
        self.side.setFixedWidth(200)
        sl = QVBoxLayout(self.side)
        sl.setContentsMargins(10, 10, 8, 10)
        sl.setSpacing(2)

        brand = QWidget()
        bl = QHBoxLayout(brand)
        bl.setContentsMargins(4, 4, 4, 8)
        bl.setSpacing(8)
        self.logo = QLabel()
        self.logo.setFixedSize(28, 28)
        bl.addWidget(self.logo)
        bcol = QVBoxLayout()
        bcol.setSpacing(0)
        self.brand_name = QLabel(core.APP_NAME)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(13)
        f.setWeight(QFont.DemiBold)
        self.brand_name.setFont(f)
        self.brand_ver = QLabel(f"v{core.APP_VERSION}")
        f2 = QFont("Microsoft YaHei UI")
        f2.setPixelSize(11)
        self.brand_ver.setFont(f2)
        bcol.addWidget(self.brand_name)
        bcol.addWidget(self.brand_ver)
        bl.addLayout(bcol)
        bl.addStretch(1)
        sl.addWidget(brand)
        for w in [brand] + brand.findChildren(QWidget):
            w.installEventFilter(self)

        self.nav_group = []
        self.nav_home = NavButton("home", "home", "总览")
        self.nav_games = NavButton("games", "apps", "游戏列表")
        self.nav_methods = NavButton("methods", "check", "判定规则", chevron=True)
        self.nav_auto = NavButton("automation", "rocket", "自动化", chevron=True)
        self.nav_settings = NavButton("settings", "settings", "设置")

        self.nav_fm = NavButton("fm", "", "文件夹关键词映射", sub=True)
        self.nav_rules = NavButton("rules", "", "规则库", sub=True)
        self.nav_game_rules = NavButton("game_rules", "", "程序检查规则", sub=True)
        self.sub_navs = [self.nav_fm, self.nav_rules, self.nav_game_rules]
        self.sub_holder = QWidget()
        flat(self.sub_holder)
        sub_lay = QVBoxLayout(self.sub_holder)
        sub_lay.setContentsMargins(0, 0, 0, 2)
        sub_lay.setSpacing(0)
        for b in self.sub_navs:
            sub_lay.addWidget(b)

        self.nav_programs = NavButton("programs", "", "程序库", sub=True)
        self.nav_logs = NavButton("logs", "", "运行日志", sub=True)
        self.nav_queue = NavButton("queue", "clock", "队列执行", sub=True)
        self.auto_sub_navs = [self.nav_programs, self.nav_queue, self.nav_logs]
        self.auto_sub_holder = QWidget()
        flat(self.auto_sub_holder)
        auto_sub_lay = QVBoxLayout(self.auto_sub_holder)
        auto_sub_lay.setContentsMargins(0, 0, 0, 2)
        auto_sub_lay.setSpacing(0)
        for b in self.auto_sub_navs:
            auto_sub_lay.addWidget(b)

        for btn in (self.nav_home, self.nav_games, self.nav_methods):
            btn.clicked.connect(self._on_nav)
            self.nav_group.append(btn)
            sl.addWidget(btn)
        sl.addWidget(self.sub_holder)
        self.nav_group.extend(self.sub_navs)
        for btn in self.sub_navs:
            btn.clicked.connect(self._on_nav)
        self.nav_auto.clicked.connect(self._on_nav)
        self.nav_group.append(self.nav_auto)
        sl.addWidget(self.nav_auto)
        sl.addWidget(self.auto_sub_holder)
        self.nav_group.extend(self.auto_sub_navs)
        for btn in self.auto_sub_navs:
            btn.clicked.connect(self._on_nav)
        self.nav_settings.clicked.connect(self._on_nav)
        self.nav_group.append(self.nav_settings)
        sl.addWidget(self.nav_settings)
        self._last_methods_key = "fm"
        self._set_methods_expanded(True)
        self._last_auto_key = "programs"
        self._set_auto_expanded(True)
        self._nav_key = "home"

        sl.addStretch(1)

        self.side_status = QLabel("")
        fs = QFont("Microsoft YaHei UI")
        fs.setPixelSize(11)
        self.side_status.setFont(fs)
        self.side_status.setTextFormat(Qt.RichText)
        self.side_status.setWordWrap(True)
        self.side_status.setContentsMargins(10, 0, 6, 4)
        sl.addWidget(self.side_status)

        self.theme_btn = QPushButton("切换明暗")
        self.theme_btn.setObjectName("ghost")
        self.theme_btn.setCursor(Qt.PointingHandCursor)
        self.theme_btn.setIconSize(QSize(16, 16))
        self.theme_btn.setFixedHeight(28)
        self.theme_btn.clicked.connect(self._toggle_quick_theme)
        sl.addWidget(self.theme_btn)

        root.addWidget(self.side)

        # 右侧
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)

        self.header = QWidget()
        self.header.setFixedHeight(44)
        self.header.setMouseTracking(True)
        hl = QHBoxLayout(self.header)
        hl.setContentsMargins(18, 6, 6, 0)
        hl.setSpacing(2)
        self.page_title = QLabel("总览")
        fpt = QFont("Microsoft YaHei UI")
        fpt.setPixelSize(15)
        fpt.setWeight(QFont.DemiBold)
        self.page_title.setFont(fpt)
        hl.addWidget(self.page_title)
        hl.addStretch(1)

        self.btn_min = WinBtn("min", "最小化")
        self.btn_max = WinBtn("max", "最大化")
        self.btn_close = WinBtn("close", "关闭")
        for b in (self.btn_min, self.btn_max, self.btn_close):
            hl.addWidget(b, 0, Qt.AlignTop)
        self.btn_min.clicked.connect(self.showMinimized)
        self.btn_max.clicked.connect(self._toggle_max)
        self.btn_close.clicked.connect(self.close)
        rl.addWidget(self.header)
        for w in [self.header, self.page_title]:
            w.installEventFilter(self)

        self.stack = QStackedWidget()
        self.stack.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self.stack, 1)
        root.addWidget(right, 1)

        # 页面
        self.page_home = DashboardView()
        self.page_home.set_config(self.cfg)
        self.page_home.check_requested.connect(self.start_check)
        self.page_home.cancel_requested.connect(self.cancel_tasks)
        self.page_home.notify_requested.connect(self.send_notify)
        self.page_home.goto_games.connect(lambda: self._on_nav("games"))
        self.page_home.fixed_requested.connect(self.toggle_fixed)
        self.page_home.summary_sort_changed.connect(self.set_summary_sort)
        self.page_home.state_requested.connect(self.set_manual_state)
        self.page_home.history_export_requested.connect(self.export_history)
        self.page_home.report_requested.connect(self.export_latest_report)

        self.page_games = GamesPage()
        self.page_games.list.set_config(self.cfg)   # 与主窗口共用同一份配置对象
        self.page_games.row_open.connect(self.open_game_folder)
        self.page_games.row_log.connect(self.open_game_log)
        self.page_games.row_debug.connect(self.open_game_debug)
        self.page_games.row_threshold.connect(self.edit_threshold)
        self.page_games.row_method.connect(self.edit_method)
        self.page_games.row_exclude.connect(self.toggle_exclude)
        self.page_games.row_onerror.connect(self.toggle_game_onerror)
        self.page_games.onerror_all_changed.connect(self.toggle_onerror_all)
        self.page_games.sort_changed.connect(self.on_sort_changed)
        self.page_games.order_changed.connect(self.on_order_changed)

        self.page_methods = MethodsPages(self.cfg)
        mp = self.page_methods
        # 程序检查规则页的常见排序要用带检查结果的运行时对象（无错天数 / 日志大小等）
        mp.games.scan_items_provider = lambda: self.games
        mp.rules.new_rule_requested.connect(self.new_rule)
        mp.rules.edit_rule_requested.connect(self.edit_rule)
        mp.rules.duplicate_rule_requested.connect(self.duplicate_rule)
        mp.rules.delete_rule_requested.connect(self.delete_rule)
        mp.games.add_game_requested.connect(self.add_game)
        mp.games.game_edit_requested.connect(self.edit_game)
        mp.games.game_rule_changed.connect(self.set_game_rule)
        mp.games.game_remove_requested.connect(self.remove_game)
        mp.games.restore_removed_requested.connect(self.restore_removed)
        mp.games.game_threshold_changed.connect(self.set_game_threshold)
        mp.games.game_threshold_enabled_changed.connect(self.set_game_threshold_enabled)
        mp.games.config_changed.connect(self._save_cfg)
        mp.rules.set_default_requested.connect(self.set_default_rule)
        mp.folder.folder_map_manage_requested.connect(self.manage_folder_map)
        mp.folder.log_folders_changed.connect(self.on_log_folders_changed)

        self.page_settings = SettingsPage(self.cfg)
        self._wire_settings(self.page_settings)

        self.page_programs = ProgramsPage(self.cfg)
        self.page_programs.games_provider = lambda: self.games
        self.page_programs.config_changed.connect(self._save_cfg)
        self.page_programs.toast_msg.connect(
            lambda t: self.toast.show_text(t))
        self.page_programs.open_logs_requested.connect(lambda: self._on_nav("logs"))

        self.page_logs = AutomationLogPage(self.cfg)
        self.page_logs.load_tail()
        # v1.10.52：两个日志源的实时行接进运行日志页（写入线程 emit，
        # 信号自动排队到 GUI 线程；队列运行期 sink 被运行线程临时替换，
        # 其行走 run 线程事件再转发进来，不会重复）。
        automation.log.set_sink(self.page_logs.automation_line.emit)
        qe.log.set_sink(self.page_logs.queue_line.emit)

        self.page_queue = QueuePage(self.cfg)
        self.page_queue.check_states_provider = self._check_states
        self.page_queue.cycle_meta_provider = self._queue_cycle_meta_for_ui
        self.page_queue.config_changed.connect(self._on_queue_cfg_changed)
        self.page_queue.run_requested.connect(self._start_queue_from_page)
        self.page_queue.stop_requested.connect(self.stop_queue)
        self.page_queue.pause_requested.connect(self.toggle_queue_pause)
        self.page_queue.retry_failed_requested.connect(self.retry_last_queue_failed)
        self.page_queue.toast_msg.connect(lambda msg: self.toast.show_text(msg))

        for page in (self.page_home, self.page_games, mp.folder, mp.rules,
                     mp.games, self.page_programs, self.page_logs,
                     self.page_queue, self.page_settings):
            wrap = QWidget()
            wl = QVBoxLayout(wrap)
            # 顶边距 14：原来只有 4px，页面首行控件（标题/按钮/筛选 chip）
            # 几乎贴着内容区白顶，视觉上很挤
            wl.setContentsMargins(18, 14, 18, 14)
            wl.addWidget(page)
            self.stack.addWidget(wrap)
        self._page_wraps = [self.stack.widget(i) for i in range(self.stack.count())]

        self.nav_home.set_active(True)
        self._update_brand()

        # 键盘快捷键
        from PySide6.QtGui import QKeySequence, QShortcut
        for key, seq in (("home", "Ctrl+1"), ("games", "Ctrl+2"),
                         ("rules", "Ctrl+3"), ("settings", "Ctrl+4"),
                         ("programs", "Ctrl+5"), ("logs", "Ctrl+6"),
                         ("queue", "Ctrl+7")):
            sc = QShortcut(QKeySequence(seq), self)
            sc.activated.connect(lambda k=key: self._on_nav(k))
        QShortcut(QKeySequence("F5"), self).activated.connect(self.start_check)

    def _wire_settings(self, page: SettingsPage) -> None:
        page.theme_changed.connect(self._apply_theme)
        page.config_changed.connect(self._save_cfg)
        page.autostart_requested.connect(self._set_autostart)
        page.test_ding_requested.connect(self._test_ding)
        page.test_auto_ding_requested.connect(lambda: self._test_ding("auto"))
        page.templates_requested.connect(self.edit_templates)
        page.exclude_manage_requested.connect(self.manage_excludes)
        page.scan_dir_manage_requested.connect(self.manage_scan_dirs)

    # ---------- 主题 ----------
    def _sync_system_theme(self) -> None:
        try:
            hints = QGuiApplication.styleHints()
            dark = hints.colorScheme() == Qt.ColorScheme.Dark
        except Exception:
            dark = True
        THEME.set_system_dark(dark)

    def _on_system_scheme(self, scheme) -> None:
        THEME.set_system_dark(scheme == Qt.ColorScheme.Dark)
        if THEME.mode == "auto":
            self._apply_theme()

    def _toggle_quick_theme(self) -> None:
        # 三态循环，能回到「跟随系统」；并立即落盘，别等下次退出才生效
        nxt = {"auto": "light", "light": "dark", "dark": "auto"}.get(THEME.mode, "auto")
        THEME.set_mode(nxt)
        self.cfg.setdefault("ui", {})["theme"] = nxt
        core.save_config(self.cfg)
        self._apply_theme()

    def _apply_theme(self) -> None:
        p = THEME.p
        QApplication.instance().setStyleSheet(build_qss(p))
        self.theme_btn.setText("主题：" + {"auto": "跟随系统", "light": "浅色",
                                      "dark": "深色"}.get(THEME.mode, "跟随系统"))
        self.theme_btn.setIcon(mode_icon(not THEME.is_dark))

        tint(self.brand_name, p.text)
        tint(self.brand_ver, p.text_muted)
        tint(self.page_title, p.text)
        tint(self.side_status, p.text_muted)
        for b in (self.btn_min, self.btn_max, self.btn_close):
            b.update()
        for nav in self.nav_group:
            nav.update()
        self._update_logo()
        self.page_home.refresh_theme()
        self.page_games.refresh_theme()
        if hasattr(self, "page_methods"):
            self.page_methods.refresh_theme()
        if hasattr(self, "page_programs"):
            self.page_programs.refresh_theme()
        if hasattr(self, "page_logs"):
            self.page_logs.refresh_theme()
        if hasattr(self, "page_queue"):
            self.page_queue.refresh_theme()
        if getattr(self, "queue_win", None) is not None:
            self.queue_win.refresh_theme()
        # 只刷配色，不重建整页（重建会丢掉用户正在输入、还没失焦的 Webhook 等内容）
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_theme()
        self._update_background()
        self.update()


    def _update_logo(self) -> None:
        pm = QPixmap(60, 60)
        pm.setDevicePixelRatio(2.0)
        pm.fill(Qt.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(0, 0, 30, 30)
        path = QPainterPath()
        path.addRoundedRect(rect, 9, 9)
        # 与 assets/icon.ico 同款青绿渐变（_test/make_icon_dc.py）
        g = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        g.setColorAt(0, QColor(60, 202, 168))
        g.setColorAt(1, QColor(23, 138, 108))
        painter.fillPath(path, g)
        f = glyph_font(15)
        painter.setFont(f)
        painter.setPen(QPen(qc("#FFFFFF", 0.96)))
        painter.drawText(rect, Qt.AlignCenter, GLYPH["check"])
        painter.end()
        self.logo.setPixmap(pm)

    # ---------- 背景绘制 ----------
    def _update_background(self) -> None:
        p = THEME.p
        try:
            hwnd = int(self.winId())
            set_rounded_corners(hwnd)
            if os.environ.get("AM_DWM_ACRYLIC") == "1" and THEME.blur_active:
                apply_acrylic(hwnd, True, p.bg, 168 if p.dark else 120)
            else:
                apply_acrylic(hwnd, False)
        except Exception:
            pass
        self._rebuild_backdrop()

    def showEvent(self, e):
        super().showEvent(e)
        # 启动防闪烁：__init__ 里已经预建 winId、DWM 亚克力属性与背景快照
        # （_bg_ready=True），首帧就是终态，不再推迟 30ms 二次修改窗口属性
        # —— 旧序列（纯色首帧 → 切亚克力 → 再画背景）肉眼可见地闪两三下。
        if not getattr(self, "_bg_ready", False):
            QTimer.singleShot(30, self._update_background)

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 16, 16)
        painter.setClipPath(path)

        if self._bg is not None:
            painter.drawPixmap(0, 0, self._bg)
        else:
            painter.fillPath(path, qc(p.bg))

        painter.fillRect(QRectF(0, 0, self.side.width(), self.height()),
                         qc(p.sidebar, 0.05 if p.dark else 0.5))

        painter.setClipping(False)
        painter.setPen(QPen(qc(p.border, 0.11 if p.dark else 0.08), 1))
        painter.drawPath(path)
        painter.end()

    def _rebuild_backdrop(self) -> None:
        try:
            pos = self.mapToGlobal(QPoint(0, 0))
            self._bg = BACKDROP.render(THEME.p, (self.width(), self.height()), pos,
                                       THEME.blur_active)
            self.update()
        except Exception:
            self._bg = None

    def moveEvent(self, e):
        super().moveEvent(e)
        self._bg_timer.start(140)

    # ---------- 窗口行为 ----------
    def _toggle_max(self) -> None:
        if self.isMaximized():
            self.showNormal()
            self.btn_max.set_kind("max")
        else:
            self.showMaximized()
            self.btn_max.set_kind("restore")

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            gp = ev.globalPosition().toPoint()
            if self.mapFromGlobal(gp).y() < 48:
                self._dragging = True
                self._drag_pos = gp - self.frameGeometry().topLeft()
        elif t == QEvent.MouseMove and self._dragging:
            if not self.isMaximized():
                self.move(ev.globalPosition().toPoint() - self._drag_pos)
        elif t == QEvent.MouseButtonRelease:
            self._dragging = False
        elif t == QEvent.MouseButtonDblClick:
            gp = ev.globalPosition().toPoint()
            if self.mapFromGlobal(gp).y() < 48:
                self._toggle_max()
                return True
        return super().eventFilter(obj, ev)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "toast"):
            self.toast._place()
        if hasattr(self, "_bg_timer"):
            self._bg_timer.start(120)

    # ---------- 导航 ----------
    AUTO_SUB_KEYS = ("programs", "queue", "logs")
    SUB_KEYS = ("fm", "rules", "game_rules") + AUTO_SUB_KEYS
    TITLES = {"home": "总览", "games": "游戏列表", "fm": "文件夹关键词映射",
              "rules": "规则库", "game_rules": "程序检查规则",
              "programs": "程序库", "logs": "运行日志",
              "queue": "队列执行", "settings": "设置"}
    PAGE_INDEX = {"home": 0, "games": 1, "fm": 2, "rules": 3,
                  "game_rules": 4, "programs": 5, "logs": 6,
                  "queue": 7, "settings": 8}

    def _set_methods_expanded(self, on: bool) -> None:
        self.sub_holder.setVisible(on)
        self.nav_methods.set_expanded(on)

    def _set_auto_expanded(self, on: bool) -> None:
        self.auto_sub_holder.setVisible(on)
        self.nav_auto.set_expanded(on)

    def _highlight_collapsed_group(self, group_btn, sub_keys) -> None:
        """收起二级菜单时，若当前仍停留在该组子页，让一级项保持高亮。"""
        if self._nav_key not in sub_keys:
            return
        for nav in self.nav_group:
            nav.set_active(nav is group_btn)

    def _on_nav(self, key: str) -> None:
        if key in ("methods", "automation"):
            sub_keys = (("fm", "rules", "game_rules") if key == "methods"
                        else self.AUTO_SUB_KEYS)
            visible = (self.sub_holder.isVisible() if key == "methods"
                       else self.auto_sub_holder.isVisible())
            setter = (self._set_methods_expanded if key == "methods"
                      else self._set_auto_expanded)
            last_key = (self._last_methods_key if key == "methods"
                        else self._last_auto_key)
            # 当前不在该组子页：点一级项直接展开并进入上次子页（不再只是把菜单藏起来）
            if self._nav_key not in sub_keys:
                if not visible:
                    setter(True)
                key = last_key
            else:
                # 已在组内：点一级项展开 / 收起，并回到上次看的子页
                on = not visible
                setter(on)
                if not on:
                    self._highlight_collapsed_group(
                        self.nav_methods if key == "methods" else self.nav_auto,
                        sub_keys)
                    return
                key = last_key
        if key in self.AUTO_SUB_KEYS:
            self._last_auto_key = key
            if not self.auto_sub_holder.isVisible():
                self._set_auto_expanded(True)
        elif key in ("fm", "rules", "game_rules"):
            self._last_methods_key = key
            if not self.sub_holder.isVisible():
                self._set_methods_expanded(True)
        self._nav_key = key
        self.stack.setCurrentIndex(self.PAGE_INDEX[key])
        for nav in self.nav_group:
            nav.set_active(nav.key == key)
        # 二级项高亮时一级项不再重复铺底色，避免两块高亮叠在一起
        self.nav_methods.set_active(False)
        self.nav_auto.set_active(False)
        self.page_title.setText(self.TITLES[key])
        if key == "logs" and hasattr(self, "page_logs"):
            self.page_logs.reload_files()

    # ---------- 托盘 / 定时 ----------
    def _dev_shot(self, path: str) -> None:
        try:
            self.showNormal()
            self.repaint()
            QApplication.processEvents()
            self.grab().save(path)
        except Exception:
            pass
        if os.environ.get("AM_SHOT_EXIT") == "1":
            QTimer.singleShot(200, self.quit_app)

    def _init_tray(self) -> None:
        icon_file = resource_path("assets/icon.ico")
        icon = QIcon(icon_file) if os.path.exists(icon_file) else QIcon()
        self.tray = TrayIcon(icon, self)
        self.tray.open_main.connect(self.show_main)
        self.tray.open_settings.connect(lambda: self.show_main("settings"))
        self.tray.check_now.connect(self._tray_check_now)
        self.tray.send_notify.connect(self.send_notify)
        self.tray.cancel_task.connect(self.cancel_tasks)
        self.tray.open_log_dir.connect(self._open_log_dir_from_tray)
        self.tray.autostart_toggled.connect(self._set_autostart)
        self.tray.quit_requested.connect(self.quit_app)
        self.tray.refresh_style()
        self.tray.set_autostart(autostart.is_enabled())
        self.tray.set_tooltip("", 0)
        self.tray.show()
        # v1.10.55：启动后延迟检测最近异常记录——崩溃多发生在无人值守时段，
        # 只写日志等于没发现；有记录才弹，避免每次启动都打扰
        QTimer.singleShot(1500, self._startup_crash_hint)

    def _open_log_dir_from_tray(self) -> None:
        """托盘「打开日志目录」（v1.10.55）：打不开时给一个气泡提示。"""
        if not diag.open_log_dir():
            try:
                self.tray.notify("日常检查器", "打不开日志目录：%s" % diag.log_dir())
            except Exception:
                pass

    def _startup_crash_hint(self) -> None:
        """启动后检测 crash.log 近期是否新增异常（v1.10.55），有才弹气泡。"""
        try:
            hint = diag.crash_recent()
            if hint and getattr(self, "tray", None) is not None:
                self.tray.notify("日常检查器 · 检测到异常记录", hint)
        except Exception:
            pass

    def _init_scheduler(self) -> None:
        self.sched_timer = QTimer(self)
        self.sched_timer.timeout.connect(self._on_schedule_tick)
        # 墙钟记录「上次真正发起检查」的时刻：QTimer 在系统休眠期间不推进，
        # 按「一次性设满整段间隔」计时的话，合盖睡一晚醒来还要再等好几个小时。
        self._sched_last_run = 0.0
        self._apply_schedule()

    def _apply_schedule(self) -> None:
        bg = self.cfg.setdefault("background", {})
        if not hasattr(self, "sched_timer"):
            return
        self.sched_timer.stop()
        if bg.get("check_enabled", False):
            # 固定 60 秒粒度，每次 tick 按墙钟判断是否已到间隔：休眠唤醒后最多
            # 1 分钟就补上检查，而不是继续等大间隔的剩余时间
            self.sched_timer.start(60_000)

    def _on_schedule_tick(self) -> None:
        bg = self.cfg.setdefault("background", {})
        if not bg.get("check_enabled", False):
            return
        try:
            minutes = max(5, int(bg.get("interval_min", 720) or 720))
        except (TypeError, ValueError):
            minutes = 720
        now = time.time()
        # 时间被回拨（NTP 校时）时 now - last 可能为负，按「还没到点」处理即可
        if self._sched_last_run and (now - self._sched_last_run) < minutes * 60:
            return
        if self.check_worker and self.check_worker.isRunning():
            return
        self._sched_last_run = now
        self.start_check(silent=True)

    def _auto_notify_ding(self, text: str, nf: dict) -> bool:
        """按通知配置解析钉钉凭据并交给顺序发送器；未选钉钉渠道或未配置凭据返回 False。"""
        try:
            if "dingtalk" not in automation.notify_channels(self.cfg, nf):
                return False
            webhook, secret, _src = automation.notify_dingtalk_creds(self.cfg, nf)
        except Exception:
            return False
        if not webhook:
            return False
        sender = getattr(self, "_auto_notify_sender", None)
        if sender is None:
            sender = AutoNotifySender()
            self._auto_notify_sender = sender
        sender.submit(webhook, secret, text)
        return True

    def _on_notify_delivery(self, ok: bool, info: str, attempts: int) -> None:
        """通知最终投递结果（v1.10.51）：失败在首页提示，成功后自动清除。"""
        try:
            page = getattr(self, "page_home", None)
            if page is None or not hasattr(page, "set_notify_alert"):
                return
            if ok:
                page.set_notify_alert("")
            else:
                page.set_notify_alert(
                    "通知发送失败（%s，已重试 %d 次）：%s · 下次推送成功后自动消失"
                    % (time.strftime("%H:%M"), max(0, int(attempts) - 1), info))
        except Exception:
            pass

    def _on_wegame_login(self, ev: dict) -> None:
        """WeGame 需要重新登录（v1.10.51）：按队列设置推送提醒（托盘气泡 + 钉钉）。"""
        try:
            s = qe.queue_cfg(self.cfg).get("settings") or {}
            if not bool(s.get("wegame_login_notify", True)):
                return
            name = str(ev.get("name") or "任务")
            msg = "「%s」检测到 WeGame 重新登录窗口，任务已自动结束，需重新登录后再执行" % name
            try:
                if getattr(self, "tray", None) is not None:
                    self.tray.notify("日常检查器 · 需要重新登录 WeGame", msg)
            except Exception:
                pass
            nf = automation.notify_cfg(self.cfg)
            if nf.get("enabled"):
                self._auto_notify_ding("【%s】%s" % (core.APP_NAME, msg), nf)
        except Exception:
            pass

    def _notify_queue_abort(self, summary: dict, abort: str) -> None:
        """队列调度异常中止（v1.10.55）：托盘气泡 + 钉钉，独立于整轮汇总通知。

        熔断多发生在凌晨无人值守时段，只写日志白天才能发现；这里按
        wegame_login_notify 的同款口径立即推送，托盘气泡始终弹（开关只控
        钉钉等远程推送），确保坐在电脑前也能第一时间看到。"""
        try:
            s = qe.queue_cfg(self.cfg).get("settings") or {}
            if not bool(s.get("abort_notify", True)):
                return
            rid = str(summary.get("run_id") or "")
            trigger = str(summary.get("trigger") or "")
            head = "队列调度异常中止" + ("（%s%s）" % (rid, " · " + _queue_trigger_label(trigger) if trigger else "")) if (rid or trigger) else "队列调度异常中止"
            msg = "%s：%s" % (head, abort)
            try:
                if getattr(self, "tray", None) is not None:
                    self.tray.notify("日常检查器 · 队列调度异常", msg)
            except Exception:
                pass
            nf = automation.notify_cfg(self.cfg)
            if nf.get("enabled"):
                self._auto_notify_ding("【%s】%s" % (core.APP_NAME, msg), nf)
        except Exception:
            pass

    def _auto_notify_step(self, source: str, name: str, step_label: str,
                          step_name: str, status: str, elapsed_sec=None,
                          detail: str = "", index: int = 0, attempt=None,
                          when: float | None = None) -> None:
        """单步/单任务最终结果通知（v1.10.23）：只发钉钉，不发 Windows 气泡。"""
        try:
            nf = automation.notify_cfg(self.cfg)
            if not nf.get("enabled") or not nf.get("step_enabled", True):
                return
            if not automation.notify_timing_allows(nf, status):
                return
            text = automation.render_step_notify_text(
                self.cfg, source, name, step_label, step_name, status,
                elapsed_sec, detail, when=when, index=index, attempt=attempt)
            self._auto_notify_ding(text, nf)
        except Exception:
            pass

    def _auto_notify_queue_step(self, entry: dict) -> None:
        """队列单个任务最终结果通知（自动重跑只发最终结果，未执行的不发）。"""
        try:
            status = str(entry.get("status") or "")
            if status not in ("done", "failed", "timeout"):
                return
            detail = str(entry.get("detail") or "")
            if detail.startswith("未执行"):
                return
            # Windows 托盘弹窗（v1.10.45）：任务最终失败时本地即时提醒。
            # 独立于远程推送（钉钉等关了也照样弹）；只认「重跑耗尽 / 补跑仍失败」
            # 的终态，重跑中间态不打扰；依赖级联失败（根因任务已提醒过）不弹。
            if status in ("failed", "timeout"):
                try:
                    s = qe.queue_cfg(self.cfg).get("settings") or {}
                    if (bool(s.get("win_notify_failed", True))
                            and self.tray is not None
                            and ("失败待处理" in detail or "补跑仍失败" in detail)):
                        self.tray.notify("日常检查器 · 任务失败", "「%s」%s" % (
                            str(entry.get("name") or "未命名任务"), detail))
                except Exception:
                    pass
            nf = automation.notify_cfg(self.cfg)
            if not nf.get("enabled") or not nf.get("step_enabled", True):
                return
            if not automation.notify_timing_allows(nf, status):
                return
            iid = str(entry.get("item_id") or "")
            idx = int(getattr(self, "_queue_notify_order", {}).get(iid, 0) or 0)
            total = int(getattr(self, "_queue_notify_total", 0) or 0)
            # v1.10.50：已执行计数（当前最终出结果的任务序数，含本条）
            self._queue_result_count = int(getattr(self, "_queue_result_count", 0) or 0) + 1
            executed = self._queue_result_count
            text = automation.render_queue_done_notify_text(
                self.cfg, entry, executed, total, idx)
            self._auto_notify_ding(text, nf)
        except Exception:
            pass

    def _auto_notify_queue_summary(self, summary: dict) -> None:
        """队列整轮结束汇总通知（v1.10.23：钉钉 + 可选 Windows 系统通知）。"""
        try:
            nf = automation.notify_cfg(self.cfg)
            if not nf.get("enabled"):
                return
            if not nf.get("summary_enabled", True):
                return
            status = str(summary.get("status") or "failed")
            if not automation.notify_timing_allows(nf, status):
                return
            now = time.time()
            started = qe.parse_time(summary.get("started_at")) or now
            ended = qe.parse_time(summary.get("ended_at")) or now
            if ended < started:
                ended = now
            trigger = str(summary.get("trigger") or "manual")
            label = _queue_trigger_label(trigger)
            entries = summary.get("entries") or []
            if not entries and summary.get("fatal"):
                entries = [{"name": "队列运行异常", "status": "failed",
                            "detail": str(summary.get("fatal"))}]
            text = automation.render_queue_notify_text(
                self.cfg, label, status, started, ended, entries)
            self._auto_notify_ding(text, nf)
            if "windows" in automation.notify_channels(self.cfg, nf):
                self._notify("队列执行「%s」%s" % (label, _auto_status_label(status)),
                             text)
        except Exception:
            pass

    # ---------- 任务结果后的单程序日常检查（v1.10.50） ----------
    def _queue_task_daily_check(self, entry: dict) -> None:
        """每个队列任务结果出来后，单独检查对应程序的日常日志（不跑全量检查）。

        只读扫描，不写历史 / 无错天数；命中「程序日常已完成」才发送通知。
        """
        try:
            entry = dict(entry or {})
            if str(entry.get("detail") or "").startswith("未执行"):
                return
            key = (str(entry.get("item_id") or ""), str(entry.get("ended_at") or ""),
                   str(entry.get("status") or ""))
            seen = getattr(self, "_queue_daily_check_seen", None)
            if seen is None:
                seen = set()
                self._queue_daily_check_seen = seen
            if key in seen:
                return
            seen.add(key)
            worker = SingleCheckWorker(self.cfg, entry, parent=self)
            if not hasattr(self, "_queue_daily_check_workers"):
                self._queue_daily_check_workers = []
            self._queue_daily_check_workers.append(worker)
            worker.checked.connect(self._on_queue_task_daily_checked)
            worker.finished.connect(
                lambda w=worker: self._queue_daily_check_workers.remove(w)
                if w in self._queue_daily_check_workers else None)
            worker.start()
        except Exception:
            pass

    def _on_queue_task_daily_checked(self, info: dict) -> None:
        """单程序日常检查结果回来：命中完成才发送「程序日常已完成」。"""
        try:
            info = info if isinstance(info, dict) else {}
            task = str(info.get("task") or "")
            if str(info.get("source") or "") != "log":
                qe.log.write("任务「%s」日常检查：未找到对应日志检查项目"
                             % (task or "未命名任务"), "WARN")
                return
            done = bool(info.get("done"))
            if not done:
                qe.log.write("任务「%s」日常检查：未完成（%s）"
                             % (task or "未命名任务", str(info.get("detail") or "")),
                             "WARN")
                return
            qe.log.write("任务「%s」日常检查：已完成（命中 %s）"
                         % (task or "未命名任务",
                            time.strftime("%H:%M:%S", time.localtime(
                                float(info.get("match_ts") or time.time())))))
            nf = automation.notify_cfg(self.cfg)
            if not nf.get("enabled") or not nf.get("step_enabled", True):
                return
            if not automation.notify_timing_allows(nf, "done"):
                return
            text = automation.render_program_daily_notify_text(self.cfg, info)
            self._auto_notify_ding(text, nf)
        except Exception:
            pass

    # ---------- 队列执行 ----------
    def _queue_settings(self) -> dict:
        s = dict(qe.queue_cfg(self.cfg)["settings"])
        ov = getattr(self, "_queue_manual_retry", None)
        if isinstance(ov, dict):
            s.update(ov)
        return s

    def _check_states(self) -> dict:
        """最近一次日志检查结果 {游戏名: done/failed/unknown}（v1.10.17 队列优先级用）。"""
        out = {}
        for g in (getattr(self, "games", None) or []):
            try:
                out[str(g.name)] = str(getattr(g, "daily", "") or "unknown")
            except Exception:
                continue
        return out

    def _refresh_queue_cycle_meta(self, now: Optional[float] = None) -> dict:
        """按各任务刷新时间核对当周期日志（v1.10.26），并缓存供热加入/等待复用。"""
        now = time.time() if now is None else now
        try:
            meta = qe.check_queue_cycles(self.cfg, now=now)
        except Exception as e:
            try:
                qe.log.write("核对当周期日志失败：%s" % e, "WARN")
            except Exception:
                pass
            meta = {}
        self._queue_cycle_meta_cache = meta
        self._queue_cycle_meta_ts = now
        return meta

    def _queue_cycle_meta_for_ui(self) -> dict:
        return self._refresh_queue_cycle_meta()

    def _queue_cycle_meta_cached(self, now: Optional[float] = None,
                                 max_age: float = 60.0) -> dict:
        """缓存复用周期日志元信息；超过 max_age 秒自动重扫（v1.10.27）。

        运行中热加入定时器每 30 秒重估一次，以前一直拿启动那一刻的缓存
        （长队列跨刷新点后元信息过期）；现在缓存 60 秒过期，保证刷新点过去
        后新周期的日志状态能及时反映出来。
        """
        now = time.time() if now is None else now
        meta = getattr(self, "_queue_cycle_meta_cache", None)
        ts = float(getattr(self, "_queue_cycle_meta_ts", 0.0) or 0.0)
        if isinstance(meta, dict) and ts > 0 and (now - ts) < max_age:
            return meta
        return self._refresh_queue_cycle_meta(now)

    def _start_queue_from_page(self, options: dict | None = None) -> None:
        """队列页「执行队列」：带上标签筛选与本次手动执行选项（重跑上限）。"""
        self._queue_manual_retry = dict(options) if options else None
        self.start_queue(False, filter_tag_id=self.page_queue.current_filter_tag_id())

    def _cleanup_old_logs_before(self, scene: str) -> None:
        """检查 / 队列执行前的旧日志清理（v1.10.48）；结果写自动化日志。

        总开关关闭或没有程序被清过时静默返回；删了东西才写日志并刷新
        运行日志页。任何异常都吞掉，绝不阻塞检查 / 队列主流程。
        """
        try:
            r = automation.cleanup_old_logs(self.cfg)
        except Exception:
            return
        if r.get("skipped") or not r.get("count"):
            return
        names = "、".join(os.path.basename(d.rstrip("\\/")) for d in r["dirs"]) or "-"
        automation.log.write("%s前旧日志清理：删除 %d 个文件（%s）"
                             % (scene, r["count"], names))
        for err in r["errors"][:3]:
            automation.log.write("旧日志清理失败：%s" % err, "WARN")
        if hasattr(self, "page_logs"):
            try:
                self.page_logs.reload_files()
            except Exception:
                pass

    def start_queue(self, cli_mode: bool = False, tag_ids=None,
                    trigger: str = "manual", filter_tag_id: str = "",
                    only_ids=None) -> bool:
        """开始一轮队列执行（手动）：打开执行窗口并启动 QueueWorker。

        filter_tag_id：界面「全部标签」下拉当前选中的标签 id（空 = 不筛选，
        跑全部可执行任务）；CLI 的 tag_ids 参数优先。
        only_ids（v1.10.46）：仅执行这些任务 id（失败重试场景；None = 不限定）。
        v1.10.25：没有立即可执行任务、但当天还有任务的刷新点未到时，不提示失败
        也不退出——进入「等待刷新点」状态，到最近刷新点后重新评估并执行。
        """
        if getattr(self, "_queue_waiting", False):
            self.toast.show_text("队列正在等待刷新点", ok=False)
            return False
        if getattr(self, "_queue_post_state", "idle") != "idle":
            self.toast.show_text("队列正在检查日志结果，请稍候", ok=False)
            return False
        if self._queue_running or (self.queue_worker is not None and self.queue_worker.isRunning()):
            self.toast.show_text("队列正在运行中", ok=False)
            return False
        # 队列执行前先清旧日志（v1.10.48）：总开关 + 程序条目勾选才生效
        self._cleanup_old_logs_before("队列执行")
        q = qe.queue_cfg(self.cfg)
        if not q["items"]:
            if not cli_mode:
                self._on_nav("queue")
            self.toast.show_text("还没有任务，先在「队列执行」页添加", ok=False)
            return False
        want = list(tag_ids or [])
        if not want and filter_tag_id:
            want = [filter_tag_id]
        now = time.time()
        # v1.10.26：启动前先按各任务刷新时间核对当周期日志：本周期已完成跳过、
        # 未完成才执行；手动执行时未完成项全部再重试一次（不受自动重跑限制）
        cycle_meta = self._refresh_queue_cycle_meta(now)
        entries, skipped = qe.build_execution_plan(
            self.cfg, now=now, tag_ids=want or None,
            check_states=self._check_states(),
            cycle_meta=cycle_meta, manual=(trigger == "manual"))
        if only_ids is not None:
            # v1.10.46：只重试指定任务（失败重试）：过滤执行项与跳过项
            self._queue_only_ids = [str(x) for x in only_ids if str(x or "").strip()]
            idset = set(self._queue_only_ids)
            entries = [e for e in entries
                       if str(e.get("item_id") or "") in idset]
            skipped = [s for s in skipped
                       if str(s.get("item_id") or "") in idset]
        elif not cli_mode:
            self._queue_only_ids = []
        if not want:
            self._queue_last_skipped = skipped
        else:
            # 按标签筛选时：被标签排除的不算「跳过」提示，界面只显示执行项
            self._queue_last_skipped = [s for s in skipped
                                        if s.get("reason") != "不满足标签筛选"]
        # v1.10.25：没有任何可执行任务，但当天还有任务的刷新点未到 → 原地等待
        if not entries and not cli_mode:
            waits = qe.refresh_wait_candidates(
                self.cfg, now=now, tag_ids=want or None,
                check_states=self._check_states(), cycle_meta=cycle_meta)
            if waits:
                self._begin_queue_wait(waits, want, trigger)
                names = ("、".join(qe.tag_names_of_ids(want, q["tags"]))
                         if want else "")
                nxt = time.strftime("%H:%M", time.localtime(self._queue_wait_until))
                self.toast.show_text(
                    ("按标签「%s」" % names if names else "")
                    + "暂无可执行任务，等待刷新点 %s（%d 项）" % (nxt, len(waits)))
                return True
        # 标签筛选提示（执行窗口标题下也可见）
        if want:
            names = "、".join(qe.tag_names_of_ids(want, q["tags"])) or "指定标签"
            if not entries:
                self.page_queue.set_status("按标签「%s」筛选后没有可执行任务" % names)
                self._on_nav("queue")
                self.toast.show_text("按标签「%s」没有可执行任务（已选标签的任务本周期都已完成或不可执行）"
                                     % names, ok=False)
                return False
            self.toast.show_text("按标签「%s」执行：%d 项" % (names, len(entries)))
        if not entries and not cli_mode:
            done_skips = [s for s in skipped
                          if str(s.get("reason") or "").startswith("本周期日志已完成")]
            if skipped and len(done_skips) < len(skipped):
                msg = "没有可执行任务（%d 项已跳过，详见队列页原因）" % len(skipped)
            else:
                msg = "本周期日志均已完成，没有可执行任务"
            self.page_queue.set_status(msg)
            self.toast.show_text(msg, ok=False)
            return False
        status = ((("按标签「%s」执行：%d 项。" % ("、".join(qe.tag_names_of_ids(want, q["tags"])) or "指定标签", len(entries)))
                   if want else
                   "正在执行队列：本周期未完成 %d 项（跳过 %d 项）…" % (len(entries), len(skipped)))
                  + "运行中可编辑队列；到刷新点的任务会自动加入。")
        self._begin_queue_round(entries, want, trigger, status_text=status)
        return True

    # ---------- v1.10.46 队列增强：暂停 / 失败重试 / 定时自动运行 / 报告 ----------
    def toggle_queue_pause(self, paused: bool = True) -> None:
        """暂停 / 继续队列调度（运行中的任务照常结束，待跑列表保留）。"""
        if not getattr(self, "_queue_running", False) or self.queue_worker is None:
            return
        try:
            self.queue_worker.set_paused(bool(paused))
        except Exception:
            return
        self.page_queue.set_paused(bool(paused))
        self.toast.show_text("队列已暂停（运行中的任务照常结束，继续后接着调度）"
                             if paused else "队列已继续")

    def retry_last_queue_failed(self) -> None:
        """仅重跑上一轮失败 / 超时的队列任务（v1.10.46）。"""
        if getattr(self, "_queue_waiting", False):
            self.toast.show_text("队列正在等待刷新点", ok=False)
            return
        if getattr(self, "_queue_post_state", "idle") != "idle":
            self.toast.show_text("队列正在检查日志结果，请稍候", ok=False)
            return
        if (self._queue_running
                or (self.queue_worker is not None and self.queue_worker.isRunning())):
            self.toast.show_text("队列正在运行中", ok=False)
            return
        st = qe.load_queue_state()
        lr = st.get("last_run") or {}
        ids = []
        for e in (lr.get("entries") or []):
            if e.get("status") in ("failed", "timeout") and e.get("item_id"):
                iid = str(e.get("item_id"))
                if iid not in ids:
                    ids.append(iid)
        if not ids:
            self.toast.show_text("上一轮没有失败或超时的任务", ok=False)
            return
        if self.start_queue(False, trigger="manual", only_ids=ids):
            self.toast.show_text("重试上一轮失败任务：%d 项" % len(ids))

    def _on_queue_auto_tick(self) -> None:
        """每天固定时刻自动执行一轮队列（queue_auto_time；空 = 关闭）。"""
        try:
            q = qe.queue_cfg(self.cfg)
            s = q["settings"]
            want = qe.norm_hhmm(s.get("queue_auto_time"))
            if not want:
                return
            if time.strftime("%H:%M") != want:
                return
            today = time.strftime("%Y-%m-%d")
            if str(s.get("queue_auto_last") or "") == today:
                return
            if getattr(self, "_queue_waiting", False):
                return
            if getattr(self, "_queue_post_state", "idle") != "idle":
                return
            if (self._queue_running
                    or (self.queue_worker is not None and self.queue_worker.isRunning())):
                return
            if self.start_queue(False, trigger="auto"):
                # 闸门写回配置（下次 load 仍在）
                self.cfg.setdefault("queue", {}).setdefault("settings", {})[
                    "queue_auto_last"] = today
                core.save_config(self.cfg)
        except Exception:
            pass

    def export_latest_report(self) -> None:
        """导出最近一次检查的报告（Markdown / CSV）（v1.10.46）。"""
        runs = history.load().get("runs") or []
        if not runs:
            self.toast.show_text("还没有检查记录可导出报告", ok=False)
            return
        default = "检查报告-%s.md" % time.strftime("%Y%m%d")
        path, _sel = QFileDialog.getSaveFileName(
            self, "导出本次检查报告", default,
            "Markdown 报告 (*.md);;CSV 表格 (*.csv)")
        if not path:
            return
        try:
            text = (history.build_report_csv(runs[0])
                    if path.lower().endswith(".csv")
                    else history.build_report_md(runs[0]))
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write(text)
        except OSError as e:
            self.toast.show_text("导出失败：%s" % e, ok=False)
            return
        self.toast.show_text("已导出检查报告 → %s" % os.path.basename(path))

    def _begin_queue_round(self, entries: list, tag_filter: list, trigger: str,
                           status_text: str = "", only_ids=None) -> None:
        """开始一轮实际执行：建执行窗/重置通知序号/启动 QueueWorker。"""
        if only_ids is None:
            only_ids = list(getattr(self, "_queue_only_ids", []) or [])
        self._queue_final_notified = False
        self._queue_post_check_ok = False
        self._queue_waiting = False
        self._queue_wait_after_status = ""
        self._queue_wait_items = []
        self._queue_wait_until = 0.0
        try:
            self._queue_wait_timer.stop()
        except Exception:
            pass
        self._ensure_queue_window()
        self.page_queue.set_running(True)
        if status_text:
            self.page_queue.set_status(status_text)
        self.queue_win.begin_run(entries, "", trigger)
        self._queue_notify_order = {str(e.get("item_id") or ""): i + 1
                                    for i, e in enumerate(entries) if e.get("item_id")}
        self._queue_notify_total = len(entries)
        self._queue_trigger = trigger
        self._queue_result_count = 0
        self.queue_worker = QueueWorker(entries, self._queue_settings(), trigger=trigger)
        self.queue_worker.event.connect(self._on_queue_event)
        self.queue_worker.done.connect(self._on_queue_done)
        self._start_queue_watch(entries, tag_filter, only_ids=only_ids)
        self._queue_running = True
        self.queue_worker.start()

    # ---------- 等待刷新点（v1.10.25） ----------
    def _queue_wait_tag_label(self) -> str:
        if not self._queue_tag_filter:
            return ""
        try:
            names = qe.tag_names_of_ids(self._queue_tag_filter,
                                        qe.queue_cfg(self.cfg)["tags"])
        except Exception:
            names = []
        return ("标签：" + "、".join(names)) if names else ""

    def _begin_queue_wait(self, waits: list, tag_filter: list,
                          trigger: str = "manual", only_ids=None,
                          manual=None, force: bool = False) -> None:
        self._stop_queue_watch()
        self._queue_tag_filter = [str(t) for t in (tag_filter or []) if t]
        self._queue_only_ids = [str(x) for x in (only_ids or []) if str(x or "").strip()]
        self._queue_known_ids = set()
        self._queue_trigger = trigger
        self._queue_wait_manual = (bool(manual) if manual is not None
                                   else trigger == "manual")
        self._queue_wait_force = bool(force)
        self._queue_wait_after_status = ""
        self._queue_waiting = True
        self._queue_wait_items = [dict(w) for w in (waits or [])]
        self._queue_wait_until = min(
            [float(w.get("next_ts") or 0) for w in self._queue_wait_items] or [0.0])
        self._ensure_queue_window()
        self.page_queue.set_running(True)
        self.queue_win.begin_wait(self._queue_wait_items, self._queue_wait_tag_label())
        nxt = time.strftime("%H:%M", time.localtime(self._queue_wait_until))
        line = ("没有立即可执行的任务；%d 项等待刷新点，最近 %s（%s）"
                % (len(self._queue_wait_items), nxt,
                   "、".join(str(w.get("name") or "")
                             for w in self._queue_wait_items[:6])))
        if self.queue_win is not None:
            self.queue_win.append_log(line)
        qe.log.write(line)
        self._update_queue_wait_status()
        self._queue_wait_timer.start()

    def _update_queue_wait_status(self) -> None:
        if not getattr(self, "_queue_waiting", False):
            return
        left = max(0, int(self._queue_wait_until - time.time()))
        hh, rem = divmod(left, 3600)
        mm, ss = divmod(rem, 60)
        left_txt = ("%02d:%02d:%02d" % (hh, mm, ss)) if hh else ("%02d:%02d" % (mm, ss))
        nxt = time.strftime("%H:%M", time.localtime(self._queue_wait_until))
        self.page_queue.set_status(
            "等待刷新点 %s：还有 %s，%d 项任务到点后自动执行（可继续编辑或停止）"
            % (nxt, left_txt, len(self._queue_wait_items)))

    def _on_queue_wait_tick(self) -> None:
        if not getattr(self, "_queue_waiting", False):
            try:
                self._queue_wait_timer.stop()
            except Exception:
                pass
            return
        if time.time() < self._queue_wait_until:
            self._update_queue_wait_status()
            return
        self._queue_resume_from_wait()

    def _queue_resume_from_wait(self) -> None:
        """刷新点到点：重新评估；有可执行任务就开跑，否则等下一个刷新点或结束等待。"""
        if not getattr(self, "_queue_waiting", False):
            return
        tag_filter = list(getattr(self, "_queue_tag_filter", []) or [])
        only_ids = list(getattr(self, "_queue_only_ids", []) or [])
        manual = bool(getattr(self, "_queue_wait_manual",
                              getattr(self, "_queue_trigger", "manual") == "manual"))
        try:
            now = time.time()
            cycle_meta = self._refresh_queue_cycle_meta(now)
            entries, skipped = qe.build_execution_plan(
                self.cfg, now=now, tag_ids=tag_filter or None,
                check_states=self._check_states(),
                cycle_meta=cycle_meta, manual=manual,
                only_ids=only_ids or None)
        except Exception as e:
            self._end_queue_wait("重新评估执行计划失败：%s" % e)
            return
        if entries:
            status = ("刷新点已到：开始执行 %d 项（跳过 %d 项）…"
                      % (len(entries), len(skipped)))
            qe.log.write("刷新点已到，重新评估队列：%d 项可执行" % len(entries))
            self._queue_last_skipped = ([s for s in skipped
                                         if s.get("reason") != "不满足标签筛选"]
                                        if tag_filter else skipped)
            self._begin_queue_round(
                entries, tag_filter,
                getattr(self, "_queue_trigger", "manual") or "manual",
                status_text=status, only_ids=only_ids)
            return
        waits = qe.refresh_wait_candidates(
            self.cfg, now=now, tag_ids=tag_filter or None,
            check_states=self._check_states(), cycle_meta=cycle_meta,
            only_ids=only_ids or None,
            include_future_days=getattr(self, "_queue_wait_force", False))
        if waits:
            self._queue_wait_items = [dict(w) for w in waits]
            self._queue_wait_until = min(float(w.get("next_ts") or 0) for w in waits)
            if self.queue_win is not None:
                self.queue_win.update_wait(waits, self._queue_wait_tag_label())
            qe.log.write("刷新点到点但暂无可执行任务，继续等待下一个刷新点 %s"
                         % time.strftime("%H:%M",
                                         time.localtime(self._queue_wait_until)))
            self._update_queue_wait_status()
            return
        after = str(getattr(self, "_queue_wait_after_status", "") or "")
        self._end_queue_wait("刷新点已到，但没有可执行任务（队列未执行）",
                             finalize_status=after)

    def _end_queue_wait(self, status_text: str = "", toast_msg: str = "",
                        finalize_status: str = "") -> None:
        self._queue_waiting = False
        self._queue_wait_items = []
        self._queue_wait_until = 0.0
        self._queue_wait_after_status = ""
        try:
            self._queue_wait_timer.stop()
        except Exception:
            pass
        self.page_queue.set_running(False)
        self.page_queue.set_status(status_text or "等待已结束（队列未执行）")
        if self.queue_win is not None:
            self.queue_win.end_wait(status_text or "等待已结束")
        if toast_msg:
            self.toast.show_text(toast_msg, ok=False)
        qe.log.write(status_text or "等待已结束（队列未执行）", "WARN")
        if finalize_status:
            self._finalize_queue_session(finalize_status)

    def _queue_wait_replan(self) -> None:
        """等待刷新点期间编辑了队列：立即重估；有可执行任务就开跑。"""
        if not getattr(self, "_queue_waiting", False):
            return
        tag_filter = list(getattr(self, "_queue_tag_filter", []) or [])
        only_ids = list(getattr(self, "_queue_only_ids", []) or [])
        manual = bool(getattr(self, "_queue_wait_manual",
                              getattr(self, "_queue_trigger", "manual") == "manual"))
        try:
            now = time.time()
            cycle_meta = self._queue_cycle_meta_cached(now)
            entries, skipped = qe.build_execution_plan(
                self.cfg, now=now, tag_ids=tag_filter or None,
                check_states=self._check_states(),
                cycle_meta=cycle_meta, manual=manual,
                only_ids=only_ids or None)
        except Exception:
            return
        if entries:
            qe.log.write("等待期间队列配置变更：已有 %d 项可执行，立即开始执行"
                         % len(entries))
            self._queue_last_skipped = ([s for s in skipped
                                         if s.get("reason") != "不满足标签筛选"]
                                        if tag_filter else skipped)
            self._begin_queue_round(
                entries, tag_filter,
                getattr(self, "_queue_trigger", "manual") or "manual",
                status_text="队列配置已更新：开始执行 %d 项（跳过 %d 项）…"
                            % (len(entries), len(skipped)),
                only_ids=only_ids)
            return
        waits = qe.refresh_wait_candidates(
            self.cfg, now=now, tag_ids=tag_filter or None,
            check_states=self._check_states(), cycle_meta=cycle_meta,
            only_ids=only_ids or None,
            include_future_days=getattr(self, "_queue_wait_force", False))
        if waits:
            self._queue_wait_items = [dict(w) for w in waits]
            self._queue_wait_until = min(float(w.get("next_ts") or 0) for w in waits)
            if self.queue_win is not None:
                self.queue_win.update_wait(waits, self._queue_wait_tag_label())
            self._update_queue_wait_status()
            return
        after = str(getattr(self, "_queue_wait_after_status", "") or "")
        self._end_queue_wait("没有可执行任务，也没有等待刷新点的任务（队列未执行）",
                             "已没有可等待刷新点的任务", finalize_status=after)

    # ---------- 运行中热加入（v1.10.24） ----------
    def _start_queue_watch(self, entries: list, tag_filter: list, only_ids=None) -> None:
        """记录本轮标签筛选 / 命令行任务范围与已入列任务，启动每 30 秒重估定时器。"""
        self._queue_tag_filter = [str(t) for t in (tag_filter or []) if t]
        self._queue_only_ids = [str(x) for x in (only_ids or []) if str(x or "").strip()]
        self._queue_known_ids = {str(e.get("item_id") or "")
                                 for e in (entries or []) if e.get("item_id")}
        self._queue_replan_timer.start()

    def _stop_queue_watch(self) -> None:
        try:
            self._queue_replan_timer.stop()
        except Exception:
            pass

    def _hot_add_from_plan(self) -> None:
        """把运行中「新变成可执行」的任务加入当前轮次（v1.10.24）。

        触发：队列页运行中编辑（新增/启用/修改，config_changed）+ 每 30 秒重估——
        刷新时间到点后任务按原有可执行规则变为可执行，自动补进本轮待执行。
        已在本次执行列表里的任务不重复加入（不消耗补跑资格）。
        """
        if not getattr(self, "_queue_running", False):
            return
        worker = self.queue_worker
        if worker is None or not worker.isRunning():
            return
        known = set(getattr(self, "_queue_known_ids", set()) or set())
        now = time.time()
        try:
            entries, _skipped = qe.build_execution_plan(
                self.cfg, now=now,
                tag_ids=list(getattr(self, "_queue_tag_filter", []) or []) or None,
                check_states=self._check_states(),
                exclude_ids=known,
                cycle_meta=self._queue_cycle_meta_cached(now),
                manual=False,
                only_ids=list(getattr(self, "_queue_only_ids", []) or []) or None)
        except Exception:
            return
        new_entries = [e for e in entries
                       if str(e.get("item_id") or "") not in known]
        if not new_entries:
            return
        try:
            accepted = worker.add_entries(new_entries)
        except Exception:
            accepted = False
        if accepted:
            self._queue_known_ids = known | {str(e.get("item_id") or "")
                                             for e in new_entries}

    def _ensure_queue_window(self) -> None:
        if self.queue_win is None:
            self.queue_win = QueueExecWindow(self.cfg)
            self.queue_win.stop_requested.connect(self.stop_queue)
            self.queue_win.closed.connect(self._on_queue_window_closed)
        self.queue_win.refresh_theme()
        # showNormal + raise_ + activateWindow 三连在 Windows 上仍可能只闪任务栏
        # （非活动窗口不允许抢焦点），这里先 showNormal 顶到前台，再延迟一拍补一次
        # requestActivate，保证点「执行队列」后执行小窗一定弹到眼前。
        self.queue_win.showNormal()
        self.queue_win.raise_()
        self.queue_win.activateWindow()
        QTimer.singleShot(120, self._focus_queue_window)

    def _focus_queue_window(self) -> None:
        w = getattr(self, "queue_win", None)
        if w is not None and not w.isHidden():
            w.raise_()
            w.activateWindow()
            try:
                w.requestActivate()
            except Exception:
                pass

    def _on_queue_window_closed(self) -> None:
        w = self.queue_win
        self.queue_win = None
        if w is not None:
            w.deleteLater()

    # ---------- 链执行窗口 ----------
    def stop_queue(self) -> None:
        # v1.10.25：等待刷新点期间点停止 → 取消等待（队列未执行）
        if getattr(self, "_queue_waiting", False):
            after = str(getattr(self, "_queue_wait_after_status", "") or "")
            self._end_queue_wait("已取消等待刷新点（队列未执行）",
                                 finalize_status="stopped" if after else "")
            self.toast.show_text("已取消等待刷新点")
            return
        # v1.10.25：结束后日志检查/自动重跑判定期间点停止 → 不再自动重跑
        if getattr(self, "_queue_post_state", "idle") == "checking":
            was_final = (str(getattr(self, "_queue_post_mode", "") or "") == "final")
            self._queue_post_state = "idle"
            self._queue_post_mode = ""
            qe.log.write("用户取消队列结束后的日志检查 / 自动重跑", "WARN")
            if self.queue_win is not None:
                self.queue_win.append_log("[自动检查] 已取消（用户停止）")
            msg = ("队列已结束（用户取消结束前日常检查）" if was_final
                   else "队列已结束（用户取消日志检查 / 自动重跑）")
            self.page_queue.set_status(msg)
            self._finalize_queue_session("stopped")
            return
        w = self.queue_worker
        if w is not None and w.isRunning():
            w.cancel.set()
            self.page_queue.set_status("正在停止：强杀运行中的任务…（未执行任务记为失败，不自动重跑）")
            if self.queue_win is not None:
                self.queue_win.set_status("正在停止…")
            self.toast.show_text("已请求停止队列")
        else:
            self.page_queue.set_running(False)

    def _on_queue_event(self, ev: dict) -> None:
        try:
            kind = ev.get("kind")
            if kind == "run_start":
                # v1.10.50：每个任务结果出来后「已执行/所有程序」进度从 0 重新计
                self._queue_result_count = 0
                # v1.10.52：队列开跑时运行日志页自动切到「队列日志」跟随
                self.page_logs.follow_queue()
                if self.queue_win is not None:
                    self.queue_win.begin_run(ev.get("entries") or [],
                                             ev.get("run_id") or "",
                                             ev.get("trigger") or "")
            elif kind == "log":
                if self.queue_win is not None:
                    self.queue_win.append_log(ev.get("line") or "")
                self.page_logs.queue_line.emit(ev.get("line") or "")
            elif kind == "session_warn":
                # v1.10.53：会话锁定/断开 / ACE 残留告警（日志已由 log 事件写入）
                ln = str(ev.get("line") or "")
                if ln:
                    self.page_queue.set_status(ln)
                    self.toast.show_text(ln, ok=False)
            elif kind == "plan":
                # 运行中加入任务：整份执行列表更新（执行窗口/通知序号同步刷新）
                if self.queue_win is not None:
                    self.queue_win.apply_event(ev)
                ents = ev.get("entries") or []
                self._queue_known_ids = {str(e.get("item_id") or "")
                                         for e in ents if e.get("item_id")}
                self._queue_notify_order = {
                    str(e.get("item_id") or ""): i + 1
                    for i, e in enumerate(ents) if e.get("item_id")}
                self._queue_notify_total = len(ents)
                added = ev.get("added") or []
                if added:
                    self.page_queue.set_status(
                        "运行中加入任务：%s（自动按调度规则排队）"
                        % "、".join(str(e.get("name") or "") for e in added))
            elif kind == "wegame_login":
                self._on_wegame_login(ev)
            elif kind == "entry":
                if self.queue_win is not None:
                    self.queue_win.apply_event(ev)
                e = ev.get("entry") or {}
                st = e.get("status")
                if st in ("done", "failed", "timeout"):
                    self.page_queue.set_status(
                        "队列执行中：%s · %s（%s）"
                        % (e.get("name") or "",
                           {"done": "已完成", "failed": "失败", "timeout": "超时"}.get(st, st),
                           e.get("detail") or ""))
                    self._auto_notify_queue_step(e)
                    # v1.10.50：每个任务结果出来后单独检查对应程序的日常日志
                    self._queue_task_daily_check(e)
        except Exception:
            pass

    def _on_queue_done(self, summary: dict) -> None:
        self._queue_running = False
        self._stop_queue_watch()
        status = summary.get("status") or "failed"
        entries = summary.get("entries") or []
        n_done = sum(1 for e in entries if e.get("status") == "done")
        # v1.10.53：未执行（定时暂停/停止/依赖失败等）单独一栏，不混进失败/超时
        n_notrun = sum(1 for e in entries
                       if str(e.get("detail") or "").startswith("未执行"))
        n_bad = sum(1 for e in entries
                    if e.get("status") in ("failed", "timeout")
                    and not str(e.get("detail") or "").startswith("未执行"))
        n_skip = sum(1 for e in entries if e.get("status") == "skipped")
        if status == "done":
            if not entries:
                msg = "没有可执行任务"
            elif n_done == 0 and n_bad == 0 and n_skip:
                msg = "队列结束：%d 项已跳过，没有执行" % n_skip
            else:
                msg = "队列执行完成：%d 项全部成功" % n_done
        elif status == "stopped":
            if n_notrun:
                msg = "队列已停止：完成 %d，失败 %d，未执行 %d" % (n_done, n_bad, n_notrun)
            else:
                msg = "队列已停止：完成 %d，失败/未执行 %d" % (n_done, n_bad + n_notrun)
        else:
            if n_notrun:
                msg = "队列执行结束：完成 %d，失败/超时 %d，未执行 %d" % (
                    n_done, n_bad, n_notrun)
            else:
                msg = "队列执行结束：完成 %d，失败/超时 %d" % (n_done, n_bad + n_notrun)
        self.page_queue.set_status(msg + "（日志：queue_logs/）")
        self.toast.show_text(msg, ok=(status == "done"))
        # v1.10.55：调度熔断/运行器异常中止立即推送（托盘气泡 + 钉钉），
        # 不等整轮汇总的档位/时段控制——异常中止本身就是需要人知道的事
        abort = str(summary.get("abort_reason")
                    or summary.get("fatal") or "").strip()
        if abort and status == "stopped":
            self._notify_queue_abort(summary, abort)
        # v1.10.35：本轮有条目才发汇总（CLI 无可执行任务时不再发空汇总）
        if entries:
            self._auto_notify_queue_summary(summary)
        if hasattr(self, "page_programs"):
            # v1.10.35：队列轮次结束同步刷新程序库卡片的最近运行（队列 ↔ 链信息共享）
            try:
                self.page_programs.refresh_program_records()
            except Exception:
                pass
        if self.queue_win is not None:
            self.queue_win.apply_event({"kind": "run_done", "status": status,
                                        "last_run": summary})
        # v1.10.25：每轮结束（非用户停止）自动检查日志，未完成且本轮执行过的
        # 任务自动重跑一轮（v1.10.26 起每任务每周期最多 1 次）；没有后续动作时再收尾
        self._queue_after_round(summary)

    def _queue_after_round(self, summary: dict) -> None:
        """一轮结束后的收尾：强制暂停 → 自动检查/重跑 → 结束前日常检查 → 收尾。"""
        status = str(summary.get("status") or "failed")
        entries = [dict(e) for e in (summary.get("entries") or []) if isinstance(e, dict)]
        self._queue_last_entries = entries
        self._queue_last_round_status = status
        if getattr(self, "_force_pause_pending", None):
            self._finalize_queue_session("stopped")
            return
        executed = [e for e in entries
                    if e.get("status") in ("done", "failed", "timeout")
                    and not str(e.get("detail") or "").startswith("未执行")
                    and (str(e.get("started_at") or "").strip()
                         or e.get("attempt") or e.get("elapsed_sec"))]
        try:
            settings = qe.queue_cfg(self.cfg)["settings"]
            auto_on = bool(settings.get("auto_rerun", True))
            final_on = bool(settings.get("final_check", True))
        except Exception:
            auto_on, final_on = True, True
        # 1) 自动重跑判定（每轮结束都静默检查一次当周期日志）
        if status != "stopped" and auto_on and executed:
            self._queue_post_state = "checking"
            self._queue_post_mode = "rerun"
            self.page_queue.set_status(
                "队列本轮结束，正在检查日志日常结果（判断是否需要自动重跑）…")
            if self.queue_win is not None:
                self.queue_win.append_log("[自动检查] 本轮结束，正在检查日志日常结果…")
            qe.log.write("队列本轮结束：自动执行日志检查（判断是否需要重跑）")
            QTimer.singleShot(120, self._start_queue_post_check)
            return
        # 2) v1.10.26：队列执行最后触发一次日常检查（不重跑时也刷新结果）
        # v1.10.29：本轮没有任何条目（如 CLI --run-queue 时无可执行任务）不跑无意义的检查
        if status != "stopped" and final_on and entries:
            self._queue_post_state = "checking"
            self._queue_post_mode = "final"
            self.page_queue.set_status("队列执行结束，正在触发一次日常检查（刷新结果）…")
            if self.queue_win is not None:
                self.queue_win.append_log("[日常检查] 队列结束，正在触发一次日常检查…")
            qe.log.write("队列执行结束：触发最后日常检查（仅刷新结果，不自动重跑）")
            QTimer.singleShot(120, self._start_queue_post_check)
            return
        if entries:
            self._queue_continue_or_finalize(status)
        else:
            self._finalize_queue_session(status)

    def _queue_continue_or_finalize(self, status: str) -> None:
        """一轮结束（含结束前检查 / 自动重跑）后：还有早于强制暂停的刷新点未到
        就继续等待热加入；否则真正收尾（v1.10.33）。

        刷新点不早于下一次定时强制暂停的任务不等待（等不到），仍按「前一天周期」
        由下一轮队列以未完成日志纳入执行——如 07:20 强制暂停下的 08:00 刷新任务。
        """
        if status == "stopped" or getattr(self, "_force_pause_pending", None):
            self._finalize_queue_session(status)
            return
        tag_filter = list(getattr(self, "_queue_tag_filter", []) or [])
        only_ids = list(getattr(self, "_queue_only_ids", []) or [])
        waits: list = []
        try:
            now = time.time()
            cycle_meta = self._refresh_queue_cycle_meta(now)
            waits = qe.refresh_wait_candidates(
                self.cfg, now=now, tag_ids=tag_filter or None,
                check_states=self._check_states(), cycle_meta=cycle_meta,
                only_ids=only_ids or None, include_future_days=False)
        except Exception:
            waits = []
        if waits:
            try:
                nearest = min(float(w.get("next_ts") or 0) for w in waits)
            except Exception:
                nearest = time.time()
            qe.log.write("本轮结束，仍有 %d 项等到刷新点后执行（最近 %s）"
                         % (len(waits), time.strftime("%H:%M",
                                                      time.localtime(nearest))))
            self._begin_queue_wait(
                waits, tag_filter,
                getattr(self, "_queue_trigger", "manual") or "manual",
                only_ids=only_ids, manual=False, force=False)
            self._queue_wait_after_status = status
            return
        self._finalize_queue_session(status)

    def _start_queue_post_check(self) -> None:
        """启动队列结束后的内部日志检查（静默：不弹提示/不重复发日常通知）。"""
        if getattr(self, "_queue_post_state", "idle") != "checking":
            return
        if getattr(self, "_force_pause_pending", None):
            self._queue_post_state = "idle"
            self._finalize_queue_session("stopped")
            return
        cw = getattr(self, "check_worker", None)
        if cw is not None and cw.isRunning():
            # 用户恰好正在检查日志：等它结束再跑一轮新的，避免拿到过期结果
            QTimer.singleShot(300, self._start_queue_post_check)
            return
        self.start_check(silent=True, post_check=True)

    def _queue_post_check_done(self, result: dict) -> None:
        """内部日志检查结果回来：final 模式只刷新结果；rerun 模式按当周期日志决定是否重跑。"""
        if getattr(self, "_queue_post_state", "idle") != "checking":
            return
        self._queue_post_state = "idle"
        mode = str(getattr(self, "_queue_post_mode", "") or "rerun")
        self._queue_post_mode = ""
        status = self._queue_last_round_status or "failed"
        result = result if isinstance(result, dict) else {}
        # 只有真正完成的结束前日常检查才允许触发「结束后发送通知」；
        # 启动异常、取消、fatal 都不会走到这里的结果判定。
        self._queue_post_check_ok = not (
            bool(result.get("cancelled")) or bool(result.get("fatal")))
        win = self.queue_win

        def _log_line(text: str, level: str = "INFO") -> None:
            qe.log.write(text, level)
            if win is not None:
                win.append_log("[自动检查] " + text)

        if getattr(self, "_force_pause_pending", None):
            self._finalize_queue_session("stopped")
            return

        if mode == "final":
            if result.get("cancelled") or result.get("fatal"):
                why = ("检查被取消" if result.get("cancelled")
                       else ("检查出错：%s" % result.get("fatal")))
                _log_line("结束前日常检查未完成（%s）" % why, "WARN")
                self.page_queue.set_status("队列已结束（日常检查未完成：%s）" % why)
                self._finalize_queue_session(status)
            else:
                failed_n = len([x for x in (result.get("failed") or []) if str(x).strip()])
                _log_line("结束前日常检查完成：未完成 %d 项" % failed_n)
                self.page_queue.set_status(
                    "队列已结束；已触发一次日常检查（未完成 %d 项，详见首页）" % failed_n)
                self._queue_continue_or_finalize(status)
            return

        if result.get("cancelled") or result.get("fatal"):
            why = ("检查被取消" if result.get("cancelled")
                   else ("检查出错：%s" % result.get("fatal")))
            _log_line("日志检查未完成（%s），不自动重跑" % why, "WARN")
            self.page_queue.set_status("队列已结束（日志检查未完成，未自动重跑）")
            self._finalize_queue_session(status)
            return

        # 以「各任务刷新时间起算的当周期日志」为准，找本轮已执行但仍未完成的任务
        entries = self._queue_last_entries or []
        now = time.time()
        cycle_meta = self._refresh_queue_cycle_meta(now)
        try:
            cands = qe.auto_rerun_item_ids_cycle(self.cfg, entries, cycle_meta)
        except Exception:
            cands = []
        if not cands:
            _log_line("日志检查：当周期日志显示本轮已执行任务均已完成，无需自动重跑")
            self._queue_continue_or_finalize(status)
            return

        st = qe.load_queue_state()
        q = qe.queue_cfg(self.cfg)
        settings = q["settings"]
        items_by_id = {str(it.get("id") or ""): it for it in q["items"]}
        ids = set(items_by_id)
        elig = []
        cycle_keys = {}
        for iid in cands:
            if iid not in ids:
                continue
            it = items_by_id[iid]
            key = qe.cycle_key(now, qe.item_refresh_time(it, settings))
            cycle_keys[iid] = key
            if qe.item_state(st, iid).get("auto_rerun_cycle") != key:
                elig.append(iid)
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        if not elig:
            if cands:
                why = ("当周期日志显示 %d 项仍未完成，但对应任务本周期已自动重跑过"
                       "（每项每周期最多 1 次），不再自动重跑" % len(cands))
            else:
                why = "当周期日志显示未完成，但没有对应的已执行队列任务，不自动重跑"
            _log_line(why, "WARN")
            self.page_queue.set_status("队列已结束；" + why)
            self._queue_continue_or_finalize(status)
            return

        # 只重跑仍未完成的任务（排除其余任务，避免顺带改到别的任务状态）
        all_ids = set(ids)
        tag_filter = list(getattr(self, "_queue_tag_filter", []) or [])
        try:
            new_entries, _sk = qe.build_execution_plan(
                self.cfg, now=now, tag_ids=tag_filter or None,
                check_states=self._check_states(),
                exclude_ids=all_ids - set(elig), force_ids=set(elig),
                cycle_meta=cycle_meta, manual=False,
                only_ids=list(getattr(self, "_queue_only_ids", []) or []) or None)
        except Exception as e:
            _log_line("生成自动重跑列表失败：%s，不自动重跑" % e, "WARN")
            self.page_queue.set_status("队列已结束（生成自动重跑列表失败）")
            self._finalize_queue_session(status)
            return
        if not new_entries:
            _log_line("日志检查未完成 %d 项，但对应任务均已不可执行（停用/删除/标签不匹配），"
                      "不自动重跑" % len(elig), "WARN")
            self.page_queue.set_status("队列已结束（未完成的任务已不可执行，未自动重跑）")
            self._queue_continue_or_finalize(status)
            return

        # 记录本周期已自动重跑（每任务每周期最多 1 次）；先落盘再启动下一轮
        st2 = qe.load_queue_state()
        for e in new_entries:
            iid = str(e.get("item_id") or "")
            qe.set_item_state(st2, iid,
                              auto_rerun_cycle=cycle_keys.get(iid, ""),
                              auto_rerun_date=today)
        qe.save_queue_state(st2)

        names = "、".join(str(e.get("name") or "") for e in new_entries)
        _log_line("当周期日志显示 %d 项未完成 → 自动重跑 %d 项：%s"
                  % (len(cands), len(new_entries), names), "WARN")
        trigger = str(getattr(self, "_queue_trigger", "manual") or "manual")
        status_text = ("日志检查发现 %d 项未完成，自动重跑 %d 项：%s…"
                       % (len(cands), len(new_entries),
                          "、".join(str(e.get("name") or "")
                                    for e in new_entries[:5])))
        self._begin_queue_round(new_entries, tag_filter, trigger,
                                status_text=status_text,
                                only_ids=list(self._queue_only_ids or []) or None)

    def _maybe_queue_final_notify(self, status: str) -> bool:
        """队列会话结束时发送一次日常检查汇总通知（v1.10.31，final_check_notify）。

        发送口径：渠道、钉钉机器人与「额外通知」档位（不发送时不发）都遵循
        「设置 → 通知」；不弹预览。
        v1.10.40：不再受「仅每日首次 / 今日已推送」限制——会话开始时（或当天更早）
        已经推过一次日常检查，结束时仍会再发一次最终结果汇总，避免早上收到的是
        刚开始时的全未完成快照、真正跑完后的结果反而一条都不发。
        """
        if (status == "stopped" or getattr(self, "_force_pause_pending", None)
                or getattr(self, "_queue_final_notified", False)
                or not getattr(self, "_queue_post_check_ok", False)):
            return False
        try:
            settings = qe.queue_cfg(self.cfg)["settings"]
            if not settings.get("final_check_notify", False):
                return False
        except Exception:
            return False
        chans = core.get_notify_channels(self.cfg)
        mode = core.auto_notify_mode(self.cfg)
        # 会话结束汇总按「本次会话的最终结果」发送：already_today 传 False，
        # 让 daily_first 档位也放行（off 档位仍会由 plan_notify 拦下）。
        ok, source = core.plan_notify(
            cli_mode=False, cli_notify=False, auto=True,
            cancelled=False, channels=chans, already_today=False,
            auto_mode=mode)
        if not ok or not getattr(self, "last_result", None):
            return False
        try:
            nw = getattr(self, "notify_worker", None)
            if "dingtalk" in chans and nw is not None and nw.isRunning():
                # 已有日常检查通知在途，不抢占 worker，也不把本次标记成已发送
                return False
            self._notify_source = source
            self._notify_win_sent = False
            if "windows" in chans:
                summary = self.engine.build_all_messages(self.last_result)[3][1]
                self._notify_win_sent = self._notify("日常检查", summary)
            self._queue_final_notified = True
            if "dingtalk" in chans:
                self._send_notify_worker(source)
            elif self._notify_win_sent:
                core.mark_notified(self.cfg, source, 1)
            self._refresh_notify_ui()
            return True
        except Exception as e:
            qe.log.write("队列结束日常检查通知失败：%s" % e, "WARN")
            return False

    def _finalize_queue_session(self, status: str) -> None:
        """整个队列会话真正结束（含自动检查/自动重跑）：收尾界面、CLI 与自动退出。"""
        self._queue_post_state = "idle"
        self._queue_post_mode = ""
        self._queue_running = False
        self._queue_manual_retry = None
        self._stop_queue_watch()
        self.page_queue.set_running(False)
        self._maybe_queue_final_notify(status)
        # v1.10.35：整个会话真正结束（非用户停止 / 非强制暂停 / 非 CLI）后
        # 自动关闭执行窗口；最终汇总已在最后一轮 _on_queue_done 发出
        if (status != "stopped" and self.queue_win is not None
                and not getattr(self, "_force_pause_pending", None)
                and not getattr(self, "_cli_seq_active", False)):
            QTimer.singleShot(1500, self._close_queue_window)
        if getattr(self, "_force_pause_pending", None):
            if getattr(self, "_cli_seq_active", False):
                self._cli_exit_code = 1
                self._cli_seq_active = False
            self._force_pause_after_stop()
            return
        if getattr(self, "_cli_seq_active", False):
            if status != "done":
                self._cli_exit_code = 1
            # 先等已排队的自动化通知发完（无待发时立即继续，不增加延迟）
            QTimer.singleShot(0, lambda: self._after_auto_notify_drain(
                self._complete_cli_round))
            return
        # v1.10.24：手动执行队列结束后自动退出程序（全局设置 quit_after_run）
        if self._queue_quit_after_run(status):
            QTimer.singleShot(
                300, lambda: self._after_auto_notify_drain(self.quit_app))

    # ---------- 定时强制暂停（v1.10.26） ----------
    def _queue_session_active(self) -> bool:
        if getattr(self, "_queue_running", False):
            return True
        if getattr(self, "_queue_waiting", False):
            return True
        if getattr(self, "_queue_post_state", "idle") != "idle":
            return True
        w = getattr(self, "queue_worker", None)
        try:
            if w is not None and w.isRunning():
                return True
        except Exception:
            pass
        return False

    def _on_force_pause_tick(self) -> None:
        now = time.time()
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        if day != getattr(self, "_force_pause_day", ""):
            self._force_pause_day = day
            self._force_pause_fired = set()
        if getattr(self, "_force_pause_pending", None):
            return
        if not self._queue_session_active():
            return
        try:
            settings = self._queue_settings()
        except Exception:
            return
        due = qe.due_pause_rules(settings, now, getattr(self, "_force_pause_fired", set()))
        if not due:
            return
        for r in due:
            self._force_pause_fired.add(qe.pause_fire_key(now, r))
        self._trigger_force_pause(due[0])

    def _trigger_force_pause(self, rule: dict) -> None:
        """到点强制停止当前队列会话，清理当前任务后执行规则动作。"""
        if getattr(self, "_force_pause_pending", None):
            return
        rule = dict(rule or {})
        act = str(rule.get("action") or "stop")
        desc = qe.PAUSE_ACTION_TEXT.get(act, act)
        self._force_pause_pending = rule
        line = "定时强制暂停触发：%s → %s" % (rule.get("time") or "", desc)
        qe.log.write(line, "WARN")
        if self.queue_win is not None:
            try:
                self.queue_win.append_log("[定时暂停] " + line)
            except Exception:
                pass
        # 等待刷新点：立即取消等待
        if getattr(self, "_queue_waiting", False):
            self._end_queue_wait("定时强制暂停：已取消等待（%s）" % desc)
            self._finalize_queue_session("stopped")
            return
        # 结束后检查日志 / 自动重跑判定：立即中止判定
        if getattr(self, "_queue_post_state", "idle") != "idle":
            self._queue_post_state = "idle"
            self._queue_post_mode = ""
            self._finalize_queue_session("stopped")
            return
        w = getattr(self, "queue_worker", None)
        if w is not None and w.isRunning():
            # v1.10.53：停止原因改写为「定时强制暂停」——未执行/强杀条目的说明与
            # 日志不再混写成「用户停止」，与手动点停止区分
            try:
                w.runner.set_stop_reason("定时强制暂停")
            except Exception:
                pass
            w.cancel.set()
            self.page_queue.set_status("定时强制暂停：正在强杀当前任务并清理脚本/游戏…")
            if self.queue_win is not None:
                try:
                    self.queue_win.set_status("定时强制暂停：正在停止并清理…")
                except Exception:
                    pass
            return
        self._finalize_queue_session("stopped")

    def _force_pause_after_stop(self) -> None:
        """队列已停止并清理完毕：按规则执行仅暂停 / 退出 / 重启 / 关机 / 睡眠。"""
        rule = getattr(self, "_force_pause_pending", None)
        self._force_pause_pending = None
        if not rule:
            return
        act = str(rule.get("action") or "stop")
        desc = qe.PAUSE_ACTION_TEXT.get(act, act)
        if act == "stop":
            msg = "定时强制暂停：队列已停止（%s）" % desc
            self.page_queue.set_status(msg)
            self.toast.show_text(msg)
            qe.log.write(msg)
            return
        if act == "exit":
            msg = "定时强制暂停：队列已停止，即将退出程序"
            self.page_queue.set_status(msg)
            self.toast.show_text(msg)
            qe.log.write(msg)
            QTimer.singleShot(300, lambda: self._after_auto_notify_drain(self.quit_app))
            return
        try:
            delay = int(self._queue_settings().get(
                "force_pause_delay_sec", qe.DEFAULT_SETTINGS["force_pause_delay_sec"]))
        except Exception:
            delay = 30
        delay = max(5, min(600, delay))
        msg = "定时强制暂停：%d 秒后%s（倒计时内可取消）" % (delay, desc)
        self.page_queue.set_status(msg)
        self.toast.show_text(msg)
        qe.log.write(msg)
        choice = self._prompt_power_action(act, delay)
        if choice == "cancel":
            cancel_msg = "已取消定时强制暂停动作（%s）；队列保持停止" % desc
            self.page_queue.set_status(cancel_msg)
            self.toast.show_text(cancel_msg, ok=False)
            qe.log.write(cancel_msg, "WARN")
            return
        qe.log.write("定时强制暂停：执行动作 %s" % desc)
        self._execute_power_action(act)

    def _prompt_power_action(self, action: str, delay: int) -> str:
        dlg = PowerActionDialog(self, action, delay)
        dlg.exec()
        return str(getattr(dlg, "choice", "cancel") or "cancel")

    def _execute_power_action(self, action: str) -> None:
        if os.name != "nt":
            qe.log.write("定时强制暂停：非 Windows 环境忽略电源动作 %s" % action, "WARN")
            return
        try:
            if action == "reboot":
                subprocess.Popen(["shutdown", "/r", "/f", "/t", "0"])
            elif action == "shutdown":
                subprocess.Popen(["shutdown", "/s", "/f", "/t", "0"])
            elif action == "sleep":
                subprocess.Popen(["rundll" + "32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        except Exception as e:
            qe.log.write("定时强制暂停动作执行失败（%s）：%s" % (action, e), "ERROR")

    def _queue_quit_after_run(self, status: str) -> bool:
        """队列结束后是否自动退出 DailyChecker（仅手动启动、未被 CLI 接管时）。"""
        if getattr(self, "_quitting", False):
            return False
        if getattr(self, "_cli_seq_active", False):
            return False
        if getattr(self, "_queue_post_state", "idle") != "idle":
            return False
        if getattr(self, "_queue_waiting", False):
            return False
        trig = str(getattr(self, "_queue_trigger", "") or "")
        if trig == "cli":
            return False
        try:
            return bool(qe.queue_cfg(self.cfg)["settings"].get("quit_after_run", True))
        except Exception:
            return True

    def _after_auto_notify_drain(self, callback, timeout_ms: int = 8000) -> None:
        """等待自动化钉钉队列与日常检查通知 worker 排空后执行回调；无待发时同步继续。"""
        sender = getattr(self, "_auto_notify_sender", None)
        nw = getattr(self, "notify_worker", None)
        try:
            pending = int(sender.pending()) if sender is not None else 0
        except Exception:
            pending = 0
        try:
            nw_busy = bool(nw is not None and nw.isRunning())
        except Exception:
            nw_busy = False
        if pending <= 0 and not nw_busy:
            callback()
            return
        deadline = time.time() + max(0, int(timeout_ms)) / 1000.0

        def _poll() -> None:
            try:
                left = int(sender.pending()) if sender is not None else 0
            except Exception:
                left = 0
            try:
                busy = bool(nw is not None and nw.isRunning())
            except Exception:
                busy = False
            if (left <= 0 and not busy) or time.time() >= deadline:
                callback()
            else:
                QTimer.singleShot(120, _poll)

        QTimer.singleShot(0, _poll)

    # ---------- CLI 顺序编排（--run-queue / --check 按参数顺序） ----------
    def _begin_cli_sequence(self, seq: list, tags: list, c: dict) -> None:
        self._cli_seq = [s for s in (seq or []) if s in ("run_queue", "check")]
        if not self._cli_seq:
            self._cli_seq = ["run_queue"]
        self._cli_seq_tags = list(tags or [])
        self._cli_seq_ctx = dict(c or {})
        self._cli_seq_active = True
        self._cli_exit_code = 0
        self._advance_cli_sequence()

    def _advance_cli_sequence(self) -> None:
        if not self._cli_seq_active:
            return
        while self._cli_seq:
            step = self._cli_seq.pop(0)
            if step == "run_queue":
                # v1.10.25：界面正在等待刷新点时由命令行接管（取消等待后按 CLI 规则执行）
                if getattr(self, "_queue_waiting", False):
                    self._end_queue_wait("命令行队列执行接管：已取消界面等待（队列未执行）")
                if (self._queue_running
                        or getattr(self, "_queue_post_state", "idle") != "idle"
                        or (self.queue_worker is not None
                            and self.queue_worker.isRunning())):
                    self._cli_seq.insert(0, "run_queue")
                    return
                ok_tags, tag_ids, _unknown, msg = qe.resolve_tag_names(
                    self.cfg, self._cli_seq_tags)
                if not ok_tags:
                    qe.log.write("CLI 队列执行：%s，已取消" % msg, "ERROR")
                    self._cli_exit_code = 2
                    continue
                ok_items, only_ids, msg_items = qe.resolve_item_refs(
                    self.cfg, self._cli_seq_ctx.get("items") or [])
                if not ok_items:
                    qe.log.write("CLI 队列执行：%s，已取消" % msg_items, "ERROR")
                    self._cli_exit_code = 2
                    continue
                manual_flag = bool(self._cli_seq_ctx.get("queue_manual"))
                force_flag = bool(self._cli_seq_ctx.get("force_queue"))
                q = qe.queue_cfg(self.cfg)
                if not q["items"]:
                    qe.log.write("CLI 队列执行：没有任务")
                    continue
                now_cli = time.time()
                cycle_meta = self._refresh_queue_cycle_meta(now_cli)
                entries, skipped = qe.build_execution_plan(
                    self.cfg, now=now_cli, tag_ids=tag_ids or None,
                    check_states=self._check_states(),
                    cycle_meta=cycle_meta, manual=manual_flag,
                    only_ids=only_ids or None)
                self._queue_last_skipped = skipped
                # v1.10.32：CLI 与 GUI 统一——0 项可执行但当天仍有刷新点未到时，
                # 不立即结束队列，保持运行等待最近刷新点并热加入；由 07:20 强制暂停
                # 或全部任务完成收尾，--quit-after 不会在等待态提前退出。
                # --force-queue：强制等待模式，允许跨日刷新点，直到 07:20 定时强制暂停。
                if not entries:
                    waits = qe.refresh_wait_candidates(
                        self.cfg, now=now_cli, tag_ids=tag_ids or None,
                        check_states=self._check_states(), cycle_meta=cycle_meta,
                        only_ids=only_ids or None,
                        include_future_days=force_flag)
                    if waits:
                        self._begin_queue_wait(
                            waits, tag_ids or [], "cli",
                            only_ids=only_ids or None, manual=manual_flag,
                            force=force_flag)
                        qe.log.write("CLI 队列执行%s：暂无可执行任务，等待刷新点 %s（%d 项）"
                                     % ("（强制等待）" if force_flag else "",
                                        time.strftime("%H:%M", time.localtime(
                                            self._queue_wait_until)), len(waits)))
                        return
                self._ensure_queue_window()
                self.page_queue.set_running(True)
                self.page_queue.set_status(
                    "正在执行队列：本周期未完成 %d 项（跳过 %d 项）…" % (len(entries), len(skipped)))
                self.queue_win.begin_run(entries, "", "cli")
                self._queue_notify_order = {str(e.get("item_id") or ""): i + 1
                                            for i, e in enumerate(entries) if e.get("item_id")}
                self._queue_notify_total = len(entries)
                self._queue_trigger = "cli"
                self.queue_worker = QueueWorker(entries, self._queue_settings(), trigger="cli")
                self.queue_worker.event.connect(self._on_queue_event)
                self.queue_worker.done.connect(self._on_queue_done)
                self._start_queue_watch(entries, tag_ids or [],
                                        only_ids=only_ids or None)
                self._queue_running = True
                self.queue_worker.start()
                return
            if step == "check":
                ctx = dict(self._cli_seq_ctx)
                ctx["check"] = True
                self._cli_override = ctx
                self.start_check(silent=True)
                return
        self._cli_seq_active = False
        self._complete_cli_round()

    def _close_queue_window(self) -> None:
        w = self.queue_win
        self.queue_win = None
        if w is not None:
            try:
                w._running = False
                w.close()
            except Exception:
                pass
            try:
                w.deleteLater()
            except Exception:
                pass

    def dispatch_payload(self, payload: dict, conn=None) -> None:
        """处理第二实例转发来的 CLI / 显示请求（main() 的 _dispatch 调用）。"""
        p = payload or {}
        c = dict(p.get("cli") or {})
        req_id = str(p.get("req_id") or "")
        page = str(p.get("page") or "")
        if c.get("stop_queue"):
            self.stop_queue()
            return
        if c.get("run_queue"):
            seq = list(c.get("sequence") or ["run_queue"])
            if c.get("quit_after"):
                if "check" in seq:
                    self._cli_quit_after = True
                else:
                    self._cli_close_exec_on_done = True
            if p.get("wait") and conn is not None:
                self._cli_waiters.append((conn, req_id))
            self._begin_cli_sequence(seq, c.get("tags") or [], c)
            return
        if c.get("send_notify"):
            if c.get("quit_after"):
                self._cli_quit_after = True
            if p.get("wait") and conn is not None:
                self._cli_waiters.append((conn, req_id))
            QTimer.singleShot(0, self._cli_send_notify_now)
            return
        if c.get("check") or c.get("notify"):
            # --quit-after 强制生效：转发来的也照退出，不再保护常驻托盘。
            if c.get("quit_after"):
                self._cli_quit_after = True
            if p.get("wait") and conn is not None:
                self._cli_waiters.append((conn, req_id))
            self._cli_override = c
            if c.get("check"):
                QTimer.singleShot(0, lambda: self.start_check(silent=True))
            else:
                QTimer.singleShot(0, self._cli_send_notify)
            return
        if page:
            self.show_main(page)
            return
        if p.get("show") or not p.get("hidden"):
            self.show_main()

    def show_main(self, page: str | None = None) -> None:
        self._silent_check = False
        if page:
            self._on_nav(page)
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _notify(self, title: str, body: str) -> bool:
        """弹系统通知。返回是否真的弹了：没有托盘时不算发过，别记进「今日已推送」。"""
        if self.tray is not None:
            self.tray.notify(title, body)
            return True
        return False

    def _set_autostart(self, on: bool) -> None:
        ok = autostart.set_enabled(bool(on), silent=True)
        self.cfg.setdefault("background", {})["run_at_startup"] = bool(on and ok)
        self._save_cfg()
        if self.tray is not None:
            self.tray.set_autostart(bool(on and ok))
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_background()
        self.toast.show_text("已设置为开机后台启动" if (on and ok) else
                             ("已取消开机启动" if not on else "设置开机启动失败"))

    def _flush_live_edits(self) -> None:
        """退出前收一下还在输入框里、没来得及失焦的文本。

        钉钉 webhook / 密钥 / 检测数据目录 / 日志文件夹都只在 editingFinished
        保存：敲完直接关窗口或从托盘退出，焦点没离开，改动就丢了。
        """
        objs = [getattr(self, "page_settings", None)]
        mp = getattr(self, "page_methods", None)
        if mp is not None:
            objs.append(getattr(mp, "folder", None))
        for obj in objs:
            fn = getattr(obj, "flush_edits", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def _shutdown(self) -> None:
        """统一退出入口：先取消并等待所有后台线程，再保存配置退出。

        托盘「退出」以前绕过 closeEvent，扫描/通知还在跑就 QApplication.quit()，
        会留下半成品状态甚至 QThread destroyed while running 崩溃。
        """
        if getattr(self, "_shutting_down", False):
            return
        self._shutting_down = True
        self._quitting = True
        self._stop_queue_watch()
        try:
            self._force_pause_timer.stop()
        except Exception:
            pass
        self._force_pause_pending = None
        try:
            self._queue_wait_timer.stop()
        except Exception:
            pass
        self._queue_waiting = False
        self._queue_post_state = "idle"
        self._queue_post_mode = ""
        self._check_post = False
        self.engine.cancel.set()
        try:
            for name in ("check_worker", "notify_worker", "_ding_test_worker",
                         "queue_worker"):
                w = getattr(self, name, None)
                if w is None:
                    continue
                wc = getattr(w, "cancel", None)
                if wc is not None and hasattr(wc, "set"):
                    wc.set()
                if w.isRunning():
                    if not w.wait(8000):
                        # 通知线程最长可达 42s（4 条消息 + 停顿），仍在跑就销毁会崩溃，
                        # 延长等待，绝不静默放行
                        w.wait(40000)
            sender = getattr(self, "_auto_notify_sender", None)
            if sender is not None:
                try:
                    sender.close(timeout=1.5)
                except Exception:
                    pass
            qw = getattr(self, "queue_win", None)
            if qw is not None:
                try:
                    qw._running = False
                    qw.close()
                except Exception:
                    pass
        finally:
            # 保存失败不能阻断退出，否则下次退出因 _shutting_down 直接 return
            try:
                self._flush_live_edits()
                self._save_cfg()
            except Exception:
                pass
            if self.tray is not None:
                self.tray.hide()
            QApplication.quit()

    def quit_app(self) -> None:
        self._shutdown()

    def _complete_cli_round(self) -> None:
        """一轮 CLI 检查/通知真正结束：先补跑排队轮次，再回执触发进程、按需退出。

        H12 之前：检查进行中收到转发 --check 会消费正在跑的旧一轮 _cli_override
        （自动推送被吞）并拿旧轮回执（触发进程以为新检查已完成）。现在统一在
        这里先检查是否有排队的 CLI 检查/通知：
          - _cli_queue 有项 → 补跑（触发进程等的正是这一轮），不回执不退；
          - _cli_notify_queue 为真 → 通知 worker 忙时排队的 --notify，等补发完；
          - 检查 worker 仍在跑 → 绝不提前回执（排队轮次还没出结果）。
        都清空后才回执触发进程；带 --quit-after 的照常最后退出。
        """
        # H12：补跑排队的 CLI 检查轮次（触发进程等的是这一轮的结果）
        if self._cli_queue and not (self.check_worker and self.check_worker.isRunning()):
            c = self._cli_queue.pop(0)
            self._cli_override = c
            QTimer.singleShot(0, lambda: self.start_check(silent=True))
            return
        # H12：通知 worker 忙时排队的 --notify，等当前通知发完再补发
        if self._cli_notify_queue and not (self.notify_worker and self.notify_worker.isRunning()):
            self._cli_notify_queue = False
            QTimer.singleShot(0, self._cli_send_notify)
            return
        # 排队的轮次还在跑：绝不提前回执
        if self.check_worker and self.check_worker.isRunning():
            return
        # 队列执行 CLI 顺序编排：还有下一步（run_queue / check）→ 先执行，不回执
        if self._cli_seq_active:
            self._advance_cli_sequence()
            return
        # 转发来的 --run-queue --quit-after：只关执行窗口，不退出常驻实例
        if getattr(self, "_cli_close_exec_on_done", False):
            self._cli_close_exec_on_done = False
            self._close_queue_window()
        code = int(getattr(self, "_cli_exit_code", 0) or 0)
        for sock, req_id in getattr(self, "_cli_waiters", []):
            try:
                sock.write(json.dumps(
                    {"done": True, "req_id": req_id, "code": code}, ensure_ascii=False
                ).encode("utf-8"))
                sock.flush()
                sock.waitForBytesWritten(500)
            except Exception:
                pass
        self._cli_waiters = []
        if getattr(self, "_cli_quit_after", False) and not self._quitting:
            self._cli_quit_after = False
            QTimer.singleShot(300, self.quit_app)
        elif getattr(self, "_cli_owner_exit", False) and not self._quitting:
            # 无常驻实例时 --run-queue 触发进程：跑完即退出（退出码经 main() 返回）
            self._cli_owner_exit = False
            QTimer.singleShot(300, self.quit_app)

    # ---------- 数据与检查 ----------
    def _attention_count(self) -> int:
        # 和首页同一口径：已排除 / 强制已完成的不计入；
        # 关注数含存疑，否则只有存疑时托盘仍显示「一切正常」
        susp_on = core.log_threshold_check_enabled(self.cfg)
        return sum(1 for i in self.games
                   if core.home_attention_visible(self.cfg, i)
                   and (i.has_error
                        or core.effective_failed(self.cfg, i)
                        or (i.suspicious and susp_on)))

    def _update_brand(self) -> None:
        import html as _html
        n_err = sum(1 for i in self.games
                    if core.home_attention_visible(self.cfg, i) and i.has_error)
        n_fail = sum(1 for i in self.games
                     if core.home_attention_visible(self.cfg, i)
                     and core.effective_failed(self.cfg, i))
        dirs = core.get_scan_dirs(self.cfg)
        if dirs:
            first = os.path.basename(os.path.normpath(dirs[0])) or dirs[0]
            scan = first + (f" 等 {len(dirs)} 个" if len(dirs) > 1 else "")
        else:
            scan = "未设置"
        # 目录名可能含 <>& 等字符，必须转义，否则会被当富文本格式渲染
        scan = _html.escape(scan)
        self.side_status.setText(
            f'<p style="margin:0;line-height:160%">监控目录 {scan}</p>'
            f'<p style="margin:4px 0 0 0;line-height:160%">游戏 {len(self.games)} 款'
            f"　异常 {n_err}　未完成 {n_fail}</p>")

    def _tray_check_now(self) -> None:
        """托盘「立即检查」是用户主动动作，窗口隐藏时也要给一点反馈。"""
        self.start_check(silent=False)
        if not self.isVisible() and self.tray is not None:
            self.tray.notify("正在检查", "正在检查游戏日常，完成后托盘角标会更新")

    def _apply_check_windows(self) -> None:
        """日常检查前按各程序刷新时间刷新「当天」窗口起点（v1.10.40）。

        检查引擎的 since_overrides 为空时全部按自然日 00:00；有刷新时间（非
        00:00）的程序按最近刷新点起算，避免刷新点之前的误报未完成。
        """
        try:
            self.engine.since_overrides = check_since_overrides(self.cfg)
        except Exception:
            self.engine.since_overrides = {}

    def start_check(self, silent: bool = False, post_check: bool = False) -> None:
        if self.check_worker and self.check_worker.isRunning():
            if post_check:
                # 队列结束后的自动检查发现已有检查在跑：稍后重试（由调用方重跑一轮新的）
                QTimer.singleShot(300, self._start_queue_post_check)
                return
            # H12：CLI 转发 --check 撞上正在运行的检查时，不消费旧轮、不吞自动推送。
            # 把这一轮参数和等待连接都挪进队列，等当前轮彻底结束（含通知）再补跑。
            # 手动 F5 / 定时器触发的 start_check 不排队（它们不等待回执，语义也是
            # 轮询式的，重入不会造成语义错误）。
            if getattr(self, "_cli_override", None) is not None:
                self._cli_queue.append(dict(self._cli_override))
                self._cli_override = None
            return
        # 手动 / 启动首检 / 自动调度共用这一个入口：都算「最近一次检查」，
        # 避免刚手动查完调度器又立刻补一轮；队列结束后的内部检查不算，
        # 不应推迟原本的定时检查。
        if not post_check:
            self._sched_last_run = time.time()
        self._silent_check = silent
        self._check_post = bool(post_check)
        try:
            # 检查前先清旧日志（v1.10.48）：总开关 + 程序条目勾选才生效
            self._cleanup_old_logs_before("检查")
            # 检查前先同步扫描目录：新装的自动化程序自动进清单（只新增，不删除）
            self._sync_programs(notify=not silent)
            self.engine.cancel.clear()
            games = self.engine.collect()
            self.games = games
            self.page_home.set_items(games)
            self.page_games.set_items(games)
            self.page_home.set_scan_state(True, 0, len(games), "正在扫描日志…")
            if self.tray is not None:
                self.tray.set_busy(True, "正在检查日常…")
            self._update_brand()
        except Exception as e:
            # 启动阶段的同步操作失败（collect / 页面构建）时，worker 根本没起来，
            # _on_check_finished 不会执行 —— 不在这里复位，托盘会一直卡「正在检查」。
            if self.tray is not None:
                self.tray.set_busy(False)
            self.page_home.set_scan_state(False)
            if post_check:
                # 队列结束后的内部检查启动失败：不阻塞队列收尾，按「检查失败」继续
                self._check_post = False
                self._queue_post_check_done({"fatal": str(e)})
                return
            self.toast.show_text(f"检查启动失败：{e}", ok=False)
            self._complete_cli_round()
            return

        self._apply_check_windows()
        self.check_worker = CheckWorker(self.engine, games)
        self.check_worker.item_ready.connect(self._on_item_checked)
        self.check_worker.progress.connect(self._on_check_progress)
        self.check_worker.finished_all.connect(self._on_check_finished)
        self.check_worker.start()

    def _annotate(self, items) -> None:
        """把「考虑手动覆盖后的未完成」写进条目，行的徽章与边框都用它。

        以前行只判断 it.daily，手动标完成后总览/托盘已算完成，游戏列表却还挂着
        红色「未完成」，两个页面互相矛盾。"""
        for it in items:
            it.eff_failed = core.effective_failed(self.cfg, it)

    def _on_item_checked(self, item) -> None:
        self._annotate([item])
        self.page_home.update_item(item)
        self.page_games.update_item(item)
        if hasattr(self, "page_programs"):
            self.page_programs.refresh_program_records()

    def _on_check_progress(self, done: int, total: int, name: str) -> None:
        self.page_home.set_scan_state(True, done, total, name)

    def _on_check_finished(self, result: dict) -> None:
        post = bool(getattr(self, "_check_post", False))
        if post:
            self._check_post = False
        self.page_home.set_scan_state(False)
        if result.get("cancelled"):
            if self.tray is not None:
                self.tray.set_busy(False)
            if post:
                self._queue_post_check_done(result)
                return
            if getattr(self, "_cli_notify_after_check", False):
                self._cli_notify_after_check = False
            self.toast.show_text("检查已停止")
            self._complete_cli_round()
            return
        if result.get("fatal"):
            if self.tray is not None:
                self.tray.set_busy(False)
            if post:
                self._queue_post_check_done(result)
                return
            if getattr(self, "_cli_notify_after_check", False):
                self._cli_notify_after_check = False
            self.toast.show_text(f"检查出错：{result['fatal']}", ok=False)
            self._complete_cli_round()
            return

        self.last_result = result
        # 历史结果落盘（v1.10.5）：只追加展示用记录，不改本轮实时判定与刷新
        history.record(result, result.get("elapsed", 0))
        self.page_home.set_history()
        self.page_programs.refresh_program_records()
        # 「程序不存在时自动移除」：引擎只判定该不该删，真正改配置放在主线程做，
        # 顺便把列表重建一次（被移除的行必须立刻消失，否则用户看到的还是旧清单）。
        pruned = [n for n in (result.get("pruned") or []) if n]
        skipped = dict(result.get("skipped_missing") or {})
        if pruned:
            dropped = set(pruned)
            for name in pruned:
                core.remove_game(self.cfg, name)
            core.save_config(self.cfg)
            self.games = [g for g in self.games if g.name not in dropped]
            self.page_home.set_items(self.games)
            self.page_games.set_items(self.games)
            if hasattr(self, "page_methods"):
                self.page_methods.games.refresh(self.cfg)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        # 无错天数 / 存疑 / 异常标记是在全部 item_ready 之后才写回条目的，
        # 扫描途中刷的行拿到的还是旧值 → 这里必须整表重刷一遍，否则游戏列表页
        # 会显示上一轮的无错天数和徽章，直到用户右键改了某项才恢复。
        self._annotate(self.games)
        for it in self.games:
            row = self.page_games.list.rows.get(it.key)
            if row is not None:
                row.set_item(it)
        self.page_games.refresh_order()      # 结果都回来了，按当前排序方式落定
        # 程序目录在 / 不在会变（装了新程序、删了程序、盘没挂上）：变了才重建
        # 程序检查规则页，否则每轮检查都重建会丢掉页面滚动位置。
        now_missing = {g.name for g in core.all_games(self.cfg)
                       if core.program_missing(g.folder)}
        if now_missing != getattr(self, "_missing_snapshot", None):
            self._missing_snapshot = now_missing
            if hasattr(self, "page_methods"):
                self.page_methods.games.refresh(self.cfg)
        self.page_home.last_check_time = time.strftime("%H:%M:%S")
        self.page_home.refresh_stats()
        n_att = self._attention_count()
        if self.tray is not None:
            self.tray.set_busy(False)
            self.tray.set_tooltip(stamp, n_att)
        self._update_brand()

        n_fail = len(result["failed"])
        n_err = len(result["folder_errors"])
        n_susp = len(result["suspicious"])
        cli = dict(getattr(self, "_cli_override", None) or self._cli)
        self._cli_override = None
        # 启动参数里的 --check / --notify 只对启动那一轮有效。常驻实例如果就是
        # 用 --check 起的，不清掉的话之后每次定时/手动检查都会被当成命令行模式，
        # 自动推送被跳过、也没有「检查完成」提示。
        for _k in ("check", "notify"):
            self._cli.pop(_k, None)
        cancelled = bool(result.get("cancelled"))
        cli_mode = bool(cli.get("check") or cli.get("notify"))
        mode = core.auto_notify_mode(self.cfg)
        auto = mode != "off"
        chans = core.get_notify_channels(self.cfg)
        # 每天首次 / 每次检查都发送 / 不发送，由 background.auto_notify_mode 决定；
        # 「每次检查都发送」忽略今日已推，手动「发送通知」始终可用。
        already = core.notified_today(self.cfg)

        # 判定集中在 core.plan_notify，便于单独测各种组合。
        should_notify, source = core.plan_notify(
            cli_mode=cli_mode, cli_notify=bool(cli.get("notify")), auto=auto,
            cancelled=cancelled, channels=chans, already_today=already,
            auto_mode=mode)
        if post:
            # 队列结束后的内部日志检查：通知统一由 _finalize_queue_session 按
            # 「结束后发送通知（日常检查）」与日常通知档位判断，避免重复发送
            should_notify = False
            self._queue_post_check_ok = not (cancelled or bool(result.get("fatal")))
        if getattr(self, "_cli_notify_after_check", False):
            # CLI --send-notify 正在等这轮检查：由后面统一发送一次（避免再自动推一遍）
            should_notify = False

        if not cli_mode and not self._silent_check:
            msg = "检查完成"
            if n_err or n_fail:
                msg += f"：异常 {n_err}、未完成 {n_fail}"
                if getattr(self.engine, "missing_root_reason", ""):
                    msg += "（未发现程序根目录）"
            if n_susp:
                msg += f"、存疑 {n_susp}"
            # 已自动移除的静默（不提示、不通知）；只报没被移除的：关着开关是
            # 程序不存在提醒，开着却被留下是护栏拦下，两种场景别混成一句「跳过」。
            if skipped:
                if core.prune_missing_program(self.cfg):
                    msg += f"　·　{len(skipped)} 款程序不存在（本轮未移除）"
                else:
                    msg += f"　·　{len(skipped)} 款程序不存在（已通知）"
            if should_notify:
                tail = "　·　正在自动推送通知"
            elif cancelled:
                tail = ""
            elif not chans:
                tail = "　·　通知方式未开启"
            elif auto and already:
                tail = "　·　今日已推送过，需要再发请点「发送通知」"
            elif not auto:
                tail = "　·　自动推送已关闭，可点「发送通知」"
            else:
                tail = ("　·　可点「发送通知」推送" if n_att or n_susp else "：一切正常")
            self.toast.show_text(msg + tail, ok=not (n_err or n_fail))

        if should_notify:
            self._notify_source = source
            self._notify_win_sent = False
            if "windows" in chans:
                summary = self.engine.build_all_messages(result)[3][1]
                self._notify_win_sent = self._notify("日常检查", summary)
            if "dingtalk" in chans:
                self._send_notify_worker(source)
            elif self._notify_win_sent:
                # 只开系统通知：没有 worker 回调来记状态，这里直接记
                core.mark_notified(self.cfg, source, 1)
        self._refresh_notify_ui()

        if getattr(self, "_cli_notify_after_check", False):
            self._cli_notify_after_check = False
            QTimer.singleShot(0, self._send_notify_no_preview)
            if not post:
                return

        if post:
            # 队列结束后的内部检查：把结果交给自动重跑判定，不走 CLI 收尾
            self._queue_post_check_done(result)
            return

        # 触发进程在等回执：不能在 --quit-after 时才回。带 --check 单发（没有
        # --quit-after）的转发进程以前等不到任何回执，会卡到 3600 秒超时。
        # 发了通知就等 worker 结束再回执（worker 完成后自己会调 _complete_cli_round）。
        if not (self.notify_worker and self.notify_worker.isRunning()) and (
                self._cli_waiters or getattr(self, "_cli_quit_after", False)
                or self._cli_seq_active):
            self._complete_cli_round()

    def cancel_tasks(self) -> None:
        self.engine.cancel.set()
        self.toast.show_text("已请求停止，等待当前任务结束…")

    # ---------- 通知 ----------
    def send_notify(self, source: str = "manual") -> None:
        """手动发送：按设置里开启的通知方式推送（可多选）。

        source 用于记录「今天这条是谁发的」：手工点是 manual，命令行 --notify
        转发过来是 cli。两者都计入「今天已推送」，当天定时检查不再自动重发。
        """
        chans = core.get_notify_channels(self.cfg)
        if not chans:
            self.toast.show_text("通知已在设置里关闭", ok=False)
            return
        if self.notify_worker and self.notify_worker.isRunning():
            self.toast.show_text("通知正在发送中", ok=False)
            return
        if not self.last_result:
            self.toast.show_text("还没有检查结果，先「开始检查」", ok=False)
            return
        self._notify_source = source
        self._notify_win_sent = False
        # 只构建一次：预览、钉钉、系统通知都用同一份内容。以前预览用的是
        # 点按钮那一刻的 last_result，真正发送时又重建一次，若这期间后台
        # 检查完成，用户看到的预览和实际发出去的内容会对不上。
        messages = None
        win_body = ""
        if "dingtalk" in chans or "windows" in chans:
            messages = self.engine.build_all_messages(self.last_result)
            win_body = messages[3][1] if len(messages) > 3 else ""
        if "dingtalk" in chans and os.environ.get("DC_NO_PREVIEW") != "1":
            dlg = NotifyPreviewDialog(self, messages)
            if not dlg.exec():
                return          # 预览里取消：一条都不发（包括 Windows 通知）
        # 预览是模态的，期间后台检查可能已经自动推了一轮。这时再起 worker
        # 会被内部的 isRunning 挡住、静默什么都不发 —— 必须明确告诉用户。
        if "dingtalk" in chans and self.notify_worker and self.notify_worker.isRunning():
            self.toast.show_text("通知正在发送中（由检查触发），稍后再试", ok=False)
            return
        if "windows" in chans and win_body:
            self._notify_win_sent = self._notify("日常检查", win_body)
        if "dingtalk" in chans:
            self._send_notify_worker(source, messages)
        elif self._notify_win_sent:
            core.mark_notified(self.cfg, source, 1)
            self._refresh_notify_ui()
            self.toast.show_text("已发送 Windows 系统通知")

    def _refresh_notify_ui(self) -> None:
        """推送状态（今天推没推、几点推的）变了：通知首页与设置页同步刷新。"""
        for page, meth in (("page_home", "refresh_push_state"),
                           ("page_settings", "refresh_notify_state")):
            obj = getattr(self, page, None)
            fn = getattr(obj, meth, None)
            if fn is not None:
                try:
                    fn()
                except Exception:
                    pass
        self._daily_log_cleanup_tick()

    def _daily_log_cleanup_tick(self) -> None:
        """每日自动清理（v1.10.58）：总开关开启时每天 0 点后第一次心跳执行一次。

        挂在每分钟心跳上（与跨天刷新同一触发源）；结果落盘 config，
        删除了文件才写自动化日志并刷新运行日志页。异常全部吞掉。
        """
        try:
            r = automation.maybe_daily_log_cleanup(self.cfg)
        except Exception:
            return
        if not r:
            return
        try:
            core.save_config(self.cfg)
        except Exception:
            pass
        if r.get("count"):
            names = "、".join(os.path.basename(d.rstrip("\\/")) for d in r["dirs"]) or "-"
            automation.log.write("每日自动清理：删除 %d 个旧文件（%s）"
                                 % (r["count"], names))
            for err in r["errors"][:3]:
                automation.log.write("每日自动清理失败：%s" % err, "WARN")
            if hasattr(self, "page_logs"):
                try:
                    self.page_logs.reload_files()
                except Exception:
                    pass

    def _send_notify_no_preview(self) -> None:
        """命令行 --send-notify：不弹预览对话框，其余同手动发送。"""
        old = os.environ.get("DC_NO_PREVIEW")
        os.environ["DC_NO_PREVIEW"] = "1"
        try:
            self.send_notify(source="cli")
        finally:
            if old is None:
                os.environ.pop("DC_NO_PREVIEW", None)
            else:
                os.environ["DC_NO_PREVIEW"] = old
        if not (self.notify_worker and self.notify_worker.isRunning()):
            self._complete_cli_round()

    def _cli_send_notify_now(self) -> None:
        """CLI --send-notify：有最近结果直接发；无结果时先静默检查一轮再发（v1.10.30）。"""
        if not self.last_result:
            self._cli_notify_after_check = True
            cw = getattr(self, "check_worker", None)
            if cw is not None and cw.isRunning():
                return          # 等当前这轮检查结束，由 _on_check_finished 继续发送
            self.start_check(silent=True)
            return
        self._send_notify_no_preview()

    def _cli_send_notify(self) -> None:
        """CLI 转发过来的纯 --notify：没结果/没渠道也要回执，别让触发进程干等。"""
        if self.notify_worker and self.notify_worker.isRunning():
            # H12：通知 worker 忙时排队的 --notify 不消费旧轮结果，也不提前回执；
            # 等当前通知发完由 _complete_cli_round 触发补发。
            self._cli_notify_queue = True
            return
        self.send_notify(source="cli")
        if not (self.notify_worker and self.notify_worker.isRunning()):
            self._complete_cli_round()

    def _send_notify_worker(self, source: str = "manual", messages=None) -> None:
        if not self.last_result:
            return
        if self.notify_worker and self.notify_worker.isRunning():
            return
        # messages 由调用方传入时（手动发送）就用那一份，保证「预览所见即所发」；
        # 检查后自动推送没有预览，这里按最新结果现构建。
        if messages is None:
            messages = self.engine.build_all_messages(self.last_result)
        if self.tray is not None:
            self.tray.set_busy(True, "正在发送通知…")
        self.notify_worker = NotifyWorker(self.engine, messages)
        # 来源与「系统通知是否已弹」挂在 worker 上，而不是窗口全局：
        # 手动发送与检查后自动发送若前后脚发生，读全局变量会把来源记错
        self.notify_worker.source = source
        self.notify_worker.win_sent = bool(getattr(self, "_notify_win_sent", False))
        self.notify_worker.step.connect(
            lambda t: self.toast.show_text(f"正在发送：{t}"))
        self.notify_worker.done.connect(self._on_notify_done)
        self.notify_worker.start()

    def _on_notify_done(self, ok: int, total: int) -> None:
        if self.tray is not None:
            self.tray.set_busy(False)
        good = ok == total
        # 有任意一条发成功（或系统通知已经弹出），就算今天推送过了：
        # 全失败则不记，后续检查还能自动重试，不至于整天一条都发不出去。
        # 取「发出这个信号的 worker」而不是 self.notify_worker：前者才是真正
        # 发完的那一个，否则两个 worker 前后脚完成时来源会被记到后者头上。
        w = self.sender()
        if not isinstance(w, NotifyWorker):
            w = self.notify_worker
        source = getattr(w, "source", None) or getattr(self, "_notify_source", "manual")
        n_win = 1 if getattr(w, "win_sent", getattr(self, "_notify_win_sent", False)) else 0
        if ok > 0 or n_win:
            core.mark_notified(self.cfg, source, ok + n_win)
            self._refresh_notify_ui()
        self.toast.show_text(f"钉钉通知发送完成：{ok}/{total}" + ("" if good else "（部分失败，检查配置）"),
                             ok=good)
        # 只在用户开启了系统通知时补充一条结果回执，别绕过「只留钉钉」的设置
        if "windows" in core.get_notify_channels(self.cfg):
            self._notify("日常检查通知已发送",
                         f"{ok}/{total} 条发送成功" + ("" if good else "，部分失败请检查钉钉配置"))
        # 通知真正发完才回执/退出（转发的触发进程在等这个回执）
        self._complete_cli_round()

    def _test_ding(self, target: str = "daily") -> None:
        w = getattr(self, "_ding_test_worker", None)
        if w is not None and w.isRunning():
            self.toast.show_text("测试消息正在发送中", ok=False)
            return
        if hasattr(self, "page_settings"):
            self.page_settings.set_test_result(None, "正在发送测试消息…")
        cfg = self.cfg
        msg = "日常检查器测试消息：如果你看到这条，说明通知配置是通的。"
        if target == "auto":
            webhook, secret, _ = automation.notify_dingtalk_creds(self.cfg)
            cfg = dict(self.cfg)
            cfg["dingtalk"] = dict(self.cfg.get("dingtalk") or {},
                                   webhook=webhook, secret=secret)
            msg = "日常检查器测试消息（自动化机器人）：如果你看到这条，说明自动化通知配置是通的。"
        w = TestDingWorker(core.Engine.send_dingtalk, cfg, msg)
        w.done.connect(self._on_ding_test_done)
        self._ding_test_worker = w
        w.start()

    def _on_ding_test_done(self, ok: bool, info: str) -> None:
        if hasattr(self, "page_settings"):
            self.page_settings.set_test_result(ok, info)
        self.toast.show_text("测试消息已发送" if ok else f"发送失败：{info}", ok=ok)

    def edit_templates(self) -> None:
        """设置页「编辑推送信息」：二级窗口改 8 条通知正文模板（含预览）。"""
        dlg = NotifyTemplateDialog(self, self.cfg)
        if not dlg.exec():
            return
        notify_templates.save_all(self.cfg, dlg.values())
        self._save_cfg()
        self.toast.show_text("推送信息模板已保存")

    # ---------- 其它交互 ----------
    def open_game_folder(self, key: str) -> None:
        """打开这款游戏用的自动化程序根目录。"""
        it = next((i for i in self.games if i.key == key), None)
        if it:
            core.open_in_explorer(it.program_dir or os.path.normpath(it.folder))

    def open_game_debug(self, key: str) -> None:
        it = next((i for i in self.games if i.key == key), None)
        if not it or not it.debug_dir:
            return
        if not os.path.isdir(it.debug_dir):
            # 不再凭空创建目录：路径配错时应该明确提示，而不是造一个空文件夹掩盖问题
            self.toast.show_text(f"目录不存在：{it.debug_dir}", ok=False)
            return
        core.open_in_explorer(it.debug_dir)

    def open_game_log(self, key: str) -> None:
        """打开自动化程序目录下实际在用的那个日志文件夹。

        folder 现在是程序根目录，日志在其下的 logs / log / debug / .log 里；
        旧配置直接填到日志子目录时，program_dir 会自动退一层，结果一样。
        """
        it = next((i for i in self.games if i.key == key), None)
        if not it:
            return
        root = it.program_dir or os.path.normpath(it.folder)
        target = ""
        for name in core.get_log_folders(self.cfg):
            p = os.path.join(root, name)
            if os.path.isdir(p):
                target = p
                break
        if not target:
            target = it.folder
        if not os.path.isdir(target):
            self.toast.show_text(f"自动化程序日志文件夹不存在：{target}", ok=False)
            return
        core.open_in_explorer(target)

    # ---------- 排序 / 手动顺序 ----------
    def on_sort_changed(self, regular: str, special: str) -> None:
        ck = self.cfg.setdefault("check", {})
        ck["sort_mode"] = regular
        ck["sort_special"] = special
        self._save_cfg()
        if special == "manual":
            self.toast.show_text("手动拖拽模式：按住游戏行拖动即可调整顺序")

    def on_order_changed(self, names: list) -> None:
        self.cfg.setdefault("check", {})["manual_order"] = names
        self._save_cfg()

    def edit_threshold(self, key: str) -> None:
        it = next((i for i in self.games if i.key == key), None)
        if not it:
            return
        dlg = ThresholdDialog(self, it.name, it.threshold_mb)
        if not dlg.exec():
            return
        self.set_game_threshold(it.name, dlg.value(), toast=True)

    def set_game_threshold(self, name: str, mb: int, toast: bool = False) -> None:
        """改一款游戏的日志阈值；等于默认值就删掉覆盖，回到跟随默认。"""
        it = next((i for i in self.games if i.name == name), None)
        ck = self.cfg.setdefault("check", {})
        default = core.as_int(ck.get("threshold_mb"), core.DEFAULT_LOG_THRESHOLD_MB)
        mb = int(mb)
        core.set_threshold_mb(self.cfg, name, mb)
        self._save_cfg()
        if it is not None:
            it.threshold_mb = mb
            on = core.log_threshold_check_enabled(self.cfg) \
                and core.threshold_check_enabled(self.cfg, name)
            it.suspicious = bool(on and it.is_maawork and it.log_size > mb * 1024 * 1024
                                 and it.daily != "failed" and not it.has_error
                                 and not it.excluded)
            if self.last_result:
                # 只增删当前这一款：以前 on=False 时整个置空，
                # 会把其它游戏的存疑一起删掉，后续通知里就少了它们
                susp = dict(self.last_result["suspicious"])
                susp.pop(name, None)
                if it.suspicious:
                    susp[name] = it.log_size
                self.last_result["suspicious"] = susp
            self._refresh_game_row(it)
            self.page_home.refresh_stats()
        if hasattr(self, "page_methods"):
            self.page_methods._refresh_folder_map()
        if toast:
            tail = "（= 默认值，恢复跟随默认）" if mb == default else ""
            self.toast.show_text(f"「{name}」日志阈值已设为 {mb}MB{tail}")
            # 游戏列表右键改的阈值，让程序检查规则页的步进器立刻同步
            self.page_methods.games.refresh(self.cfg)

    def set_game_threshold_enabled(self, name: str, on: bool) -> None:
        """程序检查规则页的分项阈值子开关。"""
        core.set_threshold_enabled(self.cfg, name, on)
        it = next((i for i in self.games if i.name == name), None)
        if it is not None:
            on_all = core.log_threshold_check_enabled(self.cfg)
            en = on and on_all
            it.suspicious = bool(en and it.is_maawork
                                 and it.log_size > it.threshold_mb * 1024 * 1024
                                 and it.daily != "failed" and not it.has_error
                                 and not it.excluded)
            if self.last_result:
                susp = dict(self.last_result["suspicious"])
                susp.pop(name, None)
                if it.suspicious:
                    susp[name] = it.log_size
                self.last_result["suspicious"] = susp
            self._refresh_game_row(it)
            self.page_home.refresh_stats()
        self._save_cfg()
        self.toast.show_text(
            f"「{name}」日志阈值检查已{'开启' if on else '关闭'}"
            + ("" if on else "（不参与存疑判定）"))

    def set_default_rule(self, rid: str) -> None:
        """规则库设为/取消默认规则；未显式绑定规则的游戏都改用默认规则。"""
        was = core.get_default_rule(self.cfg)
        core.set_default_rule(self.cfg, rid)
        self._save_cfg()
        now = core.get_default_rule(self.cfg)
        self.page_methods.rules.refresh(self.cfg)
        self.page_methods.games.refresh(self.cfg)
        if now:
            rname = next((r["name"] for r in core.get_rules(self.cfg)
                          if r["id"] == now), now)
            self.toast.show_text(f"已把「{rname}」设为默认规则，未设定规则的游戏都改用它")
        elif was:
            self.toast.show_text("已取消默认规则，未设定的游戏回到原来的判断方式")

    # ---------- 判定规则库 ----------
    def edit_method(self, key: str) -> None:
        """右键「设置判断方式」：给这款游戏换一条规则。"""
        it = next((i for i in self.games if i.key == key), None)
        if not it:
            return
        dlg = GameRuleDialog(self, it.name, core.get_rules(self.cfg),
                             core.rule_id_for(self.cfg, it.name)
                             if core.is_game_bound(self.cfg, it.name) else "")
        if dlg.exec():
            self.set_game_rule(it.name, dlg.value())

    def new_rule(self) -> None:
        dlg = RuleDialog(self)
        if not dlg.exec():
            return
        r = core.save_rule(self.cfg, dlg.value())
        self._save_cfg()
        self._after_rule_change()
        self.toast.show_text(f"已新建规则「{r['name']}」，可在游戏下拉里引用")

    def edit_rule(self, rule_id: str) -> None:
        r = core.get_rule(self.cfg, rule_id)
        if not r:
            return
        dlg = RuleDialog(self, r)
        if not dlg.exec():
            return
        saved = core.save_rule(self.cfg, dlg.value())
        self._save_cfg()
        n = len(core.rule_usage(self.cfg, saved["id"]))
        self._after_rule_change(rescan=True)
        self.toast.show_text(f"规则「{saved['name']}」已保存，{n} 款游戏按新规则重新检查")

    def duplicate_rule(self, rule_id: str) -> None:
        r = core.get_rule(self.cfg, rule_id)
        if not r:
            return
        new = dict(r)
        new["id"] = ""
        new["name"] = r["name"] + "（副本）"
        saved = core.save_rule(self.cfg, new)
        self._save_cfg()
        self._after_rule_change()
        self.toast.show_text(f"已复制为「{saved['name']}」，改好后给游戏换上")

    def delete_rule(self, rule_id: str) -> None:
        r = core.get_rule(self.cfg, rule_id)
        if not r:
            return
        users = core.rule_usage(self.cfg, rule_id)
        if users:
            self.toast.show_text(
                f"「{r['name']}」还有 {len(users)} 款游戏在用，先在下面改绑再删", ok=False)
            return
        if not core.delete_rule(self.cfg, rule_id):
            self.toast.show_text("删除失败：规则不存在", ok=False)
            return
        self._save_cfg()
        self._after_rule_change()
        self.toast.show_text(f"已删除规则「{r['name']}」")

    def set_game_rule(self, name: str, rule_id: str) -> None:
        """某款游戏换规则：保存后只重扫这一款。"""
        core.set_game_rule(self.cfg, name, rule_id)
        self._save_cfg()
        it = next((i for i in self.games if i.name == name), None)
        if it:
            self._sync_item_rule(it)
            self._rescan_one(it)
        if hasattr(self, "page_methods"):
            self.page_methods.refresh(self.cfg)
        self.toast.show_text(f"「{name}」改用规则「{core.rule_name_of(self.cfg, name)}」")

    def add_game(self) -> None:
        names = [g.name for g in core.all_games(self.cfg)]
        dlg = AddGameDialog(self, core.get_rules(self.cfg), names)
        if not dlg.exec():
            return
        v = dlg.value()
        if not core.add_game(self.cfg, v["name"], v["folder"], v["ext"],
                             v["success_message"], v["rule_id"]):
            self.toast.show_text("添加失败：游戏名或自动化程序目录为空", ok=False)
            return
        if v.get("add_to_programs"):
            self._upsert_prog_from_game(v["name"], v["folder"])
        self._save_cfg()
        self._reload_games()
        self.toast.show_text(f"已添加「{v['name']}」并按所选规则检查了一次")

    def remove_game(self, name: str) -> None:
        if not core.remove_game(self.cfg, name):
            self.toast.show_text(f"清单里找不到「{name}」", ok=False)
            return
        self._save_cfg()
        self._reload_games()
        self.toast.show_text(f"已移除「{name}」，可在程序检查规则页点「恢复已移除」加回来")

    def restore_removed(self) -> None:
        """恢复程序检查规则页移除过的程序（含内置）。"""
        n = core.restore_all_games(self.cfg)
        if not n:
            return
        self._save_cfg()
        self._reload_games()
        self.toast.show_text(f"已恢复 {n} 款程序")

    def edit_game(self, name: str) -> None:
        """已有游戏行的「编辑」：改它的自动化程序目录 / 完成提示 / 引用规则。"""
        g = core.game_config(name, self.cfg)
        rid = (core.rule_id_for(self.cfg, name)
               if core.is_game_bound(self.cfg, name) else "")
        editing = {
            "name": name,
            "folder": g.folder if g else "",
            "ext": (g.extension or "") if g else "",
            "success_message": (g.success_message or "") if g else "",
            "rule_id": rid,
        }
        dlg = AddGameDialog(self, core.get_rules(self.cfg),
                            [x.name for x in core.all_games(self.cfg)],
                            editing=editing)
        if not dlg.exec():
            return
        v = dlg.value()
        if v["name"] != name:
            # 改名：迁移所有按名字索引的配置，而不是再 add 一条新的
            if not core.rename_game(self.cfg, name, v["name"]):
                self.toast.show_text("内置游戏不能改名（可以新建一款自定义游戏）", ok=False)
                return
            name = v["name"]
        if not core.add_game(self.cfg, v["name"], v["folder"], v["ext"],
                             v["success_message"], v["rule_id"]):
            self.toast.show_text("保存失败：游戏名或自动化程序目录为空", ok=False)
            return
        if not v["rule_id"]:
            # 编辑时选「暂不绑定」= 清掉旧绑定，回到未设定（跟随默认规则）
            core.set_game_rule(self.cfg, v["name"], "")
        # 程序库联动：勾选=保证在库（改名时同步迁移），取消勾选=从库中移除同名条目
        prog_names = {p["name"] for p in automation.get_programs(self.cfg)}
        if v.get("add_to_programs"):
            self._upsert_prog_from_game(v["name"], v["folder"])
            if name != v["name"] and name in prog_names:
                automation.delete_program(self.cfg, name)
        elif v["name"] in prog_names:
            automation.delete_program(self.cfg, v["name"])
        self._save_cfg()
        self._reload_games()
        self.toast.show_text(f"已更新「{v['name']}」并按所选规则检查了一次")

    def _upsert_prog_from_game(self, name: str, folder: str) -> None:
        """把游戏写进自动化程序库：主 exe 自动探测，探测不到就先存目录。"""
        exe = automation.probe_main_exe(folder) if folder else ""
        path = exe or (folder or "")
        args = automation.detect_args_for(path)
        progs = {p["name"]: p for p in automation.get_programs(self.cfg)}
        old = progs.get(name)
        # 保留已有的 game_process 标记（用户手动填过的不覆盖）
        gp = (old or {}).get("game_process", "")
        automation.upsert_program(self.cfg, name, path,
                                  args, automation.type_of_path(path),
                                  (old or {}).get("interpreter", ""), gp,
                                  bool((old or {}).get("log_cleanup")),
                                  priority=(old or {}).get("priority", "medium"))
        if hasattr(self, "page_programs"):
            self.page_programs.reload()

    def _sync_item_rule(self, it) -> None:
        """规则变了：把条目上的关键字 / 扩展名 / 规则说明同步过来。"""
        g = core.game_config(it.name, self.cfg)
        r = core.rule_of(self.cfg, it.name)
        it.target = core.rule_keyword(r, g)
        it.extension = core.rule_ext(r, g)
        it.rule = core.describe_rule(it.target, it.folder, it.extension,
                                     r.get("methods") or [core.DEFAULT_METHOD],
                                     r.get("file_target", ""), True)

    def _after_rule_change(self, rescan: bool = False) -> None:
        """规则库变动后刷新页面；rescan=True 时把引用它的游戏全部重扫。"""
        if rescan:
            self._apply_check_windows()
            for it in self.games:
                self._sync_item_rule(it)
                if not it.excluded:
                    self.engine.scan_item(it)
                self._refresh_game_row(it)
            self.page_home.refresh_stats()
            self._update_brand()
        if hasattr(self, "page_methods"):
            self.page_methods.refresh(self.cfg)

    def _sync_programs(self, notify: bool = False) -> list:
        """把扫描目录里新出现的自动化程序自动加进清单（只新增，不删除）。

        每次检查前跑一遍，「扫描目录」保存后也跑一遍；名字按文件夹关键词映射，
        映射不到就用文件夹名，规则跟随默认规则。用户明确移除过的程序
        （check.removed_games）不会被动加回来 —— 那是删除意图。
        """
        try:
            added = core.sync_discovered_programs(self.cfg)
        except Exception:
            added = []
        if not added:
            return []
        self._save_cfg()
        self._reload_games()
        if notify:
            head = "、".join(added[:4]) + ("…" if len(added) > 4 else "")
            self.toast.show_text(f"扫描目录里新增 {len(added)} 款程序：{head}")
        return added

    def _reload_games(self) -> None:
        """游戏清单增删后重建条目：老游戏保留已有结果，新游戏立刻查一次。"""
        self._apply_check_windows()
        fresh = {g.name: g for g in self.engine.collect()}
        old = {g.name: g for g in getattr(self, "games", [])}
        games = []
        for name, it in fresh.items():
            prev = old.get(name)
            if prev is not None:
                prev.folder = it.folder
                prev.success_message = it.success_message
                prev.program_dir = it.program_dir
                prev.program_exists = it.program_exists
                prev.is_maawork = it.is_maawork
                prev.excluded = it.excluded
                self._sync_item_rule(prev)
                games.append(prev)
            else:
                self._sync_item_rule(it)
                games.append(it)
        self.games = games
        self.page_home.set_items(games)
        self.page_games.set_items(games)
        for it in games:
            if it.name not in old and not it.excluded:
                self.engine.scan_item(it)
                self._refresh_game_row(it)
        self.page_home.refresh_stats()
        self._update_brand()
        if hasattr(self, "page_programs"):
            self.page_programs.refresh_program_records()
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_check()
        if hasattr(self, "page_methods"):
            self.page_methods.refresh(self.cfg)
        self.page_programs.reload()

    def _rescan_one(self, it) -> None:
        if not it.excluded:
            self._apply_check_windows()
            self.engine.scan_item(it)
            self._refresh_game_row(it)
            self.page_home.refresh_stats()
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_check()

    def toggle_exclude(self, key: str) -> None:
        it = next((i for i in self.games if i.key == key), None)
        if not it:
            return
        excluded = core.get_excluded(self.cfg)
        if it.excluded or it.name in excluded:
            excluded = [x for x in excluded if x != it.name]
            it.excluded = False
            it.detail = ""
            self.toast.show_text(f"「{it.name}」已恢复检查")
        else:
            excluded.append(it.name)
            it.excluded = True
            it.detail = "已排除，不参与检查"
            self.toast.show_text(f"「{it.name}」已排除，不再参与检查")
        self.cfg.setdefault("check", {})["excluded"] = excluded
        self._save_cfg()
        self._refresh_game_row(it)
        self.page_home.refresh_stats()
        self._update_brand()
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_check()

    def toggle_game_onerror(self, key: str, on: bool) -> None:
        """游戏行的小开关：只改这款游戏的 onerror 检查，不影响总开关。"""
        it = next((i for i in self.games if i.key == key), None)
        if not it:
            return
        core.set_game_error_check(self.cfg, it.name, bool(on))
        self._save_cfg()
        # 只即时刷新异常徽章；无错天数属于「一轮检查」的统计，下一轮按新开关自然生效
        it.error_flags.clear()
        if on and core.error_check_enabled(self.cfg) and core.get_target_folders(self.cfg):
            self.engine.scan_errors([it])
        self._refresh_game_row(it)
        self.page_home.refresh_stats()
        self.toast.show_text(
            f"「{it.name}」onerror 检查已{'开启' if on else '关闭'}"
            + ("" if core.error_check_enabled(self.cfg) else "（总开关当前为关）"))

    def toggle_onerror_all(self, on: bool) -> None:
        """游戏列表顶部总开关：一行改动，所有游戏的 onerror 检查一起开关。"""
        self.cfg.setdefault("check", {})["error_check"] = bool(on)
        self._save_cfg()
        for it in self.games:
            it.error_flags.clear()       # 先全部清掉，再按新开关重扫
            self._refresh_game_row(it)
        if on and core.get_target_folders(self.cfg):
            self.engine.scan_errors(self.games)   # 会重新给每行的 it.error_flags 挂上
            for it in self.games:
                self._refresh_game_row(it)
        self.page_home.refresh_stats()
        self.toast.show_text("onerror 总开关已" + ("开启" if on else "关闭"))

    def manage_excludes(self) -> None:
        """设置页「排除的游戏 · 管理」：勾选名单批量调整。"""
        names = [g.name for g in core.all_games(self.cfg)]
        dlg = ExcludeDialog(self, names, core.get_excluded(self.cfg))
        if not dlg.exec():
            return
        new = dlg.values()
        self.cfg.setdefault("check", {})["excluded"] = new
        self._save_cfg()
        for it in self.games:
            it.excluded = it.name in new
            it.detail = "已排除，不参与检查" if it.excluded else it.detail
            self._refresh_game_row(it)
        self.page_home.refresh_stats()
        self._update_brand()
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_check()
        self.toast.show_text(f"排除名单已更新（{len(new)} 款）")

    def manage_folder_map(self) -> None:
        """判定规则页「文件夹部分映射 · 管理」：编辑完整映射表（含内置 13 条）。"""
        dlg = FolderMapDialog(self, core.get_folder_map(self.cfg))
        if not dlg.exec():
            return
        new = core.set_folder_map(self.cfg, dlg.values())
        self._save_cfg()
        # 映射影响异常监控展示名，立即重扫一遍异常文件夹
        if core.error_check_enabled(self.cfg) and core.get_target_folders(self.cfg):
            for it in self.games:
                it.error_flags.clear()
            self.engine.scan_errors(self.games)
        for it in self.games:
            self._refresh_game_row(it)
        self.page_home.refresh_stats()
        self._update_brand()
        if hasattr(self, "page_methods"):
            self.page_methods.refresh(self.cfg)
        self.toast.show_text(
            f"文件夹映射已保存（共 {len(new)} 条，内置条目可随时恢复）")

    def manage_scan_dirs(self) -> None:
        """设置页「扫描目录 · 管理」：勾选根目录、排除子目录。"""
        dlg = ScanDirDialog(self, self.cfg)
        if not dlg.exec():
            return
        v = dlg.values()
        dirs = core.set_scan_dirs(self.cfg, v["dirs"])
        excl = core.set_scan_excludes(self.cfg, v["excludes"])
        core.set_scan_depth(self.cfg, v["depth"])
        self._save_cfg()
        # 扫描范围变了：先把新目录里的自动化程序补进清单，再重扫异常标记
        added = self._sync_programs()
        # 扫描范围变了，异常标记全部作废，重扫一遍
        for it in self.games:
            it.error_flags.clear()
        if core.error_check_enabled(self.cfg) and core.get_target_folders(self.cfg):
            self.engine.scan_errors(self.games)
        for it in self.games:
            self._refresh_game_row(it)
        self.page_home.refresh_stats()
        self._update_brand()
        if hasattr(self, "page_settings"):
            self.page_settings.refresh_check()
        tail = f"，排除 {len(excl)} 项" if excl else ""
        if added:
            tail += f"，自动加入 {len(added)} 款程序"
        self.toast.show_text(f"扫描目录已保存：{len(dirs)} 个目录{tail}")

    def _refresh_game_row(self, it) -> None:
        self._annotate([it])
        home = getattr(self.page_home, "list", None)      # 总览页不一定有明细行
        if home is not None:
            row = home.rows.get(it.key)
            if row:
                row.refresh()
        grow = self.page_games.list.rows.get(it.key)
        if grow:
            grow.set_item(it)
            self.page_games.list.schedule_reorder()

    # ---------- 关注列表：已修复标记 / 排序 / 检查开关 ----------
    def toggle_fixed(self, name: str) -> None:
        """只是加/去掉一个标记，游戏仍留在关注列表里，由排序决定位置。"""
        on = not core.is_fixed(self.cfg, name)
        core.set_fixed(self.cfg, name, on)
        self._save_cfg()
        self.page_home.refresh_stats()
        self.toast.show_text(f"「{name}」已标记为已修复" if on
                             else f"「{name}」已取消已修复标记")

    def set_summary_sort(self, mode: str) -> None:
        self.cfg.setdefault("check", {})["summary_sort"] = mode
        self._save_cfg()
        self.page_home.set_summary_sort(mode)

    def export_history(self) -> None:
        """把最近 MAX_RUNS 次检查历史导出为 CSV / 文本（v1.10.44）。"""
        runs = history.load().get("runs") or []
        if not runs:
            self.toast.show_text("还没有检查记录可导出", ok=False)
            return
        default = "检查记录-%s.csv" % time.strftime("%Y%m%d")
        path, _sel = QFileDialog.getSaveFileName(
            self, "导出检查记录", default,
            "CSV 表格 (*.csv);;文本文件 (*.txt)")
        if not path:
            return
        try:
            real, n = history.export_to(path)
        except (OSError, ValueError) as e:
            self.toast.show_text("导出失败：%s" % e, ok=False)
            return
        self.toast.show_text("已导出 %d 条检查记录 → %s" % (n, os.path.basename(real)))

    def set_manual_state(self, name: str, state: str) -> None:
        """总览右键手动设置状态：done / failed / forced=强制已完成 / 空=清除。

        所有记号都只有当天有效，次日 0 点后自动失效。"""
        core.set_manual_state(self.cfg, name, state or None)
        self._save_cfg()
        self.page_home.refresh_stats()
        # 标记变了，托盘角标与侧栏数字也要立刻跟着（不必等下一轮检查）
        if self.tray is not None:
            self.tray.set_tooltip(None, self._attention_count())
        self._update_brand()
        msg = {"done": f"「{name}」已设为已完成（次日 0 点自动失效）",
               "failed": f"「{name}」已设为未完成（次日 0 点自动失效）",
               "forced": f"「{name}」已强制完成，从关注列表排除（次日 0 点自动失效）"}.get(state)
        if msg is None:
            msg = f"「{name}」已清除手动状态，恢复跟随检查结果"
        self.toast.show_text(msg)

    def on_log_folders_changed(self) -> None:
        self._save_cfg()
        self._after_rule_change(rescan=False)
        self.toast.show_text("日志文件夹判定已保存，下次「开始检查」按新目录判定")

    def _sync_check_options(self) -> None:
        """检查参数开关变了：立刻按新开关重算存疑 / 天数，不用等下一轮扫描。"""
        if not hasattr(self, "page_games"):
            return
        opts = (core.log_threshold_check_enabled(self.cfg),
                core.streak_check_enabled(self.cfg),
                core.log_folder_check_enabled(self.cfg),
                tuple(core.get_log_folders(self.cfg)))
        if opts == getattr(self, "_last_check_opts", None):
            return
        self._last_check_opts = opts
        on = core.log_threshold_check_enabled(self.cfg)
        games = getattr(self, "games", None) or []
        for it in games:
            it.suspicious = bool(
                on and it.is_maawork and it.log_size > it.threshold_mb * 1024 * 1024
                and it.daily != "failed" and not it.has_error and not it.excluded)
            if not core.streak_check_enabled(self.cfg):
                it.streak = 0
            self._refresh_game_row(it)
        lr = getattr(self, "last_result", None)
        if lr:
            lr["suspicious"] = ({i.name: i.log_size for i in games if i.suspicious}
                                if on else {})
        self.page_home.refresh_stats()

    def _queue_skip_invalid_pending(self) -> None:
        """运行中队列配置变更：取消已删除 / 已停用 / 不再满足标签筛选的待执行任务（v1.10.29）。

        只影响主循环里尚未启动的 pending 条目（已运行 / 已完成的不管）；
        由 QueueRunner.skip_pending 线程安全投递。"""
        worker = getattr(self, "queue_worker", None)
        if worker is None or not getattr(self, "_queue_running", False):
            return
        try:
            q = qe.queue_cfg(self.cfg)
            items = {str(it.get("id") or ""): it for it in q["items"]}
            want = [str(t) for t in (getattr(self, "_queue_tag_filter", []) or []) if t]
            req = {}
            for iid in (getattr(self, "_queue_known_ids", set()) or set()):
                iid = str(iid or "")
                if not iid:
                    continue
                it = items.get(iid)
                if it is None:
                    req[iid] = "任务已删除"
                elif not it.get("enabled", True):
                    req[iid] = "任务已停用"
                else:
                    pn = str(it.get("program") or "").strip()
                    prog = qe.resolve_program_ref(self.cfg, pn) if pn else None
                    path = str(it.get("path") or "").strip() or str((prog or {}).get("path") or "").strip()
                    if pn and prog is None:
                        req[iid] = "程序库条目已不存在"
                    elif not path:
                        req[iid] = "未填写程序路径"
                    elif want and not all(t in (it.get("tags") or []) for t in want):
                        req[iid] = "不再满足标签筛选"
            if req and hasattr(worker, "skip_pending"):
                worker.skip_pending(req)
        except Exception:
            pass

    def _on_queue_cfg_changed(self) -> None:
        """队列配置落盘；v1.10.12 起队列改动可能写回程序库，同步刷新程序库页。

        v1.10.24：队列运行中编辑队列（新增/启用/修改）→ 立即按新配置重估并
        把新可执行的任务热加入当前轮次。v1.10.29：运行中删除/停用/改标签的
        待执行任务也会被取消（标 skipped，不执行）。"""
        self._save_cfg()
        if getattr(self, "page_programs", None) is not None:
            self.page_programs.reload()
        if getattr(self, "_queue_waiting", False):
            self._refresh_queue_cycle_meta()
            self._queue_wait_replan()
        elif getattr(self, "_queue_running", False):
            self._queue_skip_invalid_pending()
            self._refresh_queue_cycle_meta()
            self._hot_add_from_plan()

    def _save_cfg(self) -> None:
        self.cfg.setdefault("ui", {})["preset"] = THEME.preset
        g = self.normalGeometry()
        self.cfg["ui"]["geometry"] = [g.x(), g.y(), g.width(), g.height()]
        self.cfg["ui"]["theme"] = THEME.mode
        self.cfg["ui"]["blur"] = THEME.blur
        core.save_config(self.cfg)
        self._apply_schedule()
        self._sync_default_threshold()
        self._sync_check_options()

    def _sync_default_threshold(self) -> None:
        """默认阈值改过之后，判定规则页里跟随默认的那些步进器要跟着变。"""
        cur = core.as_int((self.cfg.get("check") or {}).get("threshold_mb"),
                          core.DEFAULT_LOG_THRESHOLD_MB)
        if cur == getattr(self, "_default_mb_seen", cur):
            return
        self._default_mb_seen = cur
        page = getattr(self, "page_methods", None)
        if page is not None:
            page.refresh(self.cfg)

    def closeEvent(self, e):
        bg = self.cfg.get("background", {})
        want_tray = not self._quitting and bg.get("close_to_tray", True) and self.tray is not None
        if want_tray and self.tray.isVisible():
            e.ignore()
            self.hide()
            return
        if want_tray:
            # 托盘图标没显示出来（Server Core、资源管理器异常重启中）：此时 hide()
            # 会让窗口彻底消失且没有任何图标能点回来。退化成最小化到任务栏，
            # 用户至少还能从任务栏恢复窗口
            e.ignore()
            self.showMinimized()
            return
        self._shutdown()
        super().closeEvent(e)


# ---------------------------------------------------------------- 入口

def resource_path(name: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def _cli_out(text: str = "") -> None:
    """命令行文本输出（v1.10.30）：源码/有控制台时直接写 stdout；打包为窗口程序
    （console=False）没有 stdout 时尽量附到父控制台（cmd / PowerShell）再写。"""
    s = str(text)
    try:
        out = sys.stdout
        if out is not None:
            out.write(s + "\n")
            out.flush()
            return
    except Exception:
        pass
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.AttachConsole(-1)     # ATTACH_PARENT_PROCESS
            enc = "utf-8"
            try:
                enc = "cp%d" % int(ctypes.windll.kernel32.GetOEMCP())
            except Exception:
                pass
            with open("CONOUT$", "w", encoding=enc, errors="replace") as f:
                f.write(s + "\n")
                f.flush()
        except Exception:
            pass


PAGE_ALIASES = {
    "home": "home", "总览": "home", "首页": "home",
    "games": "games", "游戏列表": "games", "游戏": "games",
    "fm": "fm", "文件夹映射": "fm", "文件夹关键词映射": "fm",
    "rules": "rules", "规则库": "rules", "规则": "rules",
    "game_rules": "game_rules", "程序检查规则": "game_rules",
    "programs": "programs", "程序库": "programs",
    "logs": "logs", "运行日志": "logs", "日志": "logs",
    "queue": "queue", "队列": "queue", "队列执行": "queue",
    "settings": "settings", "设置": "settings",
}

LIST_FLAGS = (
    ("list_games", "games"), ("list_rules", "rules"), ("list_queue", "queue"),
    ("list_tags", "tags"),
    ("list_programs", "programs"), ("list_history", "history"),
)


def _norm_page(raw) -> str:
    t = str(raw or "").strip()
    if not t:
        return ""
    return PAGE_ALIASES.get(t.lower()) or PAGE_ALIASES.get(t) or ""


def _cli_list_data(cfg: dict, kind: str):
    """命令行 --list-* 的结构化数据（v1.10.30）。"""
    if kind == "games":
        excluded = set(core.get_excluded(cfg))
        out = []
        for g in core.all_games(cfg):
            rule = core.rule_of(cfg, g.name)
            out.append({
                "name": g.name,
                "folder": g.folder,
                "program_dir": core.program_dir_of(g.folder, cfg),
                "excluded": g.name in excluded,
                "rule_id": core.rule_id_for(cfg, g.name),
                "rule_name": rule.get("name") or "",
                "methods": list(rule.get("methods") or []),
                "keyword": core.rule_keyword(rule, g),
                "note": rule.get("note") or "",
            })
        return out
    if kind == "rules":
        dr = core.get_default_rule(cfg)
        return [{
            "id": r.get("id") or "", "name": r.get("name") or "",
            "methods": list(r.get("methods") or []),
            "keyword": r.get("keyword") or "",
            "file_target": r.get("file_target") or "",
            "ext": r.get("ext") or "",
            "advanced": bool(r.get("advanced")),
            "scan_folder": r.get("scan_folder") or "",
            "note": r.get("note") or "",
            "default": bool(dr and r.get("id") == dr),
        } for r in core.get_rules(cfg)]
    if kind == "queue":
        q = qe.queue_cfg(cfg)
        st = qe.load_queue_state()
        try:
            meta = qe.check_queue_cycles(cfg)
        except Exception:
            meta = {}
        tag_names = {t["id"]: t["name"] for t in q["tags"]}
        out = []
        for idx, it in enumerate(q["items"]):
            iid = str(it.get("id") or "")
            ist = qe.item_state(st, iid)
            m = (meta or {}).get(iid)
            try:
                ok, reason = qe.describe_item_status(
                    cfg, it, ist, q["settings"], meta=m if m else None)
            except Exception:
                ok, reason = False, "状态判定失败"
            out.append({
                "index": idx + 1, "id": iid, "name": it.get("name") or "",
                "enabled": bool(it.get("enabled", True)),
                "path": it.get("path") or "",
                "program": it.get("program") or "",
                "refresh_time": qe.item_refresh_time(it, q["settings"]),
                "tags": [tag_names.get(t, t) for t in (it.get("tags") or [])],
                "tag_ids": list(it.get("tags") or []),
                "kind": qe.item_sched_kind(it.get("tags") or [], q["tags"]),
                "executable": bool(ok), "reason": reason,
                "last_success": ist.get("last_success") or "",
                "last_failure": ist.get("last_failure") or "",
                "auto_rerun_cycle": ist.get("auto_rerun_cycle") or "",
            })
        return out
    if kind == "tags":
        return [dict(t) for t in qe.queue_cfg(cfg)["tags"]]
    if kind == "programs":
        return [dict(p) for p in automation.get_programs(cfg)]
    if kind == "history":
        return history.recent(10)
    return []


def _cli_print_list(cfg: dict, kinds: list, as_json: bool = False) -> int:
    data = {k: _cli_list_data(cfg, k) for k in kinds}
    if as_json:
        _cli_out(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    for k in kinds:
        rows = data.get(k) or []
        if k == "games":
            _cli_out("== 检查清单（%d 款）==" % len(rows))
            for g in rows:
                _cli_out("%s\t%s\t规则:%s\t%s%s" % (
                    g["name"], g["folder"], g["rule_name"] or g["rule_id"] or "未绑定",
                    "已排除" if g["excluded"] else "正常",
                    ("\t关键字:" + g["keyword"]) if g["keyword"] else ""))
        elif k == "rules":
            _cli_out("== 规则库（%d 条）==" % len(rows))
            for r in rows:
                _cli_out("%s\t%s\t%s\t%s%s" % (
                    r["id"], r["name"], ",".join(r["methods"]),
                    r["keyword"] or r["file_target"], "\t[默认]" if r["default"] else ""))
        elif k == "queue":
            _cli_out("== 队列任务（%d 项）==" % len(rows))
            for r in rows:
                _cli_out("%d\t%s\t%s\t%s\t%s\t刷新:%s\t%s\t%s\t%s" % (
                    r["index"], r["id"], r["name"],
                    "启用" if r["enabled"] else "停用",
                    "、".join(r["tags"]) or "无标签", r["refresh_time"],
                    "可执行" if r["executable"] else "不可执行",
                    r["reason"], r["path"] or r["program"]))
        elif k == "tags":
            _cli_out("== 队列标签（%d 个）==" % len(rows))
            for t in rows:
                _cli_out("%s\t%s\t%s\t%s" % (
                    t.get("id"), t.get("name"), t.get("kind"),
                    "内置" if t.get("builtin") else "自定义"))
        elif k == "programs":
            _cli_out("== 程序库（%d 项）==" % len(rows))
            for p in rows:
                _cli_out("%s\t%s\t%s\t%s" % (
                    p.get("name") or "", p.get("type") or "exe",
                    p.get("path") or "", p.get("args") or ""))
        elif k == "history":
            _cli_out("== 最近检查历史（最多 10 条）==")
            for r in rows:
                _cli_out("%s\t%s\t完成%d 未完成%d 存疑%d 异常%d" % (
                    r.get("time") or "", history.fmt_elapsed(r.get("elapsed")),
                    len(history._names(r.get("success"))),
                    len(history._names(r.get("failed"))),
                    len(history._names(r.get("suspicious"))),
                    len(history._names(r.get("folder_errors")))))
    return 0


def _cli_paths(as_json: bool = False) -> int:
    data = {
        "config_dir": core.config_dir(),
        "config_path": core.config_path(),
        "config_cache_dir": core.cache_dir(),
        "data_root": core.default_cache_root(),
        "queue_state": qe.state_path(),
        "queue_log_dir": qe.log.log_dir(),
        "automation_log_dir": automation.log.log_dir(),
        "check_history": history.history_path(),
    }
    if as_json:
        _cli_out(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        _cli_out("\n".join("%s: %s" % (k, v) for k, v in data.items()))
    return 0


def _cli_queue_status(as_json: bool = False) -> int:
    st = qe.load_queue_state()
    lr = st.get("last_run") if isinstance(st.get("last_run"), dict) else {}
    entries = []
    for e in (lr.get("entries") or []):
        if not isinstance(e, dict):
            continue
        entries.append({k: e.get(k) for k in (
            "item_id", "name", "status", "attempt", "started_at", "ended_at",
            "elapsed_sec", "detail")})
    data = {
        "last_run": {
            "run_id": lr.get("run_id") or "", "trigger": lr.get("trigger") or "",
            "started_at": lr.get("started_at") or "",
            "ended_at": lr.get("ended_at") or "",
            "status": lr.get("status") or "", "entries": entries,
        },
        "items": {k: v for k, v in (st.get("items") or {}).items() if isinstance(v, dict)},
    }
    if as_json:
        _cli_out(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        if not lr:
            _cli_out("队列尚未执行过（无 last_run 记录）")
        else:
            _cli_out("上次队列：%s（%s）%s ~ %s · %s" % (
                lr.get("run_id") or "-", lr.get("trigger") or "-",
                lr.get("started_at") or "-", lr.get("ended_at") or "-",
                lr.get("status") or "-"))
            for e in entries:
                _cli_out("  %s\t%s\t%s\t%s" % (
                    e.get("name") or "", e.get("status") or "",
                    e.get("elapsed_sec") or 0, e.get("detail") or ""))
    return 0


def _cli_handle_standalone(parsed: dict):
    """不启动 GUI / 不走单实例的命令行功能；返回退出码，未命中返回 None。"""
    if parsed.get("version"):
        _cli_out("%s v%s" % (core.APP_NAME, core.APP_VERSION))
        return 0
    kinds = [k for flag, k in LIST_FLAGS if parsed.get(flag)]
    as_json = bool(parsed.get("json"))
    if kinds or parsed.get("paths") or parsed.get("queue_status"):
        try:
            cfg = core.load_config()
        except Exception as e:
            _cli_out("读取配置失败：%s" % e)
            return 2
        if kinds:
            _cli_print_list(cfg, kinds, as_json)
        if parsed.get("paths"):
            _cli_paths(as_json)
        if parsed.get("queue_status"):
            _cli_queue_status(as_json)
        return 0
    if parsed.get("run_program"):
        name = str(parsed["run_program"]).strip()
        try:
            cfg = core.load_config()
            progs = automation.get_programs(cfg)
        except Exception as e:
            _cli_out("读取配置失败：%s" % e)
            return 2
        p = next((x for x in progs if str(x.get("name") or "") == name), None)
        if p is None:
            _cli_out("未找到程序库条目「%s」（可用：%s）" % (
                name, "、".join(str(x.get("name") or "") for x in progs) or "无"))
            return 2
        ok, info, pid = automation.launch_program(p)
        _cli_out(info + (("（PID=%d）" % pid) if pid else ""))
        return 0 if ok else 1
    if parsed.get("autostart"):
        on = parsed["autostart"] == "on"
        try:
            cfg = core.load_config()
            ok = autostart.set_enabled(on, silent=True)
            cfg.setdefault("background", {})["run_at_startup"] = bool(on and ok)
            core.save_config(cfg)
        except Exception as e:
            _cli_out("设置开机自启失败：%s" % e)
            return 1
        _cli_out("开机自启已%s" % ("开启" if (on and ok) else ("关闭" if not on else "设置失败")))
        return 0 if (ok if on else True) else 1
    return None


def parse_cli(argv: list) -> dict:
    """保序解析命令行：--check / --run-queue 的先后顺序保留在 sequence 中。

    兼容旧版：未知参数忽略（与旧的集合解析一致）；--notify 仍绑定 --check。
    v1.10.30：新增信息查询 / 队列筛选 / 链断点 / 停止 / 页面 / 自启等参数（旧参数行为不变）。
    """
    out = {"check": False, "notify": False, "run_queue": False, "quit_after": False,
           "hidden": False, "show": False, "help": False, "tags": [],
           "sequence": [], "error": "",
           "version": False, "json": False, "paths": False,
           "list_games": False, "list_rules": False, "list_queue": False,
           "list_tags": False, "list_programs": False,
           "list_history": False, "queue_status": False,
           "items": [], "queue_manual": False, "force_queue": False,
           "stop_queue": False,
           "run_program": "", "send_notify": False,
           "page": "", "autostart": ""}

    def _need(i: int, flag: str, what: str):
        if i + 1 >= n:
            out["error"] = "参数 %s 缺少%s" % (flag, what)
            return None
        return str(argv[i + 1])

    i = 0
    n = len(argv)
    while i < n:
        low = str(argv[i]).lower()
        if low == "--tag":
            v = _need(i, "--tag", "标签名")
            if v is None:
                return out
            out["tags"].append(v)
            i += 2
            continue
        if low == "--item":
            v = _need(i, "--item", "任务名或任务 ID")
            if v is None:
                return out
            out["items"].append(v)
            i += 2
            continue
        if low == "--run-program":
            v = _need(i, "--run-program", "程序库条目名称")
            if v is None:
                return out
            out["run_program"] = v
            i += 2
            continue
        if low == "--page":
            v = _need(i, "--page", "页面名称")
            if v is None:
                return out
            key = _norm_page(v)
            if not key:
                out["error"] = ("未知页面：%s（可用：home / games / fm / rules / "
                                "game_rules / programs / logs / queue / settings，"
                                "也可用中文名如 总览 / 设置 / 队列执行）" % v)
                return out
            out["page"] = key
            i += 2
            continue
        if low == "--autostart":
            v = _need(i, "--autostart", "on / off")
            if v is None:
                return out
            raw = str(v).strip().lower()
            if raw in ("on", "1", "true", "enable", "yes"):
                out["autostart"] = "on"
            elif raw in ("off", "0", "false", "disable", "no"):
                out["autostart"] = "off"
            else:
                out["error"] = "参数 --autostart 只接受 on / off"
                return out
            i += 2
            continue
        if low == "--check":
            if not out["check"]:
                out["check"] = True
                out["sequence"].append("check")
        elif low == "--run-queue":
            if not out["run_queue"]:
                out["run_queue"] = True
                out["sequence"].append("run_queue")
        elif low == "--notify":
            out["notify"] = True
        elif low == "--send-notify":
            out["send_notify"] = True
        elif low == "--queue-manual":
            out["queue_manual"] = True
        elif low == "--force-queue":
            out["force_queue"] = True
        elif low == "--stop-queue":
            out["stop_queue"] = True
        elif low == "--version":
            out["version"] = True
        elif low == "--json":
            out["json"] = True
        elif low == "--paths":
            out["paths"] = True
        elif low == "--queue-status":
            out["queue_status"] = True
        elif low == "--list-games":
            out["list_games"] = True
        elif low == "--list-rules":
            out["list_rules"] = True
        elif low == "--list-queue":
            out["list_queue"] = True
        elif low == "--list-tags":
            out["list_tags"] = True
        elif low == "--list-programs":
            out["list_programs"] = True
        elif low == "--list-history":
            out["list_history"] = True
        elif low == "--quit-after":
            out["quit_after"] = True
        elif low in ("--hidden", "--tray", "--silent", "--background", "-t"):
            out["hidden"] = True
        elif low == "--show":
            out["show"] = True
        elif low in ("--help", "-h"):
            out["help"] = True
        i += 1
    if out["tags"] and not out["run_queue"]:
        out["error"] = "参数 --tag 只能与 --run-queue 一起使用"
    elif out["items"] and not out["run_queue"]:
        out["error"] = "参数 --item 只能与 --run-queue 一起使用"
    elif out["queue_manual"] and not out["run_queue"]:
        out["error"] = "参数 --queue-manual 只能与 --run-queue 一起使用"
    elif out["force_queue"] and not out["run_queue"]:
        out["error"] = "参数 --force-queue 只能与 --run-queue 一起使用"
    return out


ELEVATE_RETRY_ARG = "--elevated-retry"   # v1.10.53：提权重启后带回的防循环标记（不对外公开）


def _show_error_box(text: str, title: str = "") -> None:
    """无主窗口时的系统错误弹框（测试可替换为 no-op）。"""
    try:
        ctypes.windll.user32.MessageBoxW(0, str(text), title or core.APP_NAME, 0x10)
    except Exception:
        pass


def _ensure_admin() -> Optional[int]:
    """v1.10.53：程序必须管理员运行——未提权时自动请求以管理员身份重启自己。

    - 打包版由 exe 清单（spec 的 uac_admin=True）在启动前强制 UAC 提权，这里直接
      返回 None；
    - 源码方式（python app.py）或清单未生效时，用 ShellExecuteW("runas") 拉起
      管理员实例并让当前进程退出（返回 0）；用户拒绝 UAC 或提权失败返回 5。
    返回 None 表示已是管理员、继续启动。"""
    if os.name != "nt":
        return None
    argv = list(sys.argv[1:])
    if ELEVATE_RETRY_ARG in argv:
        sys.argv = [sys.argv[0]] + [a for a in argv if a != ELEVATE_RETRY_ARG]
    try:
        import sysprobe
        if sysprobe.is_elevated():
            return None
    except Exception:
        return None                      # 探针异常不阻塞（打包版清单已兜底）
    if ELEVATE_RETRY_ARG in argv:
        msg = ("本程序必须以管理员身份运行，但当前仍未取得管理员权限（UAC 被拒绝，"
               "或当前账户不是管理员）。请右键程序选择「以管理员身份运行」。")
        _cli_out(msg)
        _show_error_box(msg)
        return 5
    try:
        ok, err = sysprobe.relaunch_as_admin(argv + [ELEVATE_RETRY_ARG])
    except Exception as e:
        ok, err = False, str(e)
    if ok:
        return 0
    msg = ("本程序必须以管理员身份运行，自动请求管理员权限失败：%s。"
           "请右键程序选择「以管理员身份运行」。" % (err or "未知原因"))
    _cli_out(msg)
    _show_error_box(msg)
    return 5


def main() -> int:
    # v1.10.53：必须管理员运行（所有结束进程 / 关闭模拟器 / 停 ACE 服务等操作均以
    # 管理员身份执行）；未提权时自动以管理员身份重启，当前进程直接退出
    admin_rc = _ensure_admin()
    if admin_rc is not None:
        return admin_rc
    # 一次性迁移旧版误用的开机自启注册表值名（升级用户无需手动处理）
    autostart.migrate_legacy_value()
    parsed = parse_cli(sys.argv[1:])
    if parsed["help"]:
        _cli_out("用法: DailyChecker.exe [选项]\n"
              "说明: 本程序必须以管理员身份运行（启动时自动请求 UAC 提权，\n"
              "      源码方式 python app.py 会自动以管理员身份重启自己）。\n"
              "  --check       启动后立即执行一轮检查\n"
              "  --notify      检查完成后发送钉钉通知（配合 --check）\n"
              "  --run-queue   运行当前可执行队列（不显示主窗口，只弹执行窗口）\n"
              "  --tag <标签>  只执行同时带该标签的任务（可多次传入 = AND，配合 --run-queue）\n"
              "  --quit-after  检查/通知/队列完成后自动退出\n"
              "  --hidden      后台静默启动，不显示主窗口（别名 --tray / --silent / -t）\n"
              "  --show        把已运行实例的主窗口叫到前台（优先于 --hidden）\n"
              "示例: DailyChecker.exe --check --notify --quit-after --hidden\n"

              "      DailyChecker.exe --run-queue --tag 后台标签 --quit-after\n"
              "      DailyChecker.exe --show\n"
              "\n新增参数（v1.10.30，旧参数行为不变）:\n"
              "  --version             打印版本号并退出\n"
              "  --paths               打印配置 / 状态 / 日志路径（可配 --json）\n"
              "  --json                配合 --list-* / --paths / --queue-status 输出 JSON\n"
              "  --list-games          列出检查清单游戏与规则（不启动 GUI）\n"
              "  --list-rules          列出判定规则库\n"
              "  --list-queue          列出队列任务、可执行状态与原因\n"
              "  --list-tags           列出队列标签\n"

              "  --list-programs       列出程序库条目\n"
              "  --list-history        列出最近 10 次检查历史\n"
              "  --queue-status        打印队列上次执行结果与各项状态\n"
              "  --run-program <名称>  单独启动程序库条目\n"
              "  --autostart on|off    开启 / 关闭开机自启\n"
              "  --send-notify         发送最近一次检查结果通知；无结果时先静默检查一轮\n"
              "  --item <任务名|ID>    配合 --run-queue 只跑指定队列任务（可多次传入）\n"
              "  --queue-manual        配合 --run-queue 按手动口径（本周期未完成全部重跑）\n"
              "  --force-queue         配合 --run-queue 强制等待日常刷新点，逐档热加入执行，\n"
              "                        直到全部完成或 07:20 定时强制暂停（设置里的暂停规则）\n"
              "  --stop-queue          停止正在运行的队列（转发给已运行实例）\n"
              "  --page <页面>         配合 --show 跳到指定页面（home/games/fm/rules/\n"
              "                        game_rules/programs/logs/queue/settings）\n"
              "示例: DailyChecker.exe --list-queue --json\n"
              "      DailyChecker.exe --run-queue --item 天地劫 --queue-manual --quit-after\n"
              "      DailyChecker.exe --run-queue --force-queue --check --quit-after\n"

              "      DailyChecker.exe --show --page queue\n"
              "      DailyChecker.exe --send-notify --quit-after")
        return 0
    if parsed["error"]:
        _cli_out("参数错误：%s" % parsed["error"])
        return 2
    # 不启动 GUI 的信息 / 维护类命令（version / list-* / paths / queue-status / run-program / autostart）
    standalone_rc = _cli_handle_standalone(parsed)
    if standalone_rc is not None:
        return standalone_rc
    # 便携自愈：程序被移动后，新路径启动时把 Run 键里的旧路径改回来
    try:
        autostart.repair()
    except Exception:
        pass
    show = parsed["show"]
    start_hidden = (parsed["hidden"] and not show)
    cli = {"check": parsed["check"], "notify": parsed["notify"],
           "quit_after": parsed["quit_after"], "run_queue": parsed["run_queue"],
           "tags": list(parsed["tags"]), "sequence": list(parsed["sequence"]),
           "items": list(parsed["items"]), "queue_manual": parsed["queue_manual"],
           "force_queue": parsed["force_queue"],
           "stop_queue": parsed["stop_queue"],
           "send_notify": parsed["send_notify"], "page": parsed["page"]}
    if cli["run_queue"]:
        # --run-queue 不启动主 GUI，只弹执行窗口（带 --check 时主窗口按 --check 规则）
        if not cli["check"] and not show:
            start_hidden = True
        # 校验 --tag / --item（未知标签 / 任务 → 报错退出码 2）
        try:
            cfg_cli = core.load_config()
            ok_tags, _tag_ids, _unknown, msg = qe.resolve_tag_names(cfg_cli, cli["tags"])
            ok_items, _item_ids, msg_items = qe.resolve_item_refs(cfg_cli, cli["items"])
        except Exception as e:
            _cli_out("参数错误：读取配置失败：%s" % e)
            return 2
        if not ok_tags:
            avail = "、".join(t["name"] for t in qe.queue_cfg(cfg_cli)["tags"])
            _cli_out("参数错误：%s（可用标签：%s）" % (msg, avail or "无"))
            return 2
        if not ok_items:
            _cli_out("参数错误：%s" % msg_items)
            return 2

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName(core.APP_NAME)
    app.setApplicationDisplayName(core.APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(13)
    app.setFont(f)

    # Windows 通知需要显式的 AppUserModelID + 注册表显示名
    try:
        aumid = f"{core.APP_ID}.Tray"
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(aumid)
        key = winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{aumid}",
            0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY)
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, core.APP_NAME)
        ico = resource_path("assets/icon.ico")
        if os.path.exists(ico):
            winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, os.path.abspath(ico))
        winreg.CloseKey(key)
    except Exception:
        pass

    icon_file = resource_path("assets/icon.ico")
    if os.path.exists(icon_file):
        app.setWindowIcon(QIcon(icon_file))

    # ---------- 单实例 ----------
    # v1.10.36：IPC 名按配置目录隔离。源码调试实例（配置落在源码目录）与打包
    # 实例（配置在部署目录）以前共用同一个 DailyChecker.single，调试实例会把
    # 计划任务/CLI 的 --run-queue 请求抢走；它队列为空会直接「没有任务」退出，
    # 导致 01:00 的自动化看似没启动（2026-12-30 凌晨事故）。
    _cfg_tag = hashlib.sha1(
        os.path.normcase(os.path.abspath(core.config_dir())).encode("utf-8")
    ).hexdigest()[:10]
    ipc_key = core.APP_ID + ".single." + _cfg_tag
    probe = QLocalSocket()
    probe.connectToServer(ipc_key)
    if probe.waitForConnected(400):
        # 把命令行参数交给已经在跑的实例，否则 --check/--notify/--quit-after
        # 在常驻托盘时会被直接丢掉，计划任务等于什么都没做。
        # 带 --check/--notify 时留下的触发进程要等到那轮检查+通知全部结束才退出，
        # 调用方靠「进程退出」判断这步完成，不能提前返回（后面就是强制重启）。
        req_id = f"{os.getpid()}-{int(time.time() * 1000)}"
        want_wait = bool(cli.get("check") or cli.get("notify") or cli.get("run_queue")
                         or cli.get("send_notify"))
        payload = {"show": not start_hidden, "hidden": start_hidden,
                   "page": str(cli.get("page") or ""),
                   "cli": cli, "req_id": req_id, "wait": want_wait}
        try:
            probe.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            probe.flush()
            probe.waitForBytesWritten(400)
        except Exception:
            pass
        if cli.get("stop_queue"):
            probe.disconnectFromServer()
            return 0
        if want_wait:
            deadline = time.monotonic() + 3600
            buf = b""
            code = 0
            while time.monotonic() < deadline:
                if not probe.waitForReadyRead(1000):
                    if probe.state() == QLocalSocket.UnconnectedState:
                        break
                    continue
                buf += bytes(probe.readAll())
                done = False
                for line in buf.split(b"\n"):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        reply = json.loads(line.decode("utf-8"))
                    except Exception:
                        continue
                    if reply.get("done") and reply.get("req_id") == req_id:
                        done = True
                        try:
                            code = int(reply.get("code") or 0)
                        except (TypeError, ValueError):
                            code = 0
                        break
                if done:
                    break
            probe.disconnectFromServer()
            return code
        probe.disconnectFromServer()
        return 0

    if cli.get("stop_queue"):
        _cli_out("没有正在运行的实例，无法执行停止操作")
        return 1

    QLocalServer.removeServer(ipc_key)
    server = QLocalServer()
    server.listen(ipc_key)

    win = MainWindow(start_hidden=start_hidden, cli=cli)

    def _dispatch(payload: dict, conn=None) -> None:
        win.dispatch_payload(payload, conn)

    def _on_second_instance() -> None:
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            state = {"buf": b"", "done": False}

            def _read(c=conn, st=state):
                st["buf"] += bytes(c.readAll())
                if st["done"]:
                    return
                try:
                    payload = json.loads(st["buf"].decode("utf-8"))
                except Exception:
                    return                  # 分包没收齐，等下一次 readyRead
                st["done"] = True
                _dispatch(payload, c)

            def _on_disconnect(c=conn, st=state):
                # 兼容旧版只发 b"show" 的客户端
                if not st["done"] and st["buf"].strip() in (b"show", b""):
                    win.show_main()
                c.deleteLater()

            conn.readyRead.connect(_read)
            conn.disconnected.connect(_on_disconnect)

    server.newConnection.connect(_on_second_instance)

    if not start_hidden:
        if cli.get("page"):
            win.show_main(str(cli.get("page")))
        else:
            win.show()
    rc = app.exec()
    if cli.get("run_queue"):
        return int(getattr(win, "_cli_exit_code", 0) or 0)
    return rc


_CRASH_SEEN = {"key": None, "t": 0.0, "skipped": 0}


def _write_crash_text(text: str) -> None:
    """把已格式化的异常文本追加进 config/crash.log（1MB 轮转 + 600 行封顶）。

    v1.10.54：从 _excepthook 抽出来，后台线程 / unraisable / 顶层启动异常共用。"""
    path = os.path.join(core.config_dir(), "crash.log")
    try:
        if os.path.getsize(path) > 1024 * 1024:
            os.replace(path, path + ".1")
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n===== %s =====\n%s" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
        # 兜底截断：60 秒折叠只挡「同位置」刷屏，不同位置的异常轮流出现时
        # 每条仍完整落盘，长跑会无限累积。600 行封顶，与保存日志的截断一致。
        # 注意不能用字节数估算行数（短异常行 600 行只有几 KB，估算会漏截），
        # 异常本身是低频事件，全量读开销可忽略。
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > 600:
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(lines[-600:])
    except Exception:
        pass


def _excepthook(exc_type, exc, tb):
    """Qt 事件循环里的异常不会冒到 main()，必须挂 excepthook 才能留下日志。

    高频槽（进度动画、绘制）里一旦抛异常会以每秒几十条的速度刷屏，
    所以同类型同位置 60 秒内只写一条（并注明折叠了多少次），文件超过 1MB 轮转。
    """
    import traceback
    try:
        last = traceback.extract_tb(tb)[-1]
        key = (exc_type.__name__, last.filename, last.lineno)
    except Exception:
        key = (exc_type.__name__, "", 0)
    now = time.time()
    if _CRASH_SEEN["key"] == key and now - _CRASH_SEEN["t"] < 60.0:
        _CRASH_SEEN["skipped"] += 1
        return
    folded = _CRASH_SEEN["skipped"]
    _CRASH_SEEN.update(key=key, t=now, skipped=0)

    text = "".join(traceback.format_exception(exc_type, exc, tb))
    if folded:
        text = "（同类异常在最近 60 秒内又发生 %d 次，已折叠）\n%s" % (folded, text)
    _write_crash_text(text)
    sys.__excepthook__(exc_type, exc, tb)


def _thread_excepthook(args) -> None:
    """v1.10.54：后台线程的未捕获异常不再静默丢失，写入 crash.log。"""
    if getattr(args, "exc_type", None) is SystemExit:
        return
    import traceback
    try:
        name = getattr(getattr(args, "thread", None), "name", "") or "?"
        text = "后台线程 %s 未捕获异常：\n%s" % (
            name, "".join(traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback)))
        _write_crash_text(text)
    except Exception:
        pass
    try:
        sys.__excepthook__(args.exc_type, args.exc_value, args.exc_traceback)
    except Exception:
        pass


def _unraisable_hook(unraisable) -> None:
    """v1.10.54：__del__ / 弱引用回调等无法抛出的异常（unraisable）也留痕。"""
    import traceback
    try:
        text = "无法抛出的异常（unraisable，对象 %r）：\n%s" % (
            getattr(unraisable, "object", None),
            "".join(traceback.format_exception(
                unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback)))
        _write_crash_text(text)
    except Exception:
        pass


def install_crash_hooks() -> None:
    """安装全局异常钩子：主线程 / 后台线程 / unraisable 异常全部进 crash.log。"""
    sys.excepthook = _excepthook
    try:
        threading.excepthook = _thread_excepthook
    except Exception:
        pass
    try:
        sys.unraisablehook = _unraisable_hook
    except Exception:
        pass


if __name__ == "__main__":
    install_crash_hooks()
    try:
        sys.exit(main())
    except Exception as e:
        import traceback
        _write_crash_text(traceback.format_exc())
        try:
            _show_error_box("日常检查器启动或运行失败：%s\n\n详细信息见 config/crash.log" % e)
        except Exception:
            pass
        sys.exit(1)
